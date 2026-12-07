"""GPT-5.4 on Azure AI Foundry, behind the same interface as ``LLM``.

Foundry serves the OpenAI v1 Chat Completions API. The pipeline agents speak
Anthropic Messages (content blocks, ``tool_use`` / ``tool_result``), so this
adapter translates both ways and the agents need no changes:

- requests: Anthropic-style messages and tools -> OpenAI messages and functions
  (the text-editor tool, built into Claude, becomes an explicit function schema)
- responses: OpenAI choices -> ``content`` blocks, ``stop_reason`` and ``usage``
  shaped like the Anthropic SDK's, so ``Budget`` and the agents read them as-is
- structured output: the JSON schema goes in the prompt, JSON mode is requested,
  and the reply is validated with pydantic (one retry with the validation error)

Azure caches prompt prefixes automatically (1024+ tokens), so the shared system
prompts are billed at the cached rate after the first call.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, TypeVar

import openai
from pydantic import BaseModel, ValidationError

from . import models
from .budget import Budget
from .errors import CreditsExhaustedError, LLMConfigError, LLMRefusalError, PipelineStop

T = TypeVar("T", bound=BaseModel)

# GPT-5.4 reasons before it answers, and reasoning tokens count against this cap.
MAX_TOKENS = {"director": 24000, "coder": 32000, "fixer": 16000}
# none | low | medium | high | xhigh. Reasoning tokens are billed as output.
REASONING_EFFORT = os.environ.get("AZURE_OPENAI_REASONING_EFFORT", "low")

EDITOR_FUNCTION = {
    "name": "str_replace_based_edit_tool",
    "description": ("Edit the scene file. Commands: 'view' (optionally with view_range [start, end], "
                    "end -1 = last line), 'str_replace' (old_str must match exactly once, including "
                    "indentation; new_str replaces it), 'insert' (insert_text goes after line "
                    "insert_line; 0 = top of file)."),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "enum": ["view", "str_replace", "insert"]},
            "path": {"type": "string", "description": "The scene file name."},
            "view_range": {"type": "array", "items": {"type": "integer"}},
            "old_str": {"type": "string"},
            "new_str": {"type": "string"},
            "insert_line": {"type": "integer"},
            "insert_text": {"type": "string"},
        },
        "required": ["command", "path"],
    },
}

CREDITS_MESSAGE = (
    "Azure declined the request for billing or quota reasons, so generation was paused.\n"
    "Check the subscription's billing and the deployment's quota in Azure AI Foundry, "
    "or pick Claude, then resume (completed steps are not paid for again)."
)

JSON_BLOCK = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


def _attr(block: Any, name: str, default: Any = None) -> Any:
    return block.get(name, default) if isinstance(block, dict) else getattr(block, name, default)


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(_attr(b, "text", "") for b in content if _attr(b, "type") == "text")


def to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for msg in messages:
        content = msg["content"]
        if msg["role"] == "assistant":
            calls = [{"id": _attr(b, "id"), "type": "function",
                      "function": {"name": _attr(b, "name"), "arguments": json.dumps(dict(_attr(b, "input") or {}))}}
                     for b in (content if isinstance(content, list) else []) if _attr(b, "type") == "tool_use"]
            entry: dict[str, Any] = {"role": "assistant", "content": _text_of(content) or None}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
            continue
        if isinstance(content, str):
            out.append({"role": "user", "content": content})
            continue
        text = []
        for block in content:
            if _attr(block, "type") == "tool_result":
                result = _attr(block, "content", "")
                result = result if isinstance(result, str) else _text_of(result)
                if _attr(block, "is_error"):
                    result = "ERROR: " + result
                out.append({"role": "tool", "tool_call_id": _attr(block, "tool_use_id"), "content": result})
            elif _attr(block, "type") == "text":
                text.append(_attr(block, "text", ""))
        if text:
            out.append({"role": "user", "content": "\n".join(text)})
    return out


def to_openai_tools(tools: list[dict]) -> list[dict]:
    out = []
    for tool in tools:
        if tool.get("type", "").startswith("text_editor"):
            fn = EDITOR_FUNCTION
        else:
            fn = {"name": tool["name"], "description": tool.get("description", ""),
                  "parameters": tool.get("input_schema", {"type": "object", "properties": {}})}
        out.append({"type": "function", "function": fn})
    return out


STOP_REASONS = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use",
                "content_filter": "refusal"}


def from_openai(completion: Any, model_id: str) -> SimpleNamespace:
    choice = completion.choices[0]
    msg = choice.message
    blocks: list[SimpleNamespace] = []
    if msg.content:
        blocks.append(SimpleNamespace(type="text", text=msg.content))
    for call in msg.tool_calls or []:
        try:
            args = json.loads(call.function.arguments or "{}")
        except json.JSONDecodeError:
            args = {"_unparseable_arguments": call.function.arguments}
        blocks.append(SimpleNamespace(type="tool_use", id=call.id, name=call.function.name, input=args))
    stop = STOP_REASONS.get(choice.finish_reason or "stop", "end_turn")
    if stop == "end_turn" and msg.tool_calls:
        stop = "tool_use"
    usage = completion.usage
    details = getattr(usage, "prompt_tokens_details", None) if usage else None
    cached = (getattr(details, "cached_tokens", 0) or 0) if details else 0
    prompt = (usage.prompt_tokens or 0) if usage else 0
    return SimpleNamespace(
        content=blocks, stop_reason=stop, model=model_id,
        usage=SimpleNamespace(input_tokens=max(prompt - cached, 0),
                              output_tokens=(usage.completion_tokens or 0) if usage else 0,
                              cache_read_input_tokens=cached, cache_creation_input_tokens=0),
    )


def parse_json(text: str) -> Any:
    """The reply's JSON object, tolerating code fences and text around it."""
    fenced = JSON_BLOCK.findall(text)
    candidate = max(fenced, key=len) if fenced else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in the reply")
    return json.loads(candidate[start:end + 1])


class AzureLLM:
    def __init__(self, budget: Budget, log: Callable[[str], None] = print,
                 client: openai.OpenAI | None = None):
        option = models.BY_ID[models.GPT]
        reason = models.unavailable_reason(option)
        if client is None and reason:
            raise LLMConfigError(f"{option.label} on Azure AI Foundry is not configured: {reason}.")
        self.model_id = option.id                    # the price list entry
        self.deployment = models.azure_deployment()  # what Azure is asked for
        self.budget = budget
        self.log = log
        if client is None:
            client = openai.OpenAI(base_url=models.azure_endpoint(), api_key=models.azure_key(),
                                   max_retries=4, timeout=600)
        self.client = client

    def _call(self, agent: str, **params: Any) -> SimpleNamespace:
        self.budget.check(agent)
        try:
            completion = self.client.chat.completions.create(
                model=self.deployment, max_completion_tokens=MAX_TOKENS.get(agent, 16000),
                reasoning_effort=REASONING_EFFORT, **params)
        except openai.AuthenticationError as err:
            raise LLMConfigError("Azure rejected the API key. Check AZURE_OPENAI_API_KEY in .env.") from err
        except openai.NotFoundError as err:
            raise LLMConfigError(f"Azure has no deployment named {self.deployment!r} at this endpoint. "
                                 "Check AZURE_OPENAI_ENDPOINT and AZURE_OPENAI_DEPLOYMENT in .env.") from err
        except openai.APIStatusError as err:
            text = str(err).lower()
            if "content_filter" in text or "content management policy" in text:
                raise LLMRefusalError(f"{agent} request was blocked by the Azure content filter") from err
            if err.status_code == 402 or "billing" in text or "insufficient_quota" in text:
                raise CreditsExhaustedError(CREDITS_MESSAGE) from err
            raise PipelineStop(f"Azure returned an error ({err.status_code}): {err.message}") from err
        except openai.APIConnectionError as err:
            raise PipelineStop("Could not reach Azure AI Foundry (network error). "
                               "Check your connection and resume.") from err
        response = from_openai(completion, self.model_id)
        rec = self.budget.record(agent, self.model_id, response.usage)
        self.log(f"  [{agent}] {self.model_id}: {rec.input_tokens + rec.cache_read_tokens} in "
                 f"({rec.cache_read_tokens} cached) / {rec.output_tokens} out = ${rec.cost_usd:.4f} "
                 f"(total ${self.budget.spent_usd:.3f} of ${self.budget.limit_usd:.2f})")
        if response.stop_reason == "refusal":
            raise LLMRefusalError(f"{agent} request was declined by the model")
        return response

    def structured(self, agent: str, system: str, user: str, output_format: type[T]) -> T:
        schema = json.dumps(output_format.model_json_schema())
        system = (f"{system}\n\nReply with a single JSON object that matches this JSON schema, "
                  f"and nothing else:\n{schema}")
        messages = [{"role": "user", "content": user}]
        for attempt in (1, 2):
            response = self._call(agent, messages=to_openai_messages(system, messages),
                                  response_format={"type": "json_object"})
            text = _text_of(response.content)
            if response.stop_reason == "max_tokens":
                raise PipelineStop(f"The {agent} reply was cut off before the answer was complete "
                                   f"(reasoning effort {REASONING_EFFORT!r}); try fewer scenes or "
                                   "a lower AZURE_OPENAI_REASONING_EFFORT.")
            try:
                return output_format.model_validate(parse_json(text))
            except (ValueError, ValidationError) as err:
                if attempt == 2:
                    raise PipelineStop(f"The {agent} reply did not match the expected format: {err}") from err
                self.log(f"  [{agent}] reply did not match the schema, asking once more")
                messages += [{"role": "assistant", "content": text},
                             {"role": "user", "content": f"That JSON is invalid: {err}\nReply with the corrected JSON object only."}]
        raise AssertionError("unreachable")

    def message(self, agent: str, system: str, messages: list[dict[str, Any]],
                tools: list[dict[str, Any]] | None = None):
        extra = {"tools": to_openai_tools(tools)} if tools else {}
        return self._call(agent, messages=to_openai_messages(system, messages), **extra)
