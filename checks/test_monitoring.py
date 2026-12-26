from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .availability import availability
from .forms import CheckForm
from .management.commands.sendalerts import scan_timeouts
from .models import Check, Flip, Notification, Project, WorkerStatus


class MonitoringTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("owner")
        self.client.force_login(self.user)
        self.project = Project.objects.create(name="生产", owner=self.user)
        self.check = Check.objects.create(project=self.project, name="备份", period=15, grace=2)
        self.args = [self.project.pk, self.check.pk]

    def test_weekday_schedule_uses_beijing_time(self):
        self.check.last_ping = datetime(2026, 12, 18, 18, 5, tzinfo=UTC)
        self.check.save()
        response = self.client.post(reverse("edit_check", args=self.args), {
            "name": self.check.name, "cron": "0 2 * * 1-5", "grace": 5,
        }, follow=True)
        self.assertContains(response, "2026-12-21 02:05:00")
        self.check.refresh_from_db()
        self.assertEqual(self.check.period, 15)
        self.assertEqual(self.check.alert_after, datetime(2026, 12, 20, 18, 5, tzinfo=UTC))
        self.assertFalse(self.check.mark_timeout(self.check.alert_after - timedelta(seconds=1)))
        self.assertTrue(self.check.mark_timeout(self.check.alert_after))

    def test_invalid_cron(self):
        for expression in ["* * *", "0 32 * * *", "0 0 31 2 *", "* * * * * *"]:
            form = CheckForm({"name": "备份", "cron": expression, "grace": 0})
            self.assertIn("cron", form.errors)

    def test_deadline_index_skips_future_checks_and_tracks_edits(self):
        ping = self.check.record_ping()
        self.assertEqual(self.check.next_scan, ping.received_at + timedelta(minutes=17))
        with patch.object(Check, "mark_timeout") as mark:
            self.assertEqual(scan_timeouts(), 0)
            mark.assert_not_called()
        Check.objects.filter(pk=self.check.pk).update(period=1, grace=0)
        self.assertEqual(scan_timeouts(), 0)
        self.check.refresh_from_db()
        self.assertEqual(self.check.next_scan, ping.received_at + timedelta(minutes=1))
        with patch("django.utils.timezone.now", return_value=self.check.next_scan):
            self.assertEqual(scan_timeouts(), 1)
            self.assertEqual(scan_timeouts(), 0)

    def test_health_indicates_stale_worker(self):
        url = reverse("health")
        self.assertEqual(self.client.get(url).status_code, 503)
        WorkerStatus.objects.create(pk=1, last_scan=timezone.now())
        self.assertEqual(self.client.get(url).json(), {"status": "ok"})
        WorkerStatus.objects.update(last_scan=timezone.now() - timedelta(seconds=40))
        self.assertEqual(self.client.get(url).status_code, 503)
        self.assertContains(self.client.get(reverse("overview", args=[self.project.pk])), "监控进程未响应")

    def test_history_scope_pagination_and_filters(self):
        self.check.pings.bulk_create([self.check.pings.model(owner=self.check) for _ in range(31)])
        self.check.set_paused(True)
        url = reverse("history", args=self.args)
        second = self.client.get(url, {"page": 2})
        self.assertContains(second, "心跳上报成功", count=1)
        changes = self.client.get(url, {"type": "changes"})
        self.assertContains(changes, "暂停监控")
        self.assertNotContains(changes, "心跳上报成功")
        self.client.force_login(get_user_model().objects.create_user("stranger"))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_pause_and_resume_are_idempotent(self):
        ping = self.check.record_ping()
        pause = reverse("pause", args=self.args)
        resume = reverse("resume", args=self.args)
        self.assertEqual(self.client.get(pause).status_code, 405)
        self.client.post(pause)
        self.client.post(pause)
        self.assertFalse(self.check.mark_timeout(ping.received_at + timedelta(hours=2)))
        self.assertContains(self.client.get(reverse("overview", args=[self.project.pk])), "已暂停")
        self.check.record_ping()
        self.assertEqual(self.check.status, "已暂停")
        self.assertIsNone(self.check.alert_after)
        later = ping.received_at + timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=later):
            self.assertEqual(scan_timeouts(), 0)
            self.client.post(resume)
            self.client.post(resume)
        self.check.refresh_from_db()
        self.assertEqual(self.check.alert_after, later + timedelta(minutes=17))
        self.assertEqual(list(self.check.flips.order_by("id").values_list("kind", flat=True)), ["pause", "resume"])
        self.assertFalse(Notification.objects.exists())

    def test_waiting_check_and_cross_project_pause(self):
        self.check.set_paused(True)
        self.check.set_paused(False)
        self.assertIsNone(availability(self.check, timezone.now(), 7))
        self.assertEqual(self.check.status, "等待首次心跳")
        stranger = get_user_model().objects.create_user("another")
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(reverse("pause", args=self.args)).status_code, 404)

    def test_window_accounts_for_open_outage_and_excludes_pauses(self):
        now = timezone.now()
        self.check.pings.create(received_at=now - timedelta(days=10))
        for days, kind in [(8, "timeout"), (6, "recovery"), (5, "pause"), (3, "resume"), (1, "timeout")]:
            self.check.flips.create(kind=kind, occurred_at=now - timedelta(days=days))
        result = availability(self.check, now, 7)
        self.assertAlmostEqual(result["percent"], 60)
        self.assertEqual(result["minutes_down"], 2880)
        self.assertAlmostEqual(availability(self.check, now, 30)["percent"], 62.5)
