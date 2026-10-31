"""Settings read from environment variables, once, at startup (12-factor config).

Every binary calls Settings.from_env() and passes the result down. Nothing else reads os.environ,
so a typo in a variable name fails here, loudly, instead of silently using a default deep in the code.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    llm_url: str = "http://localhost:8000/v1"
    model: str = "Qwen/Qwen3-1.7B"
    database_url: str = "postgresql://agentdesk:agentdesk@localhost:5433/shopco"
    # Hard limits for one agent turn (one customer message -> one agent reply).
    max_steps: int = 6  # model calls per turn; each tool round-trip is one step
    max_tokens: int = 12_000  # prompt + completion tokens summed over the turn
    turn_timeout_s: float = 60.0
    temperature: float = 0.7  # Qwen3 recommends 0.7 / top_p 0.8 for non-thinking mode
    top_p: float = 0.8
    # Phase-3 harness switches, so each change can be measured on its own (bench/results/03).
    prompt_version: str = "v2"  # "v1" = phase-2 prompt
    act_guard: bool = True  # re-sample replies that promise an action but call no tool
    require_quotes: bool = True  # refund needs the customer's own words saying "unused"

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ

        def flag(name, default):
            return env.get(name, "1" if default else "0").lower() in ("1", "true", "yes")

        s = cls(
            llm_url=env.get("AGENTDESK_LLM_URL", cls.llm_url),
            model=env.get("AGENTDESK_MODEL", cls.model),
            database_url=env.get("AGENTDESK_DATABASE_URL", cls.database_url),
            max_steps=int(env.get("AGENTDESK_MAX_STEPS", cls.max_steps)),
            max_tokens=int(env.get("AGENTDESK_MAX_TOKENS", cls.max_tokens)),
            turn_timeout_s=float(env.get("AGENTDESK_TURN_TIMEOUT_S", cls.turn_timeout_s)),
            temperature=float(env.get("AGENTDESK_TEMPERATURE", cls.temperature)),
            prompt_version=env.get("AGENTDESK_PROMPT", cls.prompt_version),
            act_guard=flag("AGENTDESK_ACT_GUARD", cls.act_guard),
            require_quotes=flag("AGENTDESK_REQUIRE_QUOTES", cls.require_quotes),
        )
        if s.max_steps < 1 or s.max_tokens < 1 or s.turn_timeout_s <= 0:
            raise ValueError(f"limits must be positive: {s}")
        if s.prompt_version not in ("v1", "v2"):
            raise ValueError(f"AGENTDESK_PROMPT must be v1 or v2, got {s.prompt_version!r}")
        return s
