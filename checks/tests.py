from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .management.commands.sendalerts import scan_timeouts
from .models import Check, Flip, Ping, Project


class CreationTests(TestCase):
    def test_admin_creates_check_and_displays_url(self):
        self.client.force_login(get_user_model().objects.create_superuser("tester"))
        self.client.post("/admin/checks/project/add/", {"name": "Operations"})
        project = Project.objects.get()
        response = self.client.post("/admin/checks/check/add/", {
            "project": project.pk, "name": "Backup", "period": 60, "grace": 10
        }, follow=True)
        check = Check.objects.get(project=project)
        self.assertContains(response, f"http://testserver/ping/{check.code}")


class PingTests(TestCase):
    def setUp(self):
        project = Project.objects.create(name="Operations")
        self.check = Check.objects.create(project=project, name="Backup")
        self.other = Check.objects.create(project=project, name="Sync")

    def test_browser_and_script_pings(self):
        self.assertIsNone(self.check.alert_after)
        client = Client(enforce_csrf_checks=True)
        for send in (client.get, client.post):
            response = send(self.check.ping_path)
            self.assertEqual(response.content, b"OK")
            self.assertIn("no-store", response["Cache-Control"])
            self.check.refresh_from_db()
            latest = self.check.pings.first()
            self.assertEqual(self.check.last_ping, latest.received_at)
            self.assertEqual(self.check.alert_after, latest.received_at + timedelta(minutes=70))
        self.assertEqual(self.check.pings.count(), 2)
        self.other.refresh_from_db()
        self.assertIsNone(self.other.last_ping)

    def test_invalid_requests_do_not_record_pings(self):
        self.assertEqual(self.client.get("/ping/你的UUID").status_code, 404)
        self.assertEqual(self.client.post(f"/ping/{uuid4()}").status_code, 404)
        self.assertEqual(self.client.head(self.check.ping_path).status_code, 405)
        self.assertFalse(Ping.objects.exists())

    def test_admin_shows_url_scoped_history_and_recalculated_deadline(self):
        self.client.force_login(get_user_model().objects.create_superuser("tester"))
        ping = self.check.record_ping()
        self.other.record_ping()
        detail = reverse("admin:checks_check_change", args=[self.check.pk])
        history = reverse("admin:checks_ping_changelist") + f"?owner__id__exact={self.check.pk}"
        response = self.client.get(detail)
        self.assertContains(response, "http://testserver" + self.check.ping_path)
        self.assertContains(response, history)
        records = self.client.get(history)
        self.assertEqual(list(records.context["cl"].result_list), [ping])
        response = self.client.post(detail, {
            "name": "Backup", "project": self.check.project_id, "period": 15, "grace": 0,
        })
        self.assertEqual(response.status_code, 302)
        self.check.refresh_from_db()
        self.assertEqual(self.check.alert_after, ping.received_at + timedelta(minutes=15))


class TimeoutTests(TestCase):
    def setUp(self):
        project = Project.objects.create(name="Operations")
        self.check = Check.objects.create(project=project, name="Backup", period=1, grace=1)

    def test_deadline_and_repeated_scans(self):
        self.assertEqual(self.check.status, "等待首次心跳")
        self.assertEqual(scan_timeouts(), 0)
        self.check.record_ping()
        self.assertEqual(self.check.status, "正常")
        deadline = self.check.alert_after
        with patch("django.utils.timezone.now", return_value=deadline - timedelta(seconds=1)):
            self.assertEqual(scan_timeouts(), 0)
        with patch("django.utils.timezone.now", return_value=deadline):
            call_command("sendalerts", once=True)
            self.assertEqual(scan_timeouts(), 0)
        self.check.refresh_from_db()
        self.assertEqual(self.check.status, "故障")
        self.assertEqual(self.check.down_since, deadline)
        self.assertEqual(self.check.flips.get().occurred_at, deadline)

    def test_recovery_before_or_after_scan(self):
        for scan_first in (True, False):
            with self.subTest(scan_first=scan_first):
                check = Check.objects.create(
                    project=self.check.project, name="Sync", grace=0,
                    last_ping=timezone.now() - timedelta(hours=2),
                )
                deadline = check.alert_after
                if scan_first:
                    self.assertEqual(scan_timeouts(), 1)
                self.client.post(check.ping_path)
                self.client.get(check.ping_path)
                check.refresh_from_db()
                self.assertEqual(check.status, "正常")
                self.assertIsNone(check.down_since)
                failure, recovery = check.flips.order_by("id")
                self.assertEqual(failure.kind, Flip.Kind.TIMEOUT)
                self.assertEqual(failure.occurred_at, deadline)
                self.assertEqual(recovery.kind, Flip.Kind.RECOVERY)
                self.assertEqual(recovery.occurred_at, check.pings.earliest("id").received_at)

    def test_stale_scan_cannot_overwrite_schedule_or_ping(self):
        self.check.last_ping = timezone.now() - timedelta(seconds=30)
        self.check.save(update_fields=["last_ping"])
        deadline = self.check.alert_after
        Check.objects.update(grace=5)
        self.assertFalse(self.check.mark_timeout(deadline))
        self.check.refresh_from_db()
        deadline = self.check.alert_after
        self.client.post(self.check.ping_path)
        self.assertFalse(self.check.mark_timeout(deadline))
        self.assertFalse(Flip.objects.exists())

    def test_admin_displays_status_and_history(self):
        self.client.force_login(get_user_model().objects.create_superuser("tester"))
        self.check.record_ping()
        self.check.mark_timeout(self.check.alert_after)
        response = self.client.get(reverse("admin:checks_check_changelist"))
        self.assertContains(response, "故障")
        url = reverse("admin:checks_flip_changelist") + f"?owner__id__exact={self.check.pk}"
        self.assertContains(response, url)
        self.assertContains(self.client.get(url), Flip.Kind.TIMEOUT.label)
