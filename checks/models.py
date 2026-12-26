import uuid
from datetime import UTC, timedelta
from urllib.parse import urlsplit

from cronsim import CronSim, CronSimError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone


class Project(models.Model):
    name = models.CharField("项目名称", max_length=120)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name="所有者", null=True, blank=True,
        on_delete=models.SET_NULL, help_text="未指定所有者的项目仅超级管理员可在面板中访问。",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "name"], name="unique_owner_project_name"),
        ]

    def __str__(self):
        return self.name


def validate_cron(value):
    if len(value.split()) != 5:
        raise ValidationError("请按分、时、日、月、星期填写 5 个字段。")
    try:
        next(CronSim(value, timezone.localtime()))
    except (CronSimError, StopIteration, ValueError, OverflowError):
        raise ValidationError("Cron 表达式无效或没有可执行日期。") from None


class WorkerStatus(models.Model):
    last_scan = models.DateTimeField()

    @classmethod
    def online(cls):
        return cls.objects.filter(pk=1, last_scan__gte=timezone.now() - timedelta(seconds=30)).exists()


class CheckQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if kwargs.keys() & {"last_ping", "period", "cron", "grace", "paused_at", "resumed_at"}:
            kwargs.setdefault("next_scan", None)
        return super().update(**kwargs)


class Check(models.Model):
    objects = CheckQuerySet.as_manager()
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    name = models.CharField("任务名称", max_length=120)
    period = models.PositiveIntegerField("固定周期（分钟）", default=60, validators=[MinValueValidator(1)])
    cron = models.CharField(
        "Cron 表达式（可选）", max_length=120, blank=True, validators=[validate_cron],
        help_text="按北京时间计算。例：0 2 * * * 表示每天 02:00。留空时使用固定周期。",
    )
    grace = models.PositiveIntegerField("宽限时间（分钟）", default=10)
    code = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    last_ping = models.DateTimeField("最近心跳", null=True, editable=False)
    down_since = models.DateTimeField("故障开始时间", null=True, editable=False)
    paused_at = models.DateTimeField("暂停时间", null=True, editable=False)
    resumed_at = models.DateTimeField("恢复监控时间", null=True, editable=False)
    next_scan = models.DateTimeField(null=True, editable=False, db_index=True)

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None:
            self.next_scan = self.alert_after
        elif set(fields) & {"last_ping", "period", "cron", "grace", "paused_at", "resumed_at"}:
            # Form instances may predate a concurrent ping. Let the next scan
            # rebuild the deadline from committed values after a partial edit.
            if "next_scan" not in fields:
                self.next_scan = None
                kwargs["update_fields"] = set(fields) | {"next_scan"}
        return super().save(*args, **kwargs)

    @property
    def status(self):
        if self.paused_at:
            return "已暂停"
        if self.last_ping is None:
            return "等待首次心跳"
        if self.down_since is not None:
            return "故障"
        return "正常"

    @property
    def ping_path(self):
        return reverse("ping", kwargs={"code": self.code})

    @property
    def schedule(self):
        return self.cron or f"每 {self.period} 分钟"

    @property
    def expected_at(self):
        if self.last_ping is None or self.paused_at:
            return None
        start = max(self.last_ping, self.resumed_at or self.last_ping)
        if self.cron:
            return next(CronSim(self.cron, timezone.localtime(start))).astimezone(UTC)
        return start + timedelta(minutes=self.period)

    @property
    def alert_after(self):
        expected = self.expected_at
        if expected is not None:
            return expected + timedelta(minutes=self.grace)

    @transaction.atomic
    def set_paused(self, paused):
        now = timezone.now()
        row = Check.objects.filter(pk=self.pk, project_id=self.project_id)
        if paused:
            changed = row.filter(paused_at=None).update(paused_at=now, down_since=None)
            kind = Flip.Kind.PAUSE
        else:
            changed = row.filter(paused_at__isnull=False).update(paused_at=None, resumed_at=now)
            kind = Flip.Kind.RESUME
        if changed:
            self.flips.create(kind=kind, occurred_at=now)
        self.refresh_from_db()

    def mark_timeout(self, now, *, scanning=False):
        deadline = self.alert_after
        if deadline is None or self.down_since is not None:
            return False

        # Only update if the ping and schedule still match this scan.
        current = Check.objects.filter(
            pk=self.pk, project_id=self.project_id, last_ping=self.last_ping, period=self.period,
            grace=self.grace, cron=self.cron, down_since=None,
            paused_at=None, resumed_at=self.resumed_at,
        )
        if now < deadline:
            if scanning and self.next_scan != deadline:
                current.update(next_scan=deadline)
            return False
        with transaction.atomic():
            updated = current.update(down_since=deadline, next_scan=None)
            if not updated:
                return False
            self._record_change(Flip.Kind.TIMEOUT, deadline)
            self.down_since = deadline
            return True

    @transaction.atomic
    def record_ping(self):
        self.refresh_from_db(from_queryset=Check.objects.select_for_update())
        ping = self.pings.create()
        if self.last_ping and ping.received_at <= self.last_ping:
            return ping

        # A late ping can arrive between scans, or while the worker is offline.
        self.mark_timeout(ping.received_at)
        if self.down_since is not None:
            self._record_change(Flip.Kind.RECOVERY, ping.received_at)
            self.down_since = None
        self.last_ping = ping.received_at
        self.next_scan = self.alert_after
        self.save(update_fields=["last_ping", "down_since", "next_scan"])
        return ping

    def _record_change(self, kind, occurred_at):
        # The transition and its deliveries commit in the same transaction.
        flip = self.flips.create(kind=kind, occurred_at=occurred_at)
        channels = Channel.objects.filter(
            models.Q(target=None) | models.Q(target=self), project=self.project_id, enabled=True
        )
        Notification.objects.bulk_create([
            Notification(flip=flip, channel=channel, channel_name=str(channel))
            for channel in channels
        ])

    def __str__(self):
        return self.name


class Ping(models.Model):
    owner = models.ForeignKey(Check, verbose_name="检查项", related_name="pings", on_delete=models.CASCADE)
    received_at = models.DateTimeField("上报时间", default=timezone.now, editable=False)

    class Meta:
        verbose_name = "心跳记录"
        verbose_name_plural = verbose_name
        ordering = ["-received_at", "-id"]
        indexes = [models.Index(fields=["owner", "-received_at"])]


class Flip(models.Model):
    class Kind(models.TextChoices):
        TIMEOUT = "timeout", "正常 → 故障（超时）"
        RECOVERY = "recovery", "故障 → 正常（恢复）"
        PAUSE = "pause", "暂停监控"
        RESUME = "resume", "恢复监控"

    owner = models.ForeignKey(Check, verbose_name="检查项", related_name="flips", on_delete=models.CASCADE)
    kind = models.CharField("状态变化", max_length=10, choices=Kind.choices)
    occurred_at = models.DateTimeField("发生时间")

    class Meta:
        verbose_name = "状态变化记录"
        verbose_name_plural = verbose_name
        ordering = ["-occurred_at", "-id"]
        indexes = [models.Index(fields=["owner", "-occurred_at"])]

    def __str__(self):
        return f"{self.owner} · {self.get_kind_display()}"


class Channel(models.Model):
    class Kind(models.TextChoices):
        EMAIL = "email", "邮件"
        WEBHOOK = "webhook", "Webhook"

    name = models.CharField("渠道名称", max_length=120)
    project = models.ForeignKey(Project, verbose_name="项目", on_delete=models.CASCADE)
    target = models.ForeignKey(
        Check, verbose_name="指定检查项", on_delete=models.CASCADE,
        null=True, blank=True, help_text="留空时接收该项目所有检查项的故障和恢复通知。",
    )
    kind = models.CharField("通知方式", max_length=10, choices=Kind.choices)
    email = models.EmailField("收件邮箱", blank=True, help_text="邮件渠道填写。未配置 SMTP 时仅生成本地预览。")
    webhook = models.URLField("Webhook 地址", max_length=2048, blank=True,
                              help_text="Webhook 渠道填写 HTTPS 地址，本机测试也可使用 HTTP。")
    signing_secret = models.CharField(
        "Webhook 签名密钥", max_length=128, blank=True,
        help_text="仅 Webhook：配置后请求带 X-Healthchecks-Signature（HMAC-SHA256）。",
    )
    enabled = models.BooleanField("启用", default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "通知渠道"
        verbose_name_plural = verbose_name

    def __str__(self):
        return f"{self.name}（{self.get_kind_display()}）"

    def clean(self):
        if self.target_id and self.target.project_id != self.project_id:
            raise ValidationError({"target": "请选择该项目下的检查项。"})
        if self.signing_secret and self.kind != self.Kind.WEBHOOK:
            raise ValidationError({"signing_secret": "仅 Webhook 渠道可填写签名密钥。"})
        if self.kind == self.Kind.EMAIL:
            if not self.email or self.webhook:
                raise ValidationError("邮件渠道请填写收件邮箱并留空 Webhook 地址。")
        elif self.kind == self.Kind.WEBHOOK:
            if not self.webhook or self.email:
                raise ValidationError("Webhook 渠道请填写地址并留空收件邮箱。")
            try:
                url = urlsplit(self.webhook)
                local = url.hostname in {"localhost", "127.0.0.1", "::1"}
                if url.scheme != "https" and not (local and url.scheme == "http"):
                    raise ValueError
                if not url.hostname or url.username is not None or url.fragment or url.port == 0:
                    raise ValueError
            except ValueError:
                raise ValidationError({"webhook": "请填写有效的 HTTPS 地址或本机 HTTP 地址。"}) from None


class Notification(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "待发送"
        RETRYING = "retrying", "等待重试"
        SENDING = "sending", "发送中"
        SENT = "sent", "已发送"
        PREVIEW = "preview", "本地预览"
        FAILED = "failed", "发送失败"
        CANCELLED = "cancelled", "已取消"

    flip = models.ForeignKey(Flip, on_delete=models.CASCADE, verbose_name="状态变化")
    channel = models.ForeignKey(Channel, on_delete=models.SET_NULL, null=True, verbose_name="通知渠道")
    channel_name = models.CharField("渠道", max_length=150)
    status = models.CharField("发送状态", max_length=12, choices=Status.choices,
                              default=Status.QUEUED, db_index=True)
    queued_at = models.DateTimeField("创建时间", default=timezone.now)
    started_at = models.DateTimeField("开始时间", null=True)
    finished_at = models.DateTimeField("完成时间", null=True)
    message = models.TextField("通知内容", blank=True)
    detail = models.CharField("发送结果", max_length=250, blank=True)
    attempts = models.PositiveSmallIntegerField("已尝试次数", default=0, editable=False)
    next_attempt_at = models.DateTimeField("下次尝试时间", null=True, blank=True, editable=False)

    class Meta:
        verbose_name = "通知记录"
        verbose_name_plural = verbose_name
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(fields=["flip", "channel"], name="one_delivery_per_flip_channel"),
        ]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="notification_due_idx"),
        ]

    def __str__(self):
        return f"{self.channel_name} · {self.get_status_display()}"
