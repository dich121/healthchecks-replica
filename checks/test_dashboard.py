from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Channel, Check, Ping, Project


class DashboardTests(TestCase):
    def setUp(self):
        self.legacy = Project.objects.create(name="已有项目")
        self.other = Check.objects.create(project=self.legacy, name="私有检查项")
        self.user = get_user_model().objects.create_user("operator")
        self.project = Project.objects.create(name="我的项目", owner=self.user)
        self.client.force_login(self.user)

    def test_registration_and_sign_in(self):
        self.client.logout()
        self.assertRedirects(self.client.get("/"), "/login/?next=/")
        password = uuid4().hex
        response = self.client.post(reverse("register"), {
            "username": "newuser", "password1": password, "password2": password,
        }, follow=True)
        self.assertContains(response, "新建项目")
        self.assertNotContains(response, self.legacy.name)
        self.client.post(reverse("new_project"), {"name": self.project.name})
        created = Project.objects.get(owner__username="newuser")
        self.client.post(reverse("logout"))
        response = self.client.post(reverse("login"), {
            "username": "newuser", "password": password,
        }, follow=True)
        self.assertEqual(response.context["project"], created)

    def test_cross_project_and_channel_access(self):
        for name in ("overview", "checks", "channels", "notifications"):
            self.assertEqual(self.client.get(reverse(name, args=[self.legacy.pk])).status_code, 404)
        for name in ("detail", "edit_check"):
            url = reverse(name, args=[self.project.pk, self.other.pk])
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(reverse("new_channel", args=[self.project.pk])).status_code, 403)

    def test_dashboard_totals_history_and_filter(self):
        response = self.client.post(reverse("new_check", args=[self.project.pk]), {
            "name": "日报", "period": 15, "grace": 1,
        }, follow=True)
        check = self.project.check_set.get()
        self.assertContains(response, check.ping_path)
        self.client.post(check.ping_path)
        check.refresh_from_db()
        Ping.objects.create(owner=check, received_at=timezone.now() - timedelta(days=2))
        self.other.record_ping()
        Check.objects.create(project=self.project, name="等待测试")
        home = reverse("overview", args=[self.project.pk])
        overview = self.client.get(home)
        self.assertEqual(overview.context["chart"]["total"], 1)
        self.assertEqual(overview.context["pending"], 1)
        self.assertNotContains(overview, self.other.name)
        week = self.client.get(home, {"range": "7d"})
        self.assertEqual(week.context["chart"]["total"], 2)
        self.assertEqual(len(week.context["chart"]["points"]), 7)
        listing = self.client.get(reverse("checks", args=[self.project.pk]), {"state": "up", "q": "日"})
        self.assertContains(listing, "日报")
        self.assertNotContains(listing, "等待测试")
        self.client.post(reverse("edit_check", args=[self.project.pk, check.pk]), {
            "name": "晚报", "period": 20, "grace": 2,
        })
        check.refresh_from_db()
        self.assertEqual(check.name, "晚报")
        self.assertEqual(check.last_ping, check.pings.latest("received_at").received_at)

    def test_admin_channel_project_validation(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        self.assertContains(self.client.get("/", follow=True), self.legacy.name)
        url = reverse("new_channel", args=[self.legacy.pk])
        data = {"name": "运维", "kind": "email", "email": "ops@example.test", "enabled": "on"}
        foreign = Check.objects.create(project=self.project, name="另一个项目")
        self.client.post(url, {**data, "target": foreign.pk})
        self.assertFalse(Channel.objects.exists())
        response = self.client.post(url, {**data, "target": self.other.pk}, follow=True)
        self.assertContains(response, "运维")
        channel = Channel.objects.get()
        response = self.client.post(reverse("edit_channel", args=[self.legacy.pk, channel.pk]), {
            "name": "推送", "kind": "webhook", "webhook": "https://example.org/events",
        }, follow=True)
        self.assertContains(response, "已停用")
        channel.refresh_from_db()
        self.assertEqual(channel.email, "")
        self.assertEqual(channel.kind, "webhook")
