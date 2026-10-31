"""LLM client. The agent depends on the small `LLM` protocol, not on the OpenAI SDK, so tests can
use a scripted fake and phase 5 can point the same code at the gateway instead of vLLM directly."""

from dataclasses import dataclass
from typing import Any, Protocol

import openai

from agentdesk.config import Settings


@dataclass
class Reply:
    message: dict[str, Any]  # assistant message in OpenAI wire format, appended to history as-is
    prompt_tokens: int
    completion_tokens: int


class LLM(Protocol):
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        timeout: float,
        tool_choice: str = "auto",
    ) -> Reply: ...


class OpenAICompatLLM:
    """Any OpenAI-compatible server: vLLM now, the Go gateway or vllm-sr later."""

    def __init__(self, s: Settings):
        # max_retries=0: retries belong to the agent loop, which knows the remaining time budget.
        self._client = openai.OpenAI(base_url=s.llm_url, api_key="unused", max_retries=0)
        self._s = s

    def chat(self, messages, tools, timeout, tool_choice="auto") -> Reply:
        r = self._client.chat.completions.create(
            model=self._s.model,
            messages=messages,
            tools=tools or openai.omit,
            # "required": vLLM constrains decoding so the output MUST be a valid tool call.
            tool_choice=tool_choice if tools else openai.omit,
            temperature=self._s.temperature,
            top_p=self._s.top_p,
            max_tokens=512,
            timeout=timeout,
            # Thinking mode off: it can emit hundreds of hidden tokens per step on a 30 tok/s GPU.
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        msg = r.choices[0].message.model_dump(exclude_none=True, include={"role", "content", "tool_calls"})
        return Reply(msg, r.usage.prompt_tokens, r.usage.completion_tokens)
