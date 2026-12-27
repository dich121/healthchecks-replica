import json
from django.test import TestCase

from checks.models import Check, Project
from healthagent.loop import AgentLoop, ModelError, ScriptedModel
from healthagent.tools import ToolRegistry, state_code


def call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}


def tool_message(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


class AgentLoopTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name="Agent 项目")
        self.check = Check.objects.create(project=self.project, name="backup")
        self.registry = ToolRegistry(self.project, allow_writes=True)

    def test_tool_loop_executes_list_then_ping_then_answers(self):
        model = ScriptedModel([
            tool_message(call("c1", "list_checks", {})),
            tool_message(call("c2", "ping_check", {"check_id": self.check.pk})),
            {"role": "assistant", "content": "已上报 backup 心跳，状态 up。"},
        ])
        result = AgentLoop(model, self.registry).run("给 backup 上报心跳")
        self.assertTrue(result.finished)
        self.assertEqual(result.steps, 3)
        self.assertIn("up", result.answer)
        self.check.refresh_from_db()
        self.assertIsNotNone(self.check.last_ping)
        self.assertEqual(state_code(self.check), "up")
        self.assertEqual(len(model.calls), 3)
        tools = [tool["function"]["name"] for tool in model.calls[0]["tools"]]
        self.assertIn("list_checks", tools)
        self.assertIn("ping_check", tools)
        tool_messages = [message for message in result.messages if message["role"] == "tool"]
        self.assertEqual(len(tool_messages), 2)
        self.assertTrue(json.loads(tool_messages[1]["content"])["ok"])
        self.assertEqual([event["type"] for event in result.trace],
                         ["assistant", "tool", "assistant", "tool", "assistant"])

    def test_invalid_json_arguments_are_fed_back_to_the_model(self):
        model = ScriptedModel([
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "bad1", "type": "function",
                "function": {"name": "list_checks", "arguments": "{not json"}}]},
            {"role": "assistant", "content": "参数有误，我重新检查。"},
        ])
        result = AgentLoop(model, self.registry).run("看看状态")
        self.assertTrue(result.finished)
        tool_message = next(m for m in result.messages if m["role"] == "tool")
        self.assertEqual(json.loads(tool_message["content"])["error"]["code"],
                         "invalid_arguments_json")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(result.trace[1]["ok"], False)

    def test_step_limit_returns_unfinished_result(self):
        model = ScriptedModel([
            tool_message(call("c1", "list_checks", {})),
            tool_message(call("c2", "list_checks", {})),
        ])
        result = AgentLoop(model, self.registry, max_steps=2).run("看看状态")
        self.assertFalse(result.finished)
        self.assertEqual(result.steps, 2)
        self.assertIn("最大工具调用步数", result.answer)
        self.assertEqual(len(model.calls), 2)

    def test_direct_answer_uses_one_step(self):
        model = ScriptedModel([{"role": "assistant", "content": "你好，请告诉我项目。"}])
        result = AgentLoop(model, self.registry).run("你好")
        self.assertTrue(result.finished)
        self.assertEqual(result.steps, 1)
        self.assertEqual(result.answer, "你好，请告诉我项目。")
        self.assertEqual(len(result.trace), 1)

    def test_multiple_tool_calls_in_one_assistant_message(self):
        model = ScriptedModel([
            tool_message(call("a", "list_checks", {}),
                         call("b", "get_check", {"check_id": self.check.pk})),
            {"role": "assistant", "content": "完成。"},
        ])
        result = AgentLoop(model, self.registry).run("查看详情")
        self.assertTrue(result.finished)
        self.assertEqual(result.steps, 2)
        self.assertEqual(len([m for m in result.messages if m["role"] == "tool"]), 2)
        self.assertEqual([e["name"] for e in result.trace if e["type"] == "tool"],
                         ["list_checks", "get_check"])
