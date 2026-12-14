"""OpenAI-compatible Chat Completions transport. The caller owns the HTTP client."""

import asyncio
import json
from collections.abc import Callable, Sequence

import httpx

from forge.context.budget import ContextOverflow, ContextStats, build_request
from forge.models import FinishReason, Message, ModelResponse, TokenUsage, ToolCall
from forge.runtime.model_adapter import ModelAdapterError, ToolSchema


def _messages(messages):
    ids = {}
    result = []
    for msg in messages:
        item = {"role": msg.role.value, "content": msg.content}
        if msg.tool_calls:
            item["tool_calls"] = []
            for call in msg.tool_calls:
                ids[call.id] = call.source_id or str(call.id)
                item["tool_calls"].append(
                    {
                        "type": "function",
                        "id": ids[call.id],
                        "function": {
                            "name": call.name.replace(".", "__"),
                            "arguments": json.dumps(call.model_dump(mode="json")["arguments"]),
                        },
                    }
                )
        if msg.tool_call_id:
            item["tool_call_id"] = ids[msg.tool_call_id]
        result.append(item)
    return result


def _parse(data, names):
    choice = data["choices"][0]
    msg = choice["message"]
    if msg["role"] != "assistant":
        raise ValueError
    calls = []
    seen = set()
    for raw in msg.get("tool_calls") or []:
        if raw["type"] != "function" or not raw["id"] or raw["id"] in seen:
            raise ValueError
        seen.add(raw["id"])
        fn = raw["function"]
        calls.append(
            ToolCall(
                name=names[fn["name"]], arguments=json.loads(fn["arguments"]), source_id=raw["id"]
            )
        )
    usage = data.get("usage") or {}
    return ModelResponse(
        source_id=data.get("id"),
        message=Message(
            role="assistant",
            content=msg.get("content") or msg.get("refusal"),
            tool_calls=tuple(calls),
        ),
        finish_reason={
            "stop": FinishReason.END_TURN,
            "tool_calls": FinishReason.TOOL_CALLS,
            "length": FinishReason.MAX_TOKENS,
            "content_filter": FinishReason.CONTENT_FILTER,
        }.get(choice["finish_reason"], FinishReason.UNKNOWN),
        is_refusal=bool(msg.get("refusal")),
        usage=TokenUsage(
            input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens")
        )
        if usage
        else None,
    )


class OpenAIAdapter:
    def __init__(
        self,
        client: httpx.AsyncClient,
        model: str,
        *,
        system: str = "",
        retries: int = 2,
        context_tokens: int = 65536,
        retrieve: Callable[[str], str] | None = None,
        on_context: Callable[[ContextStats], None] | None = None,
        on_call: Callable[[ToolCall], None] | None = None,
    ):
        if not 0 <= retries <= 5 or not model.strip():
            raise ValueError("模型名称或重试次数无效")
        self.context_tokens = context_tokens
        self.retrieve = retrieve
        self.on_context = on_context
        self.client = client
        self.model = model
        self.system = system
        self.retries = retries
        self.on_call = on_call

    async def generate(
        self, *, messages: Sequence[Message], tools: Sequence[ToolSchema] = ()
    ) -> ModelResponse:
        try:
            names = {t["name"].replace(".", "__"): t["name"] for t in tools}
            if len(names) != len(tools):
                raise ValueError
            history = _messages(messages)
            if self.system:
                history.insert(0, {"role": "system", "content": self.system})
            body = {"model": self.model, "messages": history}
            if tools:
                body["tools"] = [
                    {"type": "function", "function": {**tool, "name": name}}
                    for name, tool in zip(names, tools, strict=True)
                ]
            project = ""
            if self.retrieve:
                query = next(m.content for m in reversed(messages) if m.role == "user")
                project = await asyncio.to_thread(self.retrieve, query)
            body, stats = build_request(body, self.context_tokens, project)
            if self.on_context:
                self.on_context(stats)
            for attempt in range(self.retries + 1):
                try:
                    response = await self.client.post("chat/completions", json=body)
                    if (
                        response.status_code not in (408, 429, 500, 502, 503, 504)
                        or attempt == self.retries
                    ):
                        response.raise_for_status()
                        break
                except (httpx.TimeoutException, httpx.NetworkError):
                    if attempt == self.retries:
                        raise
                await asyncio.sleep(0.5 * 2**attempt)
            parsed = _parse(response.json(), names)
        except ContextOverflow as exc:
            raise ModelAdapterError(str(exc)) from None
        except (OSError, RuntimeError, StopIteration):
            raise ModelAdapterError("项目上下文不可用") from None
        except httpx.HTTPStatusError as exc:
            raise ModelAdapterError(f"模型 HTTP {exc.response.status_code}") from None
        except httpx.HTTPError:
            raise ModelAdapterError("模型连接失败或超时") from None
        except (TypeError, ValueError, KeyError, IndexError, AttributeError, RecursionError):
            raise ModelAdapterError("模型响应或工具协议无效") from None
        if self.on_call:
            for call in parsed.message.tool_calls:
                self.on_call(call)
        return parsed
