from django.test import TestCase

from checks.models import Check, Project
from healthagent.tools import ToolRegistry, build_registry, state_code


class ToolRegistryTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Agent 项目")
        self.other = Project.objects.create(name="另一个项目")
        self.registry = ToolRegistry(self.project, allow_writes=True)

    def test_list_checks_scopes_to_project_and_filters_state(self):
        mine = Check.objects.create(project=self.project, name="backup", period=5, grace=1)
        Check.objects.create(project=self.other, name="other-check")
        listed = self.registry.call("list_checks")
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["result"]["count"], 1)
        self.assertEqual(listed["result"]["checks"][0]["id"], mine.pk)
        self.assertEqual(listed["result"]["checks"][0]["state"], "waiting")
        self.assertEqual(self.registry.call("list_checks", {"state": "up"})["result"]["count"], 0)
        self.assertEqual(self.registry.call("list_checks", {}).get("ok"), True)

    def test_create_check_validates_and_persists(self):
        created = self.registry.call("create_check", {"name": "nightly", "period_minutes": 5, "grace_minutes": 2})
        self.assertTrue(created["ok"], created)
        check = Check.objects.get(pk=created["result"]["check"]["id"])
        self.assertEqual(check.name, "nightly")
        self.assertEqual(check.period, 5)
        self.assertEqual(check.grace, 2)
        self.assertEqual(check.project_id, self.project.pk)
        self.assertEqual(self.registry.call("create_check", {"name": ""})["ok"], False)
        self.assertEqual(self.registry.call("create_check", {"name": "bad", "period_minutes": 0})["error"]["code"], "invalid_arguments")
        self.assertEqual(self.registry.call("create_check", {"name": "bad", "surprise": 1})["ok"], False)

    def test_ping_pause_resume_and_get_check(self):
        check = Check.objects.create(project=self.project, name="backup")
        pinged = self.registry.call("ping_check", {"check_id": check.pk})
        self.assertTrue(pinged["ok"], pinged)
        self.assertEqual(pinged["result"]["check"]["state"], "up")
        detail = self.registry.call("get_check", {"check_id": check.pk})
        self.assertTrue(detail["ok"])
        self.assertEqual(detail["result"]["ping_count"], 1)
        self.assertEqual(detail["result"]["check"]["state"], "up")

        paused = self.registry.call("pause_check", {"check_id": check.pk})
        self.assertTrue(paused["result"]["changed"])
        self.assertEqual(paused["result"]["check"]["state"], "paused")
        self.assertFalse(self.registry.call("pause_check", {"check_id": check.pk})["result"]["changed"])
        resumed = self.registry.call("resume_check", {"check_id": check.pk})
        self.assertEqual(resumed["result"]["check"]["state"], "up")
        self.assertTrue(resumed["result"]["changed"])
        self.assertGreaterEqual(len(self.registry.call("get_check", {"check_id": check.pk})["result"]["recent_flips"]), 1)

    def test_other_project_check_is_not_found(self):
        foreign = Check.objects.create(project=self.other, name="secret")
        outcome = self.registry.call("get_check", {"check_id": foreign.pk})
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["error"]["code"], "not_found")
        self.assertEqual(self.registry.call("ping_check", {"check_id": foreign.pk})["ok"], False)

    def test_read_only_registry_hides_and_rejects_write_tools(self):
        registry = build_registry(self.project, allow_writes=False)
        names = [tool["function"]["name"] for tool in registry.openai_tools()]
        self.assertEqual(names, ["list_checks", "get_check"])
        self.assertFalse(registry.call("create_check", {"name": "x"})["ok"])
        self.assertEqual(Check.objects.filter(project=self.project).count(), 0)
        self.assertEqual(len(registry.openai_tools()), 2)

    def test_unknown_tool_and_invalid_arguments_are_reported_as_data(self):
        self.assertEqual(self.registry.call("no_such_tool")["error"]["code"], "unknown_tool")
        self.assertEqual(self.registry.call("list_checks", {"state": "broken"})["error"]["code"], "invalid_arguments")
        self.assertEqual(self.registry.call("list_checks", [])["error"]["code"], "invalid_arguments")
        self.assertEqual(self.registry.call("get_check", {})["error"]["code"], "invalid_arguments")

    def test_state_code_handles_waiting_up_down_paused(self):
        check = Check.objects.create(project=self.project, name="state")
        self.assertEqual(state_code(check), "waiting")
        check.record_ping()
        self.assertEqual(state_code(check), "up")
        check.set_paused(True)
        self.assertEqual(state_code(check), "paused")
        check.set_paused(False)
        self.assertEqual(state_code(check), "up")
        check.down_since = check.last_ping
        check.save()
        self.assertEqual(state_code(check), "down")