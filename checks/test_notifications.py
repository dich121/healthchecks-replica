import hashlib
import hmac
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Channel, Check, Notification, Project
from .notifications import MAX_ATTEMPTS, dispatch_pending, post_webhook


@override_settings(EMAIL_HOST="smtp.example.test", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NotificationTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="运维")
        self.check = Check.objects.create(
            project=self.project, name="备份", last_ping=timezone.now() - timedelta(hours=2),
        )
        self.email = Channel.objects.create(
            name="值班", project=self.project, kind="email", email="ops@example.test",
        )

    def webhook(self, **extra):
        return Channel.objects.create(
            project=self.project, target=self.check, kind="webhook",
            name="回调", webhook="https://hooks.example.test/events", **extra,
        )

    def test_email_for_each_transition_only_once(self):
        call_command("sendalerts", once=True)
        call_command("sendalerts", once=True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("超时", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, [self.email.email])
        self.client.post(self.check.ping_path)
        self.client.get(self.check.ping_path)
        self.assertEqual(len(mail.outbox), 1)
        dispatch_pending()
        dispatch_pending()
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("恢复", mail.outbox[1].subject)
        self.assertEqual(Notification.objects.filter(status="sent").count(), 2)

    @override_settings(EMAIL_HOST="")
    def test_admin_local_preview_and_channel_creation(self):
        self.client.force_login(get_user_model().objects.create_superuser("tester"))
        response = self.client.post(reverse("admin:checks_channel_add"), {
            "project": self.project.pk, "target": self.check.pk,
            "name": "测试邮箱", "kind": "email", "email": "test@example.test", "enabled": "on",
        })
        self.assertEqual(response.status_code, 302)
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        self.assertFalse(mail.outbox)
        self.assertEqual(Notification.objects.filter(status="preview").count(), 2)
        item = Notification.objects.first()
        listing = self.client.get(reverse("admin:checks_notification_changelist"))
        self.assertContains(listing, "本地预览")
        detail = self.client.get(reverse("admin:checks_notification_change", args=[item.pk]))
        self.assertContains(detail, "备份")
        self.assertContains(detail, "超时")

    @patch("checks.notifications.post_webhook", side_effect=[503, 204, 204])
    def test_late_ping_webhook_order_and_independent_channels(self, post):
        hook = Channel.objects.create(
            project=self.project, target=self.check, kind="webhook",
            name="本机服务", webhook="http://127.0.0.1:8099/events",
        )
        self.check.record_ping()
        dispatch_pending()
        # 5xx waits for a retry and still blocks the later recovery event.
        self.assertEqual([call.args[1]["event"] for call in post.call_args_list], ["timeout"])
        self.assertNotIn(str(self.check.code), str(post.call_args_list))
        results = Notification.objects.filter(channel=hook).order_by("id")
        self.assertEqual(list(results.values_list("status", flat=True)), ["retrying", "queued"])
        self.assertEqual(results.first().detail, "HTTP 503")
        self.assertEqual(len(mail.outbox), 2)

        Notification.objects.filter(channel=hook, status="retrying").update(
            next_attempt_at=timezone.now() - timedelta(seconds=1)
        )
        dispatch_pending()
        self.assertEqual(
            [call.args[1]["event"] for call in post.call_args_list],
            ["timeout", "timeout", "recovery"],
        )
        self.assertEqual(list(results.values_list("status", flat=True)), ["sent", "sent"])

    def test_target_and_project_scope(self):
        other = Check.objects.create(project=self.project, name="同步")
        self.email.target = other
        self.email.save()
        Channel.objects.create(name="已停用", project=self.project, kind="email", enabled=False)
        other_project = Project.objects.create(name="其他项目")
        Channel.objects.create(name="其他项目", project=other_project, kind="email")
        self.check.record_ping()
        self.assertFalse(Notification.objects.exists())
        self.email.project = other_project
        with self.assertRaises(ValidationError):
            self.email.full_clean()

    def test_changed_destination_cancels_pending_event(self):
        self.check.mark_timeout(timezone.now())
        Notification.objects.update(queued_at=timezone.now() - timedelta(seconds=1))
        self.email.email = "new@example.test"
        self.email.save()
        dispatch_pending()
        self.assertEqual(Notification.objects.get().status, "cancelled")
        self.assertFalse(mail.outbox)

    def test_in_flight_timeout_precedes_recovery(self):
        self.check.record_ping()
        first, second = Notification.objects.order_by("pk")
        first.status = "sending"
        first.started_at = timezone.now()
        first.save()
        dispatch_pending()
        second.refresh_from_db()
        self.assertEqual(second.status, "queued")
        first.started_at -= timedelta(minutes=6)
        first.save()
        dispatch_pending()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, "failed")
        self.assertEqual(second.status, "sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_invalid_channel_rejected(self):
        for url in ["http://example.test/events", "ftp://example.test", "https://u:p@example.test"]:
            with self.subTest(url=url), self.assertRaises(ValidationError):
                Channel(project=self.project, name="测试", kind="webhook", webhook=url).full_clean()

    @patch("checks.notifications.post_webhook", side_effect=[503, 204])
    def test_transient_failure_retries_then_succeeds(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual((item.status, item.attempts), ("retrying", 1))
        self.assertEqual((item.next_attempt_at - item.started_at).total_seconds(), 60)
        self.assertIsNone(item.finished_at)
        dispatch_pending()
        self.assertEqual(post.call_count, 1)
        dispatch_pending(now=item.next_attempt_at)
        item.refresh_from_db()
        self.assertEqual(post.call_count, 2)
        self.assertEqual((item.status, item.attempts), ("sent", 2))
        self.assertIsNone(item.next_attempt_at)
        self.assertIsNotNone(item.finished_at)
        self.assertEqual(
            post.call_args_list[0].args[1]["notification_id"],
            post.call_args_list[1].args[1]["notification_id"],
        )

    @patch("checks.notifications.post_webhook", return_value=400)
    def test_permanent_webhook_failure_is_not_retried(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual((item.status, item.attempts), ("failed", 1))
        self.assertEqual(item.detail, "HTTP 400")
        self.assertIsNone(item.next_attempt_at)
        dispatch_pending(now=timezone.now() + timedelta(days=1))
        self.assertEqual(post.call_count, 1)

    @patch("checks.notifications.post_webhook", side_effect=[502, 502, 502])
    def test_retry_exhaustion_stops_at_max_attempts(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual((item.status, item.attempts), ("retrying", 1))
        dispatch_pending(now=item.next_attempt_at)
        item.refresh_from_db()
        self.assertEqual((item.status, item.attempts), ("retrying", 2))
        self.assertEqual((item.next_attempt_at - item.started_at).total_seconds(), 300)
        dispatch_pending(now=item.next_attempt_at)
        item.refresh_from_db()
        self.assertEqual((item.status, item.attempts), ("failed", MAX_ATTEMPTS))
        self.assertIsNone(item.next_attempt_at)
        self.assertIsNotNone(item.finished_at)
        dispatch_pending(now=timezone.now() + timedelta(days=1))
        self.assertEqual(post.call_count, MAX_ATTEMPTS)

    @patch("checks.notifications.post_webhook", side_effect=TimeoutError("timed out"))
    def test_network_timeout_is_retryable(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual(item.status, "retrying")
        self.assertEqual(item.detail, "发送异常（TimeoutError）")

    @patch("checks.notifications.post_webhook", side_effect=ValueError("https://secret.example.test"))
    def test_unknown_exception_is_permanent_and_text_is_hidden(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual((item.status, item.attempts), ("failed", 1))
        self.assertEqual(item.detail, "发送异常（ValueError）")
        self.assertNotIn("secret.example.test", item.detail)
        self.assertIsNone(item.next_attempt_at)

    @patch("checks.notifications.post_webhook", return_value=204)
    def test_webhook_signing_secret_comes_from_channel(self, post):
        hook = self.webhook(signing_secret="s3cret")
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        self.assertEqual(post.call_args.kwargs["signing_secret"], "s3cret")

    @patch("checks.notifications.HTTPSConnection")
    def test_webhook_signature_covers_exact_body(self, connection):
        connection.return_value.getresponse.return_value.status = 204
        body = {"event": "timeout", "notification_id": 7}
        code = post_webhook("https://hooks.example.test/events?x=1", body, "s3cret")
        self.assertEqual(code, 204)
        args, kwargs = connection.return_value.request.call_args
        raw = kwargs["body"]
        expected = "sha256=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
        self.assertEqual(kwargs["headers"]["X-Healthchecks-Signature"], expected)
        self.assertEqual(args[:2], ("POST", "/events?x=1"))

    def test_signing_secret_is_only_for_webhook(self):
        with self.assertRaises(ValidationError):
            Channel(project=self.project, name="邮箱", kind="email", email="a@example.test",
                    signing_secret="s3cret").full_clean()

    def test_admin_action_requeues_failed_notification(self):
        self.email.delete()
        hook = self.webhook()
        with patch("checks.notifications.post_webhook", return_value=400):
            self.check.mark_timeout(timezone.now())
            dispatch_pending()
        item = Notification.objects.get(channel=hook)
        self.assertEqual(item.status, "failed")
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        url = reverse("admin:checks_notification_changelist")
        self.assertContains(self.client.get(url), "重新发送所选失败通知")
        self.client.post(url, {"action": "retry_failed", "_selected_action": [item.pk]}, follow=True)
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")
        self.assertEqual(item.attempts, 0)
        self.assertEqual(item.detail, "管理员已重新排队")
        self.assertIsNotNone(item.next_attempt_at)
        self.assertIsNone(item.finished_at)

    @patch("checks.notifications.post_webhook", return_value=503)
    def test_notification_page_shows_retry_state(self, post):
        hook = self.webhook()
        self.check.mark_timeout(timezone.now())
        dispatch_pending()
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        response = self.client.get(reverse("notifications", args=[self.project.pk]), {"status": "retrying"})
        self.assertContains(response, "等待重试")
        self.assertContains(response, "已尝试 1 次")
        self.assertContains(response, "下次自动重试")
        self.assertEqual(list(response.context["page"]), [Notification.objects.get(channel=hook)])