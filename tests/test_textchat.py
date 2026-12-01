"""Exercise the text-mode tool loop with a fake OpenAI client (no Ollama needed)."""
import json
from types import SimpleNamespace as NS

from agent.textchat import agent_turn, openai_tools


def _msg(content="", calls=()):
    tcs = [
        NS(id=f"c{i}", function=NS(name=n, arguments=json.dumps(a)), model_dump=lambda n=n, a=a, i=i: {
            "id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}})
        for i, (n, a) in enumerate(calls)
    ]
    return NS(choices=[NS(message=NS(content=content, tool_calls=tcs or None))])


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kw):
        assert kw["tools"] == openai_tools()
        return self.replies.pop(0)


def test_tool_then_speech(cfg, box):
    client = FakeClient([
        _msg(calls=[("check_slot", {"start": "2026-11-12T17:00"})]),
        _msg("Quinta-feira, dia doze, às cinco da tarde serve. Confirma?"),
    ])
    messages = [{"role": "system", "content": "x"}]
    said = agent_turn(client, cfg, messages, box)
    assert "Confirma" in said
    assert messages[-2]["role"] == "tool" and json.loads(messages[-2]["content"])["ok"] is True


def test_dtmf_is_silent(cfg, box):
    client = FakeClient([_msg(calls=[("send_dtmf", {"digits": "2"})])])
    said = agent_turn(client, cfg, [{"role": "system", "content": "x"}], box)
    assert said == "" and not client.replies


def test_end_call_stops(cfg, box):
    client = FakeClient([_msg("Obrigado, bom dia.", calls=[("end_call", {"outcome": "no_slot", "summary": "s"})])])
    said = agent_turn(client, cfg, [{"role": "system", "content": "x"}], box)
    assert said.startswith("Obrigado") and box.ended and box.s.outcome == "no_slot"
