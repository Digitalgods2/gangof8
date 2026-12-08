"""JEV decision client used by intake routing.

JEV is deliberately not an AgentRegistry adapter.  It cannot author prose or
artifacts and must never appear as a council seat.  The coordinator gives it a
bounded state plus typed questions, then ordinary Python decides how (or
whether) to use the returned probabilities.
"""

from __future__ import annotations

import time
from typing import Callable, Optional

import httpx
from pydantic import BaseModel


class JevError(Exception):
    """The decision service was unavailable or returned an invalid contract."""


class JevResult(BaseModel):
    model: str
    answers: dict[str, dict]
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Optional[float] = None
    duration_ms: int = 0


class JevDecisionClient:
    """Small OpenRouter Decisions API client with fail-closed parsing."""

    def __init__(
        self,
        *,
        model: str,
        api_key_getter: Callable[[], Optional[str]],
        endpoint: str,
        timeout_s: float = 10.0,
        data_collection: str = "deny",
        require_zdr: bool = True,
    ) -> None:
        if not model or not endpoint:
            raise ValueError("JevDecisionClient requires a model and endpoint")
        self.model = model
        self._key_getter = api_key_getter
        self.endpoint = endpoint.rstrip("/")
        self.timeout_s = max(1.0, float(timeout_s))
        self.data_collection = (
            data_collection if data_collection in {"allow", "deny"} else "deny"
        )
        self.require_zdr = bool(require_zdr)

    def evaluate(self, *, state: object, questions: dict[str, dict]) -> JevResult:
        key = self._key_getter()
        if not key:
            raise JevError("no OpenRouter API key")
        if not questions:
            raise JevError("no decision questions supplied")

        payload = {
            "model": self.model,
            "state": state,
            "questions": questions,
            "provider": {
                "data_collection": self.data_collection,
                "zdr": self.require_zdr,
            },
        }
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "X-OpenRouter-Title": "Gang of 8",
            "HTTP-Referer": "https://github.com/Digitalgods2/gangof8",
        }
        started = time.monotonic()
        try:
            response = httpx.post(
                self.endpoint,
                headers=headers,
                json=payload,
                timeout=httpx.Timeout(self.timeout_s, connect=min(5.0, self.timeout_s)),
            )
        except httpx.HTTPError as exc:
            raise JevError(f"request failed: {exc}") from exc
        if response.status_code != 200:
            detail = (response.text or "").strip()[:300]
            raise JevError(f"HTTP {response.status_code}: {detail}")
        try:
            body = response.json()
        except ValueError as exc:
            raise JevError("response was not JSON") from exc
        if not isinstance(body, dict):
            raise JevError("response was not an object")
        answers = body.get("answers")
        if not isinstance(answers, dict):
            raise JevError("response did not contain typed answers")
        missing = sorted(set(questions) - set(answers))
        if missing:
            raise JevError("response omitted answers: " + ", ".join(missing))
        for question_id, answer in answers.items():
            if question_id not in questions or not isinstance(answer, dict):
                raise JevError(f"invalid answer for {question_id!r}")
            if answer.get("type") != questions[question_id].get("type"):
                raise JevError(f"answer type mismatch for {question_id!r}")

        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        return JevResult(
            model=str(body.get("model") or self.model),
            answers=answers,
            input_tokens=int(
                usage.get("input_tokens")
                or usage.get("inputTokens")
                or usage.get("prompt_tokens")
                or 0
            ),
            output_tokens=int(
                usage.get("output_tokens")
                or usage.get("outputTokens")
                or usage.get("completion_tokens")
                or 0
            ),
            cost_usd=usage.get("cost"),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
