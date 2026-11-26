import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from scripts.probe_deepseek import DEFAULT_MODEL, EMPLOYEE, TEXT_MARKER, TOOL, main, probe_capabilities
from scripts.probe_deepseek import verify_failure


USAGE = {"prompt_tokens": 43, "completion_tokens": 12, "total_tokens": 55}


def event_stream(*events, done=True):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return BytesIO((body + ("data: [DONE]\n\n" if done else "")).encode())


def regular_response():
    return BytesIO(json.dumps({"choices": [{"message": {"content": TEXT_MARKER}}], "usage": USAGE}).encode())


def tool_response(last_fragment='"office"]}', *, done=True):
    return event_stream(
        {
            "choices": [
                {"delta": {"tool_calls": [{
                    "index": 0, "id": "call_fixture", "type": "function",
                    "function": {"name": TOOL["function"]["name"], "arguments": '{"employee_id":"00'},
                }]}}
            ]
        },
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '1","fields":["department",'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": last_fragment}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": USAGE},
        done=done,
    )


def text_stream(*, usage=USAGE, done=True):
    return event_stream(
        {"choices": [{"delta": {"content": EMPLOYEE["department"]}}], "usage": None},
        {"choices": [{"delta": {"content": EMPLOYEE["office"]}}], "usage": None},
        {"choices": [{"delta": {"content": ""}, "finish_reason": "stop"}], "usage": usage},
        done=done,
    )


class DeepSeekProbeTests(TestCase):
    def test_assistant_round_trip_assembles_split_arguments_and_final_usage(self):
        send = Mock(side_effect=[regular_response(), tool_response(), text_stream()])

        result = probe_capabilities(send, DEFAULT_MODEL)

        self.assertTrue(all(check["status"] == "verified" for check in result.values()))
        self.assertEqual(result["tool_arguments"]["employee_id"], "001")
        self.assertEqual(result["tool_arguments"]["argument_fragments"], 3)
        self.assertEqual(result["usage"]["requests"], dict.fromkeys(("text", "tool", "stream"), USAGE))
        decision = send.call_args_list[1].args[0]
        self.assertEqual(decision["tool_choice"], "auto")
        self.assertEqual(decision["thinking"], {"type": "disabled"})
        self.assertTrue(decision["stream_options"]["include_usage"])
        final = send.call_args_list[2].args[0]
        self.assertEqual(final["tool_choice"], "none")
        self.assertEqual(final["messages"][-2]["tool_calls"][0]["id"], "call_fixture")
        self.assertEqual(final["messages"][-1]["tool_call_id"], "call_fixture")
        self.assertEqual(json.loads(final["messages"][-1]["content"]), {
            "department": EMPLOYEE["department"], "office": EMPLOYEE["office"],
        })

    def test_invalid_arguments_block_tool_roundtrip_but_permit_text_stream_check(self):
        send = Mock(side_effect=[regular_response(), tool_response('"unexpected"]}'), text_stream()])
        result = probe_capabilities(send, DEFAULT_MODEL)
        self.assertEqual(result["function_calling"]["status"], "verified")
        self.assertEqual(result["tool_arguments"]["status"], "failed")
        self.assertEqual(result["tool_roundtrip"]["status"], "not_verified")
        self.assertEqual(result["streaming"]["status"], "verified")
        self.assertNotIn("tools", send.call_args_list[-1].args[0])

    def test_truncated_tool_stream_does_not_count_as_a_complete_call(self):
        send = Mock(side_effect=[regular_response(), tool_response(done=False), text_stream()])
        result = probe_capabilities(send, DEFAULT_MODEL)
        self.assertEqual(result["function_calling"]["status"], "failed")
        self.assertEqual(result["tool_arguments"]["status"], "not_verified")

    def test_missing_usage_and_truncated_answer_do_not_pass(self):
        send = Mock(side_effect=[regular_response(), tool_response(), text_stream(usage=None, done=False)])
        result = probe_capabilities(send, DEFAULT_MODEL)
        self.assertEqual(result["streaming"]["status"], "failed")
        self.assertEqual(result["tool_roundtrip"]["status"], "failed")
        self.assertEqual(result["usage"]["status"], "failed")

    def test_bad_key_is_a_sanitized_401_and_stops_other_capability_requests(self):
        upstream = HTTPError("https://api.deepseek.com", 401, "untrusted details", {}, BytesIO(b"response"))
        send = Mock(side_effect=upstream)
        result = probe_capabilities(send, DEFAULT_MODEL)
        self.assertEqual(result["text"], {"status": "failed", "error": "authentication", "http_status": 401})
        self.assertEqual(result["function_calling"]["status"], "not_verified")
        send.assert_called_once()

    def test_timeout_and_other_network_failure_are_distinct(self):
        timeout = Mock(side_effect=URLError(TimeoutError("untrusted details")))
        rejected = Mock(side_effect=URLError(ConnectionRefusedError("untrusted details")))
        self.assertEqual(verify_failure(timeout, DEFAULT_MODEL, "client_timeout"), {
            "status": "verified", "error": "client_timeout",
        })
        self.assertEqual(verify_failure(rejected, DEFAULT_MODEL, "client_timeout"), {
            "status": "failed", "error": "network_error",
        })

    def test_invalid_host_is_rejected_before_creating_a_sender(self):
        with (
            patch.dict("os.environ", {
                "DEEPSEEK_API_KEY": "synthetic-key", "DEEPSEEK_BASE_URL": "https://api.deepseek.com.example.test",
            }, clear=True),
            patch("sys.argv", ["probe_deepseek"]),
            patch("builtins.print") as output,
            patch("scripts.probe_deepseek.make_sender") as sender,
        ):
            self.assertEqual(main(), 2)
        sender.assert_not_called()
        self.assertNotIn("synthetic-key", output.call_args.args[0])
