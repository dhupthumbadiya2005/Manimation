"""Azure AI Foundry adapter: Anthropic-style agent calls <-> OpenAI Chat Completions. No network."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.llm import models  # noqa: E402
from app.llm.budget import Budget, cost_of  # noqa: E402
from app.llm.errors import LLMConfigError  # noqa: E402
from app.llm import azure  # noqa: E402
from app.llm.azure import AzureLLM, parse_json, to_openai_messages, to_openai_tools  # noqa: E402
from app.pipeline import fixer  # noqa: E402
from app.schemas.storyboard import Storyboard  # noqa: E402

MODEL = "gpt-5.4"


def completion(content=None, tool_calls=None, finish="stop", prompt=1000, cached=0, out=200):
    calls = [SimpleNamespace(id=f"call_{i}", function=SimpleNamespace(name=n, arguments=json.dumps(a)))
             for i, (n, a) in enumerate(tool_calls or [])]
    msg = SimpleNamespace(content=content, tool_calls=calls or None)
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=out,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=cached))
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)], usage=usage)


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        return self.replies.pop(0)


def llm(replies, budget=1.0):
    client = FakeClient(replies)
    return AzureLLM(Budget(budget), log=lambda _: None, client=client), client


STORYBOARD = {"title": "T", "summary": "S", "scene_rationale": "one idea",
              "symbol_colors": [{"symbol": "x", "role": "primary"}],
              "scenes": [{"id": "", "title": "A", "goal": "G", "techniques": [],
                          "beats": [{"narration": "Hello there.", "visual": "a dot", "objects": []}]}]}


def test_structured_parses_fenced_json_and_records_cost():
    m, client = llm([completion("Sure:\n```json\n" + json.dumps(STORYBOARD) + "\n```", cached=400)])
    board = m.structured("director", "SYSTEM", "Request: x", Storyboard)
    assert board.title == "T"
    req = client.requests[0]
    assert req["model"] == "gpt-5.4" and req["max_completion_tokens"] > 0 and req["response_format"] == {"type": "json_object"}
    assert req["reasoning_effort"] == azure.REASONING_EFFORT
    assert req["messages"][0]["role"] == "system" and '"scenes"' in req["messages"][0]["content"]
    rec = m.budget.records[0]
    assert (rec.input_tokens, rec.cache_read_tokens, rec.output_tokens) == (600, 400, 200)
    assert rec.cost_usd == pytest.approx(cost_of(MODEL, 600, 200, 400)) and rec.cost_usd > 0


def test_structured_retries_once_on_invalid_json():
    m, client = llm([completion('{"title": "only"}'), completion(json.dumps(STORYBOARD))])
    assert m.structured("director", "S", "U", Storyboard).summary == "S"
    assert "invalid" in client.requests[1]["messages"][-1]["content"]


def test_tool_round_trip_through_the_fixer(tmp_path):
    scene = tmp_path / "scene_01.py"
    scene.write_text("x = 1\ny = 2\n")
    m, client = llm([
        completion(tool_calls=[("str_replace_based_edit_tool",
                                {"command": "str_replace", "path": "scene_01.py", "old_str": "y = 2", "new_str": "y = 3"}),
                               ("render_scene", {})], finish="tool_calls"),
    ])
    checks = iter([fixer.Check(True, True, "OK")])
    outcome = fixer.fix_scene(m, scene, "Scene01", lambda: next(checks),
                              fixer.Check(False, False, "NameError"), max_turns=3, log=lambda _: None)
    assert outcome.clean and outcome.edits == 1 and "y = 3" in scene.read_text()
    tools = client.requests[0]["tools"]
    assert {t["function"]["name"] for t in tools} == {"str_replace_based_edit_tool", "render_scene"}


def test_message_translation():
    assistant = [SimpleNamespace(type="text", text="editing"),
                 SimpleNamespace(type="tool_use", id="c1", name="render_scene", input={})]
    msgs = to_openai_messages("SYS", [
        {"role": "user", "content": "fix it"},
        {"role": "assistant", "content": assistant},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "bad", "is_error": True}]},
    ])
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool"]
    assert msgs[2]["tool_calls"][0]["function"]["name"] == "render_scene"
    assert msgs[3] == {"role": "tool", "tool_call_id": "c1", "content": "ERROR: bad"}
    editor = to_openai_tools([fixer.EDITOR_TOOL])[0]["function"]
    assert editor["name"] == fixer.EDITOR_TOOL_NAME and "old_str" in editor["parameters"]["properties"]


def test_parse_json_tolerates_surrounding_text():
    assert parse_json('thinking... {"a": {"b": 1}} done') == {"a": {"b": 1}}


def test_unconfigured_azure_model_is_reported(monkeypatch):
    for var in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(LLMConfigError, match="AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_API_KEY"):
        AzureLLM(Budget(1.0))


def test_catalog_endpoint_and_deployment(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "my-gpt54")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("MANIMATION_MODEL", raising=False)
    assert models.azure_endpoint() == "https://res.openai.azure.com/openai/v1"
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.services.ai.azure.com/openai/v1")
    assert models.azure_endpoint() == "https://res.services.ai.azure.com/openai/v1"
    by_id = {m["id"]: m for m in models.catalog()}
    assert set(by_id) == {"claude", "gpt-5.4"}
    assert by_id[MODEL]["available"] and by_id[MODEL]["default"]
    assert not by_id["claude"]["available"]
    m, client = llm([completion(json.dumps(STORYBOARD))])
    m.deployment = models.azure_deployment()
    m.structured("director", "S", "U", Storyboard)
    assert client.requests[0]["model"] == "my-gpt54"


def test_legacy_claude_ids_resolve():
    assert models.resolve("claude-quality") == "claude" and models.resolve("claude") == "claude"
