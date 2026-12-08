"""Agent Registry — maps agent names to adapters behind one call interface."""

from __future__ import annotations

import time
from typing import Callable, Optional, Protocol

from pydantic import BaseModel

from .models import Role
from .usage import Usage


class AgentError(Exception):
    """An agent backend failed, timed out, or returned unusable output.
    The loop degrades to a partial answer instead of crashing the session."""

    usage: Optional[Usage] = None  # a failed call can still have been paid for


class AgentCallStopped(AgentError):
    """The operator stopped one call; the seat itself is still healthy."""


class AgentInputRequired(Exception):
    """An agent paused mid-call to ask the human a question. The loop turns
    this into an InputRequest and pauses the session; answering resumes the
    same underlying call via resume_token."""

    def __init__(self, question: str, resume_token: str):
        super().__init__(question)
        self.question = question
        self.resume_token = resume_token
        self.role = None        # enriched by the loop at the call site
        self.agent_name = None


class AdapterResult(BaseModel):
    content: str
    tokens: int = 0
    duration_ms: int = 0
    usage: Optional[Usage] = None  # None: the provider reported nothing
    # The exact model that produced this reply (slug/id), when the adapter
    # knows it — every take should be attributable to a model, not just a
    # vendor seat. None ⇒ the backend's own default, unknown to us.
    model: Optional[str] = None
    # Files a local CLI seat wrote straight into its own working directory,
    # i.e. side effects that never passed the executor or the approval kernel.
    # Every CLI seat is a subprocess running with the user's own privileges, so
    # this is a property of the seat CLASS, not of any one vendor: each CLI is
    # asked to stay read-only, but that is the tool's own promise and not all
    # of them can enforce it on every platform. This reports what actually
    # happened instead of trusting the flag. API-backed seats never set it.
    ungoverned_writes: list[str] = []


class Adapter(Protocol):
    name: str

    def call(self, role: Role, prompt: str, timeout_s: int,
             images: list[dict] | None = None) -> AdapterResult: ...


class AgentRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, Adapter] = {}
        # Optional SeatHealth sink (injected by the service): every call's
        # outcome updates per-seat health so scheduling can route around
        # seats that cannot answer instead of burning attempts against them.
        self.health = None
        # Optional durable profile store (injected by the service). Keeping the
        # hook here guarantees every call path receives AGENT.md + MEMORY.md,
        # including goal planning and prompt enhancement outside loop.py.
        self.seat_profiles = None
        # Optional spending record (injected by the service), here for the same
        # reason: on_usage(seat, purpose, model, usage, ok) sees every call.
        self.on_usage: Optional[Callable] = None

    def register(self, adapter: Adapter) -> None:
        self._adapters[adapter.name] = adapter
        if self.seat_profiles is not None:
            self.seat_profiles.ensure(adapter.name)

    def names(self) -> list[str]:
        return sorted(self._adapters)

    def get(self, agent: str) -> Optional[Adapter]:
        """Return a registered adapter for optional capability checks."""
        return self._adapters.get(agent)

    def call(self, agent: str, role: Role, prompt: str, timeout_s: int = 0,
             images: list[dict] | None = None,
             cwd: str | None = None, purpose: str = "") -> AdapterResult:
        if agent not in self._adapters:
            raise KeyError(f"no adapter registered for agent '{agent}'")
        t0 = time.perf_counter()
        adapter = self._adapters[agent]
        if self.seat_profiles is not None:
            seat_context = self.seat_profiles.prompt_context(agent)
            prompt = f"{seat_context}\n\nCURRENT ASSIGNMENT\n{prompt}"
        # Only pass optional kwargs when present/supported, so adapters that
        # don't take them (simple/text-only doubles) keep working unchanged.
        kwargs: dict = {}
        if images:
            kwargs["images"] = images
        if cwd and getattr(adapter, "supports_cwd", False):
            kwargs["cwd"] = cwd
        try:
            result = adapter.call(role, prompt, timeout_s, **kwargs)
        except Exception as e:
            self._report(agent, role, purpose, None, getattr(e, "usage", None), ok=False)
            if self.health is not None and not isinstance(e, AgentCallStopped):
                self.health.record_failure(agent, str(e))
            raise
        if self.health is not None:
            self.health.record_success(agent)
        result = self._normalize(result, t0, prompt)
        self._report(agent, role, purpose, result.model, result.usage, ok=True)
        return result

    def _report(self, agent: str, role: Role, purpose: str, model: Optional[str],
                used: Optional[Usage], ok: bool) -> None:
        if self.on_usage is not None and agent != "mock":
            self.on_usage(agent, purpose or getattr(role, "value", str(role)), model, used, ok)

    def resume(self, agent: str, resume_token: str, answer: str, timeout_s: int = 0) -> AdapterResult:
        """Continue a paused call with the human's answer."""
        if agent not in self._adapters:
            raise KeyError(f"no adapter registered for agent '{agent}'")
        fn = getattr(self._adapters[agent], "resume", None)
        if fn is None:
            raise AgentError(f"agent '{agent}' cannot resume paused calls")
        t0 = time.perf_counter()
        result = self._normalize(fn(resume_token, answer, timeout_s), t0, answer)
        self._report(agent, Role.lead, "resumed call", result.model, result.usage, ok=True)
        return result

    def cancel(self, agent: str, resume_token: str) -> None:
        """Best-effort cancellation of a paused call (input declined)."""
        fn = getattr(self._adapters.get(agent), "cancel_resume", None)
        if fn is not None:
            try:
                fn(resume_token)
            except AgentError:
                pass

    @staticmethod
    def _normalize(result: AdapterResult, t0: float, prompt: str) -> AdapterResult:
        if not result.duration_ms:
            result.duration_ms = int((time.perf_counter() - t0) * 1000)
        if result.usage is None:
            result.usage = Usage(input_tokens=len(prompt) // 4,
                                 output_tokens=max(1, len(result.content) // 4), estimated=True)
        if not result.tokens:
            result.tokens = result.usage.input_tokens + result.usage.output_tokens
        return result
