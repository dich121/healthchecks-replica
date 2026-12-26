import hashlib
import hmac
import json
from datetime import timedelta
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from smtplib import SMTPAuthenticationError, SMTPException, SMTPRecipientsRefused
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db.models import F, Q
from django.utils import timezone

from .models import Channel, Notification

# Initial attempt plus two retries: wait 1 minute, then 5 minutes.
RETRY_DELAYS = (60, 300)
MAX_ATTEMPTS = 1 + len(RETRY_DELAYS)
RETRYABLE_HTTP = {408, 425, 429}


def _retry_delay(attempts):
    """Return the wait after this failed attempt, or None when exhausted."""
    if not 1 <= attempts < MAX_ATTEMPTS:
        return None
    return timedelta(seconds=RETRY_DELAYS[attempts - 1])


def sign_webhook(secret, body):
    """HMAC-SHA256 signature over the exact request body bytes."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return "sha256=" + digest


def post_webhook(address, payload, signing_secret=""):
    url = urlsplit(address)
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    client = connection(url.hostname, url.port, timeout=10)
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "Healthchecks/1.0"}
    if signing_secret:
        headers["X-Healthchecks-Signature"] = sign_webhook(signing_secret, body)
    try:
        client.request("POST", path, body=body, headers=headers)
        response = client.getresponse()
        return response.status
    finally:
        client.close()


def deliver(item):
    channel = item.channel
    flip = item.flip
    check = flip.owner
    status = Notification.Status
    # Never route a queued event to a destination edited after it was queued.
    if not channel or not channel.enabled or channel.updated_at > item.queued_at:
        return status.CANCELLED, "通知渠道已变更、停用或删除", False
    if channel.project_id != check.project_id or channel.target_id not in (None, check.pk):
        return status.CANCELLED, "检查项与渠道不再匹配", False
    channel.full_clean()
    occurred = timezone.localtime(flip.occurred_at)
    subject = f"[Healthchecks] {check.name} · {flip.get_kind_display()}"
    item.message = f"{subject}\n项目：{check.project.name}\n发生时间：{occurred:%Y-%m-%d %H:%M:%S %z}"
    if channel.kind == Channel.Kind.EMAIL:
        if not settings.EMAIL_HOST:
            return status.PREVIEW, "未配置 SMTP，已生成本地预览", False
        sent = send_mail(subject, item.message, settings.DEFAULT_FROM_EMAIL, [channel.email])
        if not sent:
            return status.FAILED, "邮件服务未接受此邮件", True
        return status.SENT, "SMTP 已接受邮件", False

    code = post_webhook(channel.webhook, {
        "notification_id": item.pk,
        "event": flip.kind,
        "occurred_at": occurred.isoformat(),
        "project": check.project.name,
        "check": check.name,
        "check_id": check.pk,
        "message": item.message,
    }, signing_secret=channel.signing_secret)
    if 200 <= code < 300:
        return status.SENT, f"HTTP {code}", False
    retryable = code in RETRYABLE_HTTP or 500 <= code < 600
    return status.FAILED, f"HTTP {code}", retryable


def dispatch_pending(now=None):
    status = Notification.Status
    now = now or timezone.now()
    blocking = [status.QUEUED, status.RETRYING, status.SENDING]
    # A worker may have stopped after sending but before recording the result.
    Notification.objects.filter(
        status=status.SENDING, started_at__lt=now - timedelta(minutes=5),
    ).update(status=status.FAILED, finished_at=now, detail="发送进程中断或超时，投递结果未知")

    due = Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now)
    pending = Notification.objects.filter(
        status__in=[status.QUEUED, status.RETRYING],
    ).filter(due)
    # A second worker must not deliver recovery before the timeout finishes.
    # Earlier rows only move forward to terminal states. Check them separately
    # because MySQL rejects an UPDATE with a subquery on its own table.
    ids = list(pending.order_by("id").values_list("pk", "channel_id"))
    for pk, channel_id in ids:
        if Notification.objects.filter(
            channel_id=channel_id, pk__lt=pk, status__in=blocking,
        ).exists():
            continue
        claim = Notification.objects.filter(
            pk=pk, status__in=[status.QUEUED, status.RETRYING],
        ).filter(due)
        if not claim.update(
            status=status.SENDING, started_at=now, attempts=F("attempts") + 1, next_attempt_at=None,
        ):
            continue
        item = Notification.objects.select_related("channel", "flip__owner__project").filter(pk=pk).first()
        if item is None:
            continue
        try:
            result, detail, retryable = deliver(item)
        except ValidationError:
            result, detail, retryable = status.FAILED, "通知渠道配置无效", False
        except SMTPAuthenticationError:
            result, detail, retryable = status.FAILED, "SMTP 身份验证失败", False
        except SMTPRecipientsRefused:
            result, detail, retryable = status.FAILED, "邮件收件人被拒绝", False
        except (SMTPException, HTTPException, TimeoutError, OSError) as exc:
            # Exception text can contain SMTP credentials or a private webhook URL.
            result, detail, retryable = status.FAILED, f"发送异常（{type(exc).__name__}）", True
        except Exception as exc:
            result, detail, retryable = status.FAILED, f"发送异常（{type(exc).__name__}）", False

        if result == status.FAILED and retryable:
            delay = _retry_delay(item.attempts)
            if delay is not None:
                Notification.objects.filter(pk=pk, status=status.SENDING).update(
                    status=status.RETRYING, detail=detail, message=item.message,
                    next_attempt_at=now + delay,
                )
                continue
        Notification.objects.filter(pk=pk, status=status.SENDING).update(
            status=result, detail=detail, message=item.message, finished_at=now,
            next_attempt_at=None,
        )
