"""Streaming OpenAI-compatible Chat Completions client for the configured local endpoint.

Only connection setup is retried, and only for transient transport failures. Every other
endpoint problem surfaces as :class:`InferenceError` so the caller can pause the run with
``INFRA_UNAVAILABLE`` instead of charging the candidate.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import openai
from openai import AsyncOpenAI
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from specrail.config import InferenceConfig

Message = dict[str, Any]


class InferenceError(Exception):
    """The endpoint was unreachable, timed out or rejected the request."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(slots=True)
class Completion:
    content: str
    tool_calls: list[ToolCall]
    finish_reason: str | None
    prompt_tokens: int
    completion_tokens: int
    duration_ms: int
    usage_reported: bool = False

    def assistant_message(self) -> Message:
        """The message to append to the conversation. Reasoning text is never carried."""
        content: str | None = self.content or (None if self.tool_calls else "")
        message: Message = {"role": "assistant", "content": content}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ]
        return message


@dataclass(slots=True)
class _PartialCall:
    id: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


def _is_transport_error(exc: BaseException) -> bool:
    # openai>=3 runs on httpx2; raw transport errors can escape while a stream is read.
    return type(exc).__module__.split(".")[0] in {"httpx", "httpx2", "httpcore"}


def _transient(exc: BaseException) -> bool:
    if isinstance(exc, openai.APITimeoutError):
        return False
    if isinstance(exc, openai.APIConnectionError):
        return True
    return _is_transport_error(exc) and "Timeout" not in type(exc).__name__


def _describe(exc: BaseException) -> InferenceError:
    if isinstance(exc, openai.APITimeoutError):
        return InferenceError("Inference request timed out")
    if isinstance(exc, openai.APIStatusError):
        body = str(exc.message)[:500]
        return InferenceError(
            f"Endpoint returned HTTP {exc.status_code}: {body}", status_code=exc.status_code
        )
    if isinstance(exc, openai.APIConnectionError):
        return InferenceError(f"Endpoint unreachable: {exc}")
    return InferenceError(f"{type(exc).__name__}: {exc}"[:500])


class InferenceClient:
    """One model, one endpoint, settings taken verbatim from trusted configuration."""

    def __init__(self, config: InferenceConfig, client: AsyncOpenAI | None = None) -> None:
        self.config = config
        self._client = client or AsyncOpenAI(
            base_url=config.base_url,
            api_key=config.api_key.get_secret_value() or "EMPTY",
            max_retries=0,
            timeout=openai.Timeout(
                connect=5.0, read=float(config.request_timeout_s), write=10.0, pool=5.0
            ),
        )

    @property
    def model_id(self) -> str:
        return self.config.model_id

    def request_options(self) -> dict[str, Any]:
        """Exact request settings, recorded by qualification for reproducibility."""
        options: dict[str, Any] = {
            "model": self.config.model_id,
            "max_tokens": self.config.max_output_tokens,
        }
        if self.config.temperature is not None:
            options["temperature"] = self.config.temperature
        if self.config.top_p is not None:
            options["top_p"] = self.config.top_p
        if self.config.extra_body:
            options["extra_body"] = dict(self.config.extra_body)
        return options

    async def complete(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> Completion:
        started = time.monotonic()
        kwargs: dict[str, Any] = {
            **self.request_options(),
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        stream: Any = None
        try:
            async for attempt in AsyncRetrying(
                retry=retry_if_exception(_transient),
                stop=stop_after_attempt(3),
                wait=wait_random_exponential(multiplier=0.5, max=2.0),
                reraise=True,
            ):
                with attempt:
                    stream = await self._client.chat.completions.create(**kwargs)
            return await self._consume(stream, started)
        except openai.OpenAIError as exc:
            raise _describe(exc) from exc
        except Exception as exc:
            if _is_transport_error(exc):
                raise _describe(exc) from exc
            raise
        finally:
            # Closing releases the socket at once, which is how cancellation stops generation.
            if stream is not None:
                await stream.close()

    async def _consume(self, stream: Any, started: float) -> Completion:
        content: list[str] = []
        partial: dict[int, _PartialCall] = {}
        finish_reason: str | None = None
        prompt_tokens = completion_tokens = 0
        usage_reported = False
        async for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is not None and (
                getattr(usage, "prompt_tokens", None) is not None
                or getattr(usage, "completion_tokens", None) is not None
            ):
                prompt_tokens = int(usage.prompt_tokens or 0)
                completion_tokens = int(usage.completion_tokens or 0)
                usage_reported = True
            for choice in chunk.choices or ():
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
                delta = choice.delta
                if delta is None:
                    continue
                if delta.content:
                    content.append(delta.content)
                for call in delta.tool_calls or ():
                    call_index = call.index
                    if call_index is None:
                        has_header = bool(call.id or (call.function and call.function.name))
                        call_index = (
                            (max(partial) + 1 if partial else 0)
                            if has_header
                            else (max(partial) if partial else 0)
                        )
                    slot = partial.setdefault(call_index, _PartialCall())
                    if call.id:
                        slot.id = call.id
                    if call.function is not None:
                        if call.function.name:
                            slot.name += call.function.name
                        if call.function.arguments:
                            slot.arguments.append(call.function.arguments)
        text = "".join(content)
        calls = [
            ToolCall(
                id=slot.id or f"call_{index}",
                name=slot.name,
                arguments="".join(slot.arguments) or "{}",
            )
            for index, slot in sorted(partial.items())
        ]
        if not usage_reported:
            # Conservative fallback when the endpoint omits usage.
            completion_tokens = (len(text) + sum(len(c.arguments) for c in calls)) // 3
        return Completion(
            content=text,
            tool_calls=calls,
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            duration_ms=int((time.monotonic() - started) * 1000),
            usage_reported=usage_reported,
        )

    async def list_models(self) -> list[str]:
        try:
            page = await self._client.models.list()
        except openai.OpenAIError as exc:
            raise _describe(exc) from exc
        return [model.id for model in page.data]

    async def close(self) -> None:
        await self._client.close()
