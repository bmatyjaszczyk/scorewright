"""LLM clients behind one small interface.

`ClaudeCLIClient` runs the Claude Code CLI in print mode: no tools, no session, no project
settings, structured output against a JSON schema.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from scorewright.llm.errors import (
    BadOutputError,
    BudgetExceededError,
    LLMError,
    LLMTimeoutError,
    ModelUnavailableError,
    NotInstalledError,
    classify_failure,
)

JSON = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Completion:
    data: JSON
    model: str
    cost_usd: float | None = None


class LLMClient(Protocol):
    @property
    def model(self) -> str: ...

    def complete(self, prompt: str, *, system: str, schema: JSON) -> Completion: ...


@dataclass
class Budget:
    """Calls and spend allowed in one run."""

    max_calls: int
    max_cost_usd: float | None = None
    calls: int = 0
    cost_usd: float = 0.0

    def check(self) -> None:
        if self.calls >= self.max_calls:
            raise BudgetExceededError(f"call budget of {self.max_calls} used")
        if self.max_cost_usd is not None and self.cost_usd >= self.max_cost_usd:
            raise BudgetExceededError(f"cost budget of ${self.max_cost_usd:.2f} used")

    def charge(self, completion: Completion) -> None:
        self.calls += 1
        self.cost_usd += completion.cost_usd or 0.0


# would make the CLI bill something other than its own login
_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK")


@dataclass
class ClaudeCLIClient:
    model: str
    binary: str = "claude"
    timeout_s: float = 300.0
    retries: int = 3
    backoff_s: float = 10.0
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    run: Callable[..., subprocess.CompletedProcess[bytes]] = field(
        default=subprocess.run, repr=False
    )

    def complete(self, prompt: str, *, system: str, schema: JSON) -> Completion:
        binary = shutil.which(self.binary)
        if binary is None:
            raise NotInstalledError(f"{self.binary!r} not found on PATH")
        cmd = [
            binary,
            "-p",
            "--output-format", "json",
            "--no-session-persistence",
            "--model", self.model,
            "--tools", "",
            "--setting-sources", "",
            "--system-prompt", system,
            "--json-schema", json.dumps(schema),
        ]  # fmt: skip
        env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
        for attempt in range(1, self.retries):
            try:
                return self._once(cmd, prompt, env)
            except LLMError as exc:
                if not exc.retryable:
                    raise
            self.sleep(self.backoff_s * attempt)
        return self._once(cmd, prompt, env)

    def _once(self, cmd: list[str], prompt: str, env: Mapping[str, str]) -> Completion:
        with tempfile.TemporaryDirectory(prefix="scorewright-llm-") as cwd:
            try:
                proc = self.run(
                    cmd,
                    input=prompt.encode("utf-8"),
                    capture_output=True,
                    timeout=self.timeout_s,
                    env=dict(env),
                    cwd=cwd,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise LLMTimeoutError(f"no answer within {self.timeout_s:g}s") from exc
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            raise classify_failure(stderr or stdout, None) from None
        if not isinstance(payload, dict):
            raise BadOutputError(f"unexpected output: {stdout[:200]}")
        if payload.get("is_error") or proc.returncode != 0:
            raise classify_failure(
                str(payload.get("result") or stderr), payload.get("api_error_status")
            )
        used = list((payload.get("modelUsage") or {}).keys())
        if used and not any(self.model in name or name in self.model for name in used):
            raise ModelUnavailableError(f"asked for {self.model}, answered by {used}")
        data = payload.get("structured_output")
        if not isinstance(data, dict):
            raise BadOutputError("no structured output in the answer")
        cost = payload.get("total_cost_usd")
        return Completion(data, self.model, float(cost) if cost is not None else None)
