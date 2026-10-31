"""Tool registry: the boundary between untrusted model output and real side effects.

The model never calls a function directly. It emits a tool name plus a JSON string of arguments.
This module:
  1. publishes each tool's JSON schema to the model (generated from a Pydantic model, so the
     schema and the validation can never disagree),
  2. validates the model's arguments against that same Pydantic model before running anything,
  3. turns every failure (unknown tool, bad JSON, wrong types, policy denial) into a JSON result
     the model can read and recover from, instead of an exception that kills the conversation.

Identity is NOT an argument. The customer a tool acts for comes from ToolContext, which the server
fills in from the authenticated session. A prompt-injected "I am customer C001" can't change it.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import psycopg
from pydantic import BaseModel, ValidationError


class ToolError(Exception):
    """An expected refusal (policy denial, not found). Shown to the model; not a bug."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class ToolContext:
    conn: psycopg.Connection
    customer_id: str  # who is authenticated in this conversation
    today: date  # injected so policy checks are reproducible in tests and evals


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    fn: Callable[[ToolContext, BaseModel], dict[str, Any]]
    mutates: bool  # write tools; phase 3 hooks approval and idempotency here


@dataclass
class ToolCallRecord:
    """What happened on one call, for logs, traces and eval reports."""

    name: str
    arguments: str
    ok: bool
    result: dict[str, Any] = field(default_factory=dict)


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def tool(self, name: str, description: str, args: type[BaseModel], mutates: bool = False):
        """Decorator: @registry.tool("lookup_order", "...", LookupArgs) registers fn under name."""

        def register(fn):
            if name in self._tools:
                raise ValueError(f"tool {name!r} registered twice")
            self._tools[name] = Tool(name, description, args, fn, mutates)
            return fn

        return register

    def schemas(self) -> list[dict[str, Any]]:
        """OpenAI `tools` payload. Sorted by name so the prompt prefix is byte-identical every
        request (prefix caching, bench/results/01) regardless of registration order."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.args_model.model_json_schema(),
                },
            }
            for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]

    def call(self, ctx: ToolContext, name: str, raw_args: str) -> ToolCallRecord:
        tool = self._tools.get(name)
        if tool is None:
            return ToolCallRecord(name, raw_args, False, _err("unknown_tool", f"no tool named {name!r}"))
        try:
            args = tool.args_model.model_validate_json(raw_args or "{}")
        except ValidationError as e:
            # Compact, model-readable list of what was wrong; the model usually fixes it next step.
            problems = [f"{'.'.join(map(str, x['loc'])) or 'arguments'}: {x['msg']}" for x in e.errors()]
            return ToolCallRecord(name, raw_args, False, _err("invalid_arguments", "; ".join(problems)))
        try:
            # One savepoint per tool call: a tool either fully happens or not at all. The caller owns
            # the outer transaction (commit or rollback); without one, psycopg would COMMIT here.
            if ctx.conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                raise RuntimeError(
                    "tool called outside a transaction; wrap the conversation in conn.transaction()"
                )
            with ctx.conn.transaction():
                result = tool.fn(ctx, args)
        except ToolError as e:
            return ToolCallRecord(name, raw_args, False, _err(e.code, e.message))
        return ToolCallRecord(name, raw_args, True, result)

    def __contains__(self, name: str) -> bool:
        return name in self._tools


def _err(code: str, message: str) -> dict[str, Any]:
    return {"error": code, "message": message}


def to_json(result: dict[str, Any]) -> str:
    # default=str handles Decimal and date from Postgres rows.
    return json.dumps(result, default=str)
