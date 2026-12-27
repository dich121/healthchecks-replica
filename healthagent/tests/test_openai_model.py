import io
import json
import os
from unittest.mock import patch

from django.test import SimpleTestCase

from healthagent.loop import ModelError, OpenAICompatibleModel


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class OpenAIModelTests(SimpleTestCase):
    def test_request_has_auth_tools_and_parses_tool_call(self):
        reply = {"choices": [{"message": {"role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function",
                "function": {"name": "list_checks", "arguments": "{}"}}]}}]}
        tools = [{"type": "function", "function": {
            "name": "list_checks", "description": "list checks", "parameters": {"type": "object"}}}]
        with patch("urllib.request.urlopen", return_value=FakeResponse(
                  json.dumps(reply).encode("utf-8"))) as mocked:
            reply_message = OpenAICompatibleModel("test-key", "test-model",
                base_url="https://example.test/v1/").complete(
                [{"role": "user", "content": "hi"}], tools)

        self.assertEqual(reply_message["tool_calls"][0]["function"]["name"], "list_checks")
        request = mocked.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertEqual(headers["authorization"], "Bearer test-key")
        self.assertEqual(headers["content-type"], "application/json")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["tools"], tools)
        self.assertEqual(payload["messages"][0]["content"], "hi")
        self.assertEqual(mocked.call_args.kwargs["timeout"], 60.0)

    def test_from_env_reads_key_base_url_and_model(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "env-key",
                                    "OPENAI_MODEL": "env-model",
                                    "OPENAI_BASE_URL": "https://llm.test/v1"}):
            model = OpenAICompatibleModel.from_env()
        self.assertEqual(model.api_key, "env-key")
        self.assertEqual(model.model, "env-model")
        self.assertEqual(model.base_url, "https://llm.test/v1")
        with patch.dict(os.environ, {"OPENAI_API_KEY": ""}):
            with self.assertRaises(ModelError):
                OpenAICompatibleModel.from_env()

    def test_malformed_response_raises_model_error(self):
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"not json")):
            with self.assertRaises(ModelError):
                OpenAICompatibleModel("key", "model").complete([], [])
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"{}")):
            with self.assertRaises(ModelError):
                OpenAICompatibleModel("key", "model").complete([], [])

    def test_normal_content_without_tool_calls_is_returned(self):
        reply = {"choices": [{"message": {"role": "assistant", "content": "plain"}}]}
        with patch("urllib.request.urlopen", return_value=FakeResponse(
                  json.dumps(reply).encode())):
            message = OpenAICompatibleModel("key", "model").complete([], [])
        self.assertEqual(message, {"role": "assistant", "content": "plain"})
        self.assertNotIn("tool_calls", message)
