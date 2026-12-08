"""Deliberation Loop — the 10-step coordinator loop (DESIGN.md section 3).

The Coordinator is code, not an agent. Every loop is bounded by the session
budgets; exceeding any cap force-stops with a partial answer.
"""

from __future__ import annotations

import ast
import json
import re
import hashlib
import math
import shutil
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from . import (assembly, browser_acceptance, classifier, config, executor, intent,
               recovery, rounds, skills, smoke, validation)
from .artifacts import (
    ARTIFACT_MARKER as _ARTIFACT_MARKER,
    BLOCK_START as _BLOCK_START,
    basename as _basename,
    clean_artifact_body as _clean_artifact_body,
    html_doc_end as _html_doc_end,
    parse_proposals as _parse_proposals_impl,
    strip_code_fence as _strip_code_fence,
)
from .classifier import _ATTACHMENTS_MARKER, binary_format_of, classify
from .composer import compose, fallback_final, parse_final
from .executor import CapabilityContractError, ExecutionError
from .governance import ApprovalRequired, BudgetExceeded, Governance
from .logstore import LogStore
from .models import (
    MAX_AGENT_CALLS,
    MAX_WALL_SECONDS,
    ApprovalPolicy,
    ArtifactLineage,
    BuildRecipe,
    Classification,
    CollaborationAssignment,
    Complexity,
    Contribution,
    Council,
    CouncilMember,
    FinalAnswer,
    IntegrationProposal,
    InputRequest,
    MaterializationMode,
    MaterializationPlan,
    ProposedAction,
    RecoveryState,
    ReviewStatus,
    RoundSpec,
    Session,
    SessionStatus,
    Role,
    TaskType,
    utcnow,
)
from .registry import (
    AdapterResult,
    AgentCallStopped,
    AgentError,
    AgentInputRequired,
    AgentRegistry,
)
from .roles import build_council
from .rounds import (
    _GOVERNANCE_CONTEXT,
    _output_contract,  # noqa: F401 - retained as a tested loop compatibility export
    _recent_context,
    _skill_hints,  # noqa: F401 - retained as a tested loop compatibility export
    delegation_contract,  # noqa: F401 - retained as a tested loop compatibility export
    lead_prompt,  # noqa: F401 - retained as a tested loop compatibility export
    role_instruction,
)
from .sessions import SessionManager
from .skills import get_skill
from . import cancellation
from .cancellation import SessionCancelled  # re-exported for callers (service)
from .uploads import image_inputs
from .workbench import execution_text


# Actionable draft proposals (writes/exec/stage/promote) — distinct from the
# read-skill actions (read_file/search_project/list_dir) that also land in
# proposed_actions for audit. The "did we collect / are we past deliberation"
# guards must count only these, not read requests. (Most now execute freely;
# only `promote` pauses for approval — but all are "the council produced work".)
_PROPOSAL_KINDS = {"write_file", "edit_file", "run_tests", "stage", "promote"}


def _execution_task(session: Session) -> str:
    """The raw request plus the stable Outcome Contract used by every seat."""
    return execution_text(session.task.text, session.outcome_contract)


def _requested_names_text(session: Session) -> str:
    """Where the user can name an output: their own words and the contract's
    deliverables. A filename inside an attached document is not a request."""
    directive = (session.task.text or "").split(_ATTACHMENTS_MARKER, 1)[0]
    return "\n".join([directive, *map(str, (session.outcome_contract or {}).get("deliverables") or [])])


def _has_proposals(session: Session) -> bool:
    """Does the DELIVERY pipeline have work: write/edit/test proposals from the
    lead, a delegated talent, or materialize/salvage. Panel-seat files
    (namespaced advisory drafts like 'codex__index.html') deliberately do NOT
    count — they must never suppress materialization/salvage or masquerade as
    the deliverable."""
    return any(a.kind in _PROPOSAL_KINDS and a.role != Role.panelist
               for a in session.proposed_actions)

AgentCall = Callable[[CouncilMember, str], Contribution]


class QualityGateFailed(Exception):
    """A required implementation or release-quality quorum was not satisfied."""


class ResearchUnavailable(QualityGateFailed):
    """The task asked for sourced research and no sourced retrieval succeeded."""


def _record_action_execution_failure(
    session: Session, action: ProposedAction, error: ExecutionError,
) -> None:
    """Keep the failing layer machine-readable before prose can erase it."""
    action.status = "failed"
    action.error = str(error)
    if isinstance(error, CapabilityContractError):
        action.failure_layer = "orchestrator"
        session.stop_reason = (
            f"orchestrator capability contract failed for {action.kind}: {error}"
        )
        recovery.record_failure(
            session,
            stage="orchestrator",
            category="capability_contract",
            summary=str(error),
            evidence={
                "action_id": action.action_id,
                "action_kind": action.kind,
                "filename": action.filename,
            },
            responsible_owner="coordinator",
            recoverable=False,
            action_id=action.action_id,
            failure_layer="orchestrator",
            retry_classification="nonrecoverable_contract",
        )
    else:
        action.failure_layer = "author"
        if action.kind in {"build_artifact", "run_tests", "install_deps"}:
            category = {
                "build_artifact": "build_command_failed",
                "run_tests": "test_command_failed",
                "install_deps": "dependency_install_failed",
            }[action.kind]
            raw_command_result = (action.args or {}).get("command_result", "")
            try:
                structured_command_result = (
                    json.loads(raw_command_result)
                    if isinstance(raw_command_result, str) and raw_command_result
                    else dict(raw_command_result or {})
                )
            except (TypeError, ValueError):
                structured_command_result = {"raw": str(raw_command_result)[:4000]}
            structured_command_result.setdefault(
                "command", (action.args or {}).get("command", ""))
            structured_command_result["error"] = str(error)[:4000]
            recovery.record_failure(
                session,
                stage="build" if action.kind == "build_artifact" else "execution",
                category=category,
                summary=str(error),
                evidence={
                    "action_id": action.action_id,
                    "action_kind": action.kind,
                    "filename": action.filename,
                    "args": dict(action.args or {}),
                    "error": str(error)[:4000],
                },
                artifact_path=action.filename,
                responsible_owner=session.work_package_owner,
                producer_paths=(
                    session.materialization_plan.producing_files
                    if session.materialization_plan else []
                ),
                command_result=structured_command_result,
                recoverable=True,
                action_id=action.action_id,
                failure_layer="author",
                retry_classification="repair_producer_then_replay_gate",
            )
        else:
            recovery.record_failure(
                session,
                stage="execution",
                category="action_execution_failed",
                summary=str(error),
                evidence={
                    "action_id": action.action_id,
                    "action_kind": action.kind,
                    "filename": action.filename,
                },
                artifact_path=action.filename,
                responsible_owner=(
                    session.work_package_owner or action.role.value
                ),
                producer_paths=[action.filename] if action.filename else [],
                recoverable=True,
                action_id=action.action_id,
                failure_layer="author",
                retry_classification="changed_action_or_distinct_seat",
            )

# Guards mutable session state (budget counter, contributions, unresolved,
# council roster, log writes) so parallel sibling consults can't race. Held only
# for tiny bookkeeping critical sections — NEVER across an agent call.
_SESSION_LOCK = threading.Lock()
# Two machine-wide concurrency bounds: heavy local CLI subprocesses share the
# tight one; HTTP-backed seats (OpenRouter) share a larger one so a 7-seat panel
# isn't forced into waves by a subprocess limit only 3 of its seats actually
# load (adapters declare local_process; unknown adapters count as local).
_CLI_SEMAPHORE = threading.Semaphore(config.MAX_PARALLEL_AGENTS)
_API_SEMAPHORE = threading.Semaphore(config.MAX_PARALLEL_API_AGENTS)
# The widest a fan-out pool ever needs to be — the semaphores do the real gating.
_MAX_FANOUT_WORKERS = config.MAX_PARALLEL_AGENTS + config.MAX_PARALLEL_API_AGENTS


def _agent_semaphore(registry: AgentRegistry, agent: str) -> threading.Semaphore:
    # duck-typed registry doubles (tests) may not expose .get — treat their
    # agents as local, the conservative side
    getter = getattr(registry, "get", None)
    adapter = getter(agent) if callable(getter) else None
    return _CLI_SEMAPHORE if getattr(adapter, "local_process", True) else _API_SEMAPHORE


def _effective_agent_timeout(
    session: Session, agent: str, requested: Optional[int] = None,
) -> int:
    """Resolve only explicit runtime policy; legacy Settings caps are ignored.

    Zero defers to the absolute buffered/streaming ceiling at dispatch time.
    A positive stage/installation value supplies a narrower explicit deadline.
    """
    if requested is None:
        return max(0, int(config.agent_timeout(agent)))
    return max(0, int(requested))


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _package_seconds_remaining(session: Session) -> Optional[int]:
    """Whole seconds left, or ``None`` when no package deadline is enabled."""
    if not session.package_deadline_at:
        return (
            config.PACKAGE_AUTHOR_DEADLINE
            if config.PACKAGE_AUTHOR_DEADLINE > 0 else None
        )
    remaining = (
        _parse_utc(session.package_deadline_at) - datetime.now(timezone.utc)
    ).total_seconds()
    return max(0, math.ceil(remaining))


def _ensure_package_deadline(session: Session, store: LogStore) -> Optional[int]:
    """Persist the absolute deadline shared by every package phase."""
    if not session.package_deadline_at and config.PACKAGE_AUTHOR_DEADLINE > 0:
        now = datetime.now(timezone.utc)
        session.package_started_at = now.isoformat()
        session.package_deadline_at = (
            now + timedelta(seconds=config.PACKAGE_AUTHOR_DEADLINE)
        ).isoformat()
        store.log_event(
            session.session_id,
            "package_deadline_started",
            {
                "package": session.work_package_id,
                "owner": session.work_package_owner,
                "deadline_at": session.package_deadline_at,
                "limit_s": config.PACKAGE_AUTHOR_DEADLINE,
            },
        )
        store.save_session(session)
    return _package_seconds_remaining(session)


def _package_time_available(session: Session) -> bool:
    remaining = _package_seconds_remaining(session)
    return remaining is None or remaining > 0


def _package_call_timeout(session: Session, member: CouncilMember, requested: int) -> int:
    remaining = _package_seconds_remaining(session)
    if remaining is not None and remaining <= 0:
        raise QualityGateFailed(
            f"package {session.work_package_id or 'implementation'} exhausted its shared "
            "authoring deadline"
        )
    bounded = requested
    if remaining is not None and (bounded <= 0 or remaining < bounded):
        bounded = remaining
    return _effective_agent_timeout(session, member.agent, bounded)


def _codifier(session: Session) -> Optional[CouncilMember]:
    """Who does the post-panel CODIFY + EXAMINE work — selecting, reviewing, and
    fixing the panel's output and finishing the deliverable. This is the STRONG
    model: the SUMMARIZER seat when one is active (set it to a strong model in
    Settings → Role mapping), else the lead. The lead stays fast for stage-1
    orchestration (kicking things off, feeding the panel, pulling in talents); the
    codifier is the strong stage-3 examiner/finisher."""
    summ = session.council.get(Role.summarizer)
    if summ and summ.active and summ.agent:
        return summ
    return session.council.get(Role.lead)


def _steering_checkpoint(
    session: Session, store: LogStore, prompt: str
) -> str:
    """Apply durable operator guidance between model calls.

    API threads only append commands to SQLite. The worker that owns the live
    Session claims one-shot commands here, which prevents stale snapshots and
    concurrent panel calls from applying the same budget change twice.
    """
    workbench = getattr(store, "workbench", None)
    if workbench is None:
        return prompt
    try:
        directives = workbench.list_active_directives(session.session_id)
        claimed = workbench.claim_steering(
            session.session_id,
            claimed_by=f"worker:{threading.get_ident()}",
        )
    except Exception as exc:  # steering must not make an otherwise valid run fail
        store.log_event(
            session.session_id,
            "steering_checkpoint_failed",
            {"detail": str(exc)[:300]},
        )
        return prompt

    finish_requested = False
    for command in claimed:
        try:
            if command.kind == "increase_budget":
                try:
                    increments = json.loads(command.directive or "{}")
                except (json.JSONDecodeError, TypeError):
                    increments = {"agent_calls": command.amount}
                with _SESSION_LOCK:
                    # Clamp to the ceilings Budgets declares. `+=` on a model
                    # field is a plain attribute set, which pydantic does not
                    # re-validate, so an unclamped increase can persist a value
                    # the model will refuse to load back — poisoning the
                    # session permanently. Grant what the ceiling allows.
                    session.budgets.max_agent_calls = min(
                        MAX_AGENT_CALLS,
                        session.budgets.max_agent_calls + max(
                            0, int(increments.get("agent_calls") or command.amount or 0)
                        ),
                    )
                    session.budgets.max_wall_seconds = min(
                        MAX_WALL_SECONDS,
                        session.budgets.max_wall_seconds + max(
                            0, int(increments.get("duration_seconds") or 0)
                        ),
                    )
                    session.consent_extra_rounds += max(
                        0, int(increments.get("rounds") or 0)
                    )
                    session.budgets_locked = True
                    store.save_session(session)
            elif command.kind == "finish_now":
                with _SESSION_LOCK:
                    session.compose_now = True
                    finish_requested = True
                    store.save_session(session)
            workbench.mark_steering_applied(
                command.command_id, claim_token=command.claim_token
            )
            store.log_event(
                session.session_id,
                "steering_applied",
                {
                    "command_id": command.command_id,
                    "kind": command.kind,
                },
            )
        except Exception as exc:
            try:
                workbench.release_steering_claim(
                    command.command_id, command.claim_token
                )
            except Exception:
                pass
            store.log_event(
                session.session_id,
                "steering_apply_failed",
                {
                    "command_id": command.command_id,
                    "kind": command.kind,
                    "detail": str(exc)[:300],
                },
            )

    steering_lines: list[str] = []
    for command in directives:
        directive = (command.directive or "").strip()
        if directive:
            steering_lines.append(
                f"- {command.kind.replace('_', ' ').upper()}: {directive}"
            )
    if finish_requested:
        steering_lines.append(
            "- FINISH: make this current step conclusive; the coordinator will "
            "compose immediately afterward"
        )
    if session.approval_policy == ApprovalPolicy.god_mode:
        steering_lines.append(
            "- GOD MODE: advance consent is active. Never ask whether you may "
            "continue, proceed, write, build, or use an in-contract action. Make "
            "reasonable reversible assumptions and finish. Ask the human only "
            "for essential information the coordinator cannot infer (for example "
            "a destination, credential, or genuinely ambiguous product choice)."
        )
    if not steering_lines:
        return prompt
    context = "\n".join(steering_lines)[:5000]
    return (
        f"{prompt}\n\nOPERATOR STEERING (authoritative for all remaining work):\n"
        f"{context}\n"
    )


def _agent_call(
    session: Session, registry: AgentRegistry, store: LogStore,
    member: CouncilMember, prompt: str, timeout_s: Optional[int] = None, reserve: int = 0,
    images: Optional[list[dict]] = None, cwd: Optional[str] = None,
) -> Contribution:
    # Cooperative cancellation: every agent call passes through here, so this is
    # the one checkpoint that aborts a run the human cancelled mid-flight.
    if (cancellation.is_requested(session.session_id)
            or (session.worker_lease
                and not store.lease_is_current(session.session_id, session.worker_lease))):
        raise SessionCancelled()
    prompt = _steering_checkpoint(session, store, prompt)
    # `reserve` calls are held back for the composer; never reserve the
    # entire budget so tiny test budgets still allow one deliberation call.
    cap = session.budgets.max_agent_calls - max(0, min(reserve, session.budgets.max_agent_calls - 1))
    # Reserve a budget slot UP FRONT (under lock) so concurrent fan-out calls
    # cannot oversubscribe either the session or goal. A failed session-local
    # completion slot is reusable, but the durable goal reservation is never
    # refunded: every physical provider dispatch costs time and money.
    with _SESSION_LOCK:
        if session.agent_calls >= cap:
            raise BudgetExceeded(
                f"max_agent_calls={session.budgets.max_agent_calls} reached"
                + (f" (cap {cap} with {reserve} reserved for composition)" if reserve else "")
            )
        goal_store = getattr(store, "goal_store", None)
        spends_goal_budget = bool(session.goal_id and goal_store is not None)
        if spends_goal_budget and session.task.source == "followup":
            # A finished goal grants no more calls, so a question about it was
            # refused every model. It runs on the follow-up's own budget.
            goal = goal_store.get(session.goal_id)
            spends_goal_budget = bool(
                goal and goal.status not in {"completed", "failed", "cancelled"})
        if spends_goal_budget:
            reservation = goal_store.reserve_model_call(
                session.goal_id,
                session_id=session.session_id,
                agent=member.agent,
                phase=session.phase or member.role.value,
            )
            if reservation is None:
                raise BudgetExceeded(
                    "goal model-call budget exhausted before provider dispatch"
                )
            session.goal_model_call_reservation_ids.append(
                reservation["reservation_id"]
            )
        session.agent_calls += 1
        session.agent_call_attempts += 1
        attempt = session.agent_call_attempts
    attempt_started = time.monotonic()
    getter = getattr(registry, "get", None)
    adapter = getter(member.agent) if callable(getter) else None
    stream_supervised = bool(getattr(adapter, "streams_progress", False))
    # A productive response has no guessed wall-clock deadline. Streaming APIs
    # may retain an independent provider-stall detector; elapsed time itself is
    # supervised through the dashboard for both API and CLI seats.
    timeout_s = (
        config.OPENROUTER_HARD_TIMEOUT
        if stream_supervised
        else _effective_agent_timeout(session, member.agent, timeout_s)
    )
    if not stream_supervised and timeout_s <= 0:
        timeout_s = config.BUFFERED_CALL_HARD_TIMEOUT
    call_id = f"call_{threading.get_ident()}_{time.monotonic_ns()}"
    store.log_event(
        session.session_id, "agent_call_queued",
        {"call_id": call_id, "agent": member.agent, "role": member.role.value,
         "timeout_s": timeout_s, "attempt": attempt},
    )
    # Tag this worker thread with the session so the CLI adapter can register its
    # subprocess for hard cancellation (kill on request). current_session is
    # thread-local, so each parallel worker tags itself independently.
    cancellation.set_current_session(session.session_id)
    try:
        # The semaphore bounds concurrency per adapter kind (never held across
        # the budget lock, so bookkeeping never blocks on a slow call).
        with _agent_semaphore(registry, member.agent):
            # A queued package author gets only the wall-clock time still left
            # after waiting for its concurrency slot.  This is what makes the
            # deadline package-wide instead of N independent per-call clocks.
            if session.collaboration_mode == "build_team" and session.package_deadline_at:
                remaining = _package_seconds_remaining(session)
                if remaining is not None and remaining <= 0:
                    raise AgentError("shared package authoring deadline reached before dispatch")
                if remaining is not None and (timeout_s <= 0 or remaining < timeout_s):
                    timeout_s = remaining
            started_at = utcnow()
            coding_call = bool(
                session.classification
                and session.classification.task_type == TaskType.code
            )
            stall_timeout_s = (
                config.OPENROUTER_OUTPUT_STALL_TIMEOUT
                if stream_supervised else None
            )
            activity = {
                "call_id": call_id, "agent": member.agent, "role": member.role.value,
                "state": "running", "started_at": started_at,
                "last_progress_at": started_at, "progress_chars": 0,
                "progress_detail": "request dispatched", "timeout_s": timeout_s,
                "timeout_policy": (
                    "hard_deadline" if timeout_s > 0 else "operator_supervised"
                ),
                "stall_timeout_s": stall_timeout_s,
                "operator_checkin_s": (
                    config.MODEL_OPERATOR_CHECKIN_SECONDS
                    if timeout_s == 0 else None
                ),
                "operator_stoppable": True,
                "attempt": attempt,
                "package_deadline_at": session.package_deadline_at,
            }
            with _SESSION_LOCK:
                session.active_agent_calls.append(activity)
                store.log_event(session.session_id, "agent_call_started", activity)
                store.save_session(session)
            last_progress_save = [0.0]
            last_progress_chars = [0]

            def _record_progress(chars: int, detail: str, tail: str = "") -> None:
                """Persist a throttled, token-backed heartbeat for the dashboard."""
                now = time.monotonic()
                # The adapter reports cumulative output characters. Ignore
                # keep-alives and duplicate callbacks: they are not progress.
                if chars <= last_progress_chars[0] and detail == "output":
                    return
                last_progress_chars[0] = max(last_progress_chars[0], chars)
                with _SESSION_LOCK:
                    current = next((item for item in session.active_agent_calls
                                    if item.get("call_id") == call_id), None)
                    if current is None:
                        return
                    current["last_progress_at"] = utcnow()
                    current["progress_chars"] = last_progress_chars[0]
                    current["progress_detail"] = detail[:80]
                    if tail:
                        # what the model is literally writing right now
                        current["tail"] = tail[-400:]
                    # One small WAL write every two seconds is enough for a live
                    # UI without turning a token stream into a write storm.
                    if now - last_progress_save[0] >= 2.0:
                        last_progress_save[0] = now
                        store.log_event(
                            session.session_id, "agent_call_progress",
                            {"call_id": call_id, "agent": member.agent,
                             "chars": last_progress_chars[0], "detail": detail[:80]},
                        )
                        store.save_session(session)

            cancellation.set_current_call(call_id)
            cancellation.set_call_kind("coding" if coding_call else "routine")
            cancellation.register_progress(session.session_id, call_id, _record_progress)
            try:
                # cwd only when set: registry doubles in tests (and simple
                # embedder registries) don't take the kwarg.
                result = registry.call(
                    member.agent, member.role, prompt, timeout_s, images=images,
                    **({"cwd": cwd} if cwd else {}))
            finally:
                cancellation.unregister_progress(session.session_id, call_id)
                cancellation.clear_call(session.session_id, call_id)
                cancellation.set_current_call(None)
                cancellation.set_call_kind(None)
                with _SESSION_LOCK:
                    session.active_agent_calls = [
                        item for item in session.active_agent_calls
                        if item.get("call_id") != call_id
                    ]
                    store.save_session(session)
    except AgentInputRequired as e:
        e.role = member.role  # enrich with call-site context for the InputRequest
        e.agent_name = member.agent
        with _SESSION_LOCK:
            session.agent_calls -= 1  # paused, not completed — resume re-counts it
            session.agent_attempt_duration_ms += int(
                (time.monotonic() - attempt_started) * 1000
            )
        raise
    except AgentCallStopped as exc:
        elapsed_ms = int((time.monotonic() - attempt_started) * 1000)
        with _SESSION_LOCK:
            store.log_event(
                session.session_id, "agent_call_stopped",
                {"call_id": call_id, "agent": member.agent,
                 "role": member.role.value, "attempt": attempt,
                 "detail": str(exc)[:300], "duration_ms": elapsed_ms,
                 "progress_chars": activity.get("progress_chars", 0),
                 "partial_output_tail": activity.get("tail", "")},
            )
            session.agent_calls -= 1
            session.agent_attempt_duration_ms += elapsed_ms
            store.save_session(session)
        raise
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - attempt_started) * 1000)
        with _SESSION_LOCK:
            store.log_event(
                session.session_id, "agent_call_failed",
                {"call_id": call_id, "agent": member.agent,
                 "role": member.role.value, "attempt": attempt,
                 "error": str(exc)[:300], "duration_ms": elapsed_ms},
            )
            session.agent_calls -= 1  # failed — release the reserved slot
            session.agent_attempt_duration_ms += elapsed_ms
            store.save_session(session)
        raise
    finally:
        cancellation.set_current_call(None)
        cancellation.set_call_kind(None)
        cancellation.set_current_session(None)
    if (cancellation.is_requested(session.session_id)
            or (session.worker_lease
                and not store.lease_is_current(session.session_id, session.worker_lease))):
        elapsed_ms = int((time.monotonic() - attempt_started) * 1000)
        with _SESSION_LOCK:
            session.agent_attempt_duration_ms += elapsed_ms
            store.log_event(
                session.session_id,
                "agent_call_discarded",
                {
                    "call_id": call_id,
                    "agent": member.agent,
                    "role": member.role.value,
                    "attempt": attempt,
                    "duration_ms": elapsed_ms,
                    "reason": "cancelled or stale worker lease after response",
                },
            )
            store.save_session(session)
        raise SessionCancelled()
    contribution = Contribution(
        round=session.current_round,
        role=member.role,
        agent=member.agent,
        content=result.content,
        model=result.model,
        tokens=result.tokens,
        duration_ms=result.duration_ms,
    )
    elapsed_ms = int((time.monotonic() - attempt_started) * 1000)
    with _SESSION_LOCK:
        store.log_event(
            session.session_id, "agent_call_finished",
            {"call_id": call_id, "agent": member.agent,
             "role": member.role.value, "duration_ms": result.duration_ms,
             "elapsed_ms": elapsed_ms},
        )
        session.agent_attempt_duration_ms += elapsed_ms
        session.successful_agent_calls[member.agent] = (
            session.successful_agent_calls.get(member.agent, 0) + 1
        )
        session.contributions.append(contribution)
        store.log_event(
            session.session_id,
            "contribution",
            {"round": contribution.round, "role": member.role.value,
             "agent": member.agent, "chars": len(result.content)},
        )
        # A seat that wrote files itself bypassed the executor and the approval
        # kernel entirely — true of ANY local CLI seat, since each is a
        # subprocess with the user's privileges. The bytes are quarantined in
        # the session sandbox by the adapter; surface them here so a run cannot
        # claim an ungoverned file as a delivered artifact (live: a 'succeeded'
        # answer linked a PDF that no proposed action had ever produced).
        if getattr(result, "ungoverned_writes", None):
            store.log_event(
                session.session_id, "ungoverned_cli_write",
                {"call_id": call_id, "agent": member.agent,
                 "role": member.role.value, "files": result.ungoverned_writes[:50]},
            )
            session.unresolved.append(
                f"{member.agent} wrote {len(result.ungoverned_writes)} file(s) outside "
                "the governed path; quarantined under the session sandbox in "
                "'_ungoverned/': " + ", ".join(result.ungoverned_writes[:10])
            )
        # Persist NOW: the dashboard polls the stored snapshot, and deliberation
        # otherwise saves only at status transitions — a whole round of panel
        # takes, syntheses, and talent answers stayed invisible until the run
        # paused or finished. One small WAL write per multi-second agent call.
        store.save_session(session)
    return contribution


def _readable_files(session: Session, data_dir) -> list[str]:
    """Files already saved in this session's artifacts sandbox — the only
    things an agent may pull mid-deliberation via the read_file skill."""
    d = executor.artifacts_dir(data_dir, session.session_id)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_file())


def _runtime_dependency_sources(session: Session, filename: str) -> list[tuple[str, str]]:
    """Load declared runtime dependencies with their provenance preserved.

    A JavaScript module that extends ``Game`` is not a standalone page.  The
    old smoke check ran that file by itself and rejected correct candidates with
    ``Game is not defined``.  Returning named chunks instead of one opaque
    string lets validation distinguish a dependency/integration failure from a
    defect in the package currently being verified.
    """
    if Path(filename).suffix.lower() not in {".js", ".mjs"}:
        return []
    names = list(session.runtime_dependencies)
    if not names and Path(filename).name != "core.js":
        names = ["core.js"]
    # Verification happens before promotion, so dependencies produced alongside
    # the current artifact exist only in this session sandbox.  It must be the
    # first lookup root, followed by previously accepted project locations.
    roots = [executor.artifacts_dir(config.DATA_DIR, session.session_id),
             session.workspace_root, session.delivery_root, session.established_root]
    chunks: list[tuple[str, str]] = []
    target = str(filename or "").strip().replace("\\", "/")
    for name in names:
        rel = str(name or "").strip().replace("\\", "/")
        if not rel or rel == target:
            continue
        for root in roots:
            if not root:
                continue
            try:
                path = executor.resolve_in_workspace(Path(root), rel)
            except ExecutionError:
                continue
            try:
                if path.is_file():
                    expected = session.dependency_hashes.get(rel)
                    if expected:
                        try:
                            actual = hashlib.sha256(path.read_bytes()).hexdigest()
                        except OSError:
                            continue
                        if actual != expected:
                            continue
                    chunks.append((rel, path.read_text(encoding="utf-8", errors="replace")))
                    break
            except OSError:
                continue
    return chunks


def _runtime_prelude(session: Session, filename: str) -> str:
    """Compatibility export: dependency bytes in their declared load order."""
    return "\n\n".join(text for _name, text in _runtime_dependency_sources(session, filename))


def _accepted_dependency_context(session: Session, data_dir) -> str:
    """Load the exact accepted hard dependencies for a package author.

    CLI agents run in an intentionally empty directory, so naming a staged file
    in the prompt does not let them inspect it. Runtime consumers need the real
    bytes (and hash), not an architect's prose paraphrase of a future API.
    """
    roots = [
        executor.artifacts_dir(data_dir, session.session_id),
        session.workspace_root,
        session.delivery_root,
        session.established_root,
    ]
    chunks: list[str] = []
    for raw_name in session.runtime_dependencies:
        name = str(raw_name or "").strip().replace("\\", "/")
        if not name:
            continue
        loaded: Optional[tuple[Path, bytes]] = None
        for root in roots:
            if not root:
                continue
            try:
                path = executor.resolve_in_workspace(Path(root), name)
                if path.is_file():
                    loaded = (path, path.read_bytes())
                    break
            except (OSError, ExecutionError):
                continue
        if loaded is None:
            continue
        _path, raw = loaded
        digest = hashlib.sha256(raw).hexdigest()
        expected = session.dependency_hashes.get(name)
        if expected and digest != expected:
            continue
        body = raw.decode("utf-8", errors="replace")
        chunks.append(f"===== ACCEPTED DEPENDENCY: {name} SHA256:{digest} =====\n{body}")
    return "\n\n".join(chunks)


def _accepted_dependency_manifest(session: Session) -> str:
    names = _normalized_paths(session.runtime_dependencies)
    if not names:
        return ""
    return (
        "COMPLETE ACCEPTED INPUTS ARE FILES IN YOUR ISOLATED WORKING DIRECTORY.\n"
        "Read them directly; never reconstruct them from a prose excerpt. You may "
        "edit only the declared package output/producer paths if your CLI supports "
        "workspace writes; the coordinator captures those diffs and still applies "
        "the normal contract and validation gates. Never modify accepted inputs.\n"
        + "\n".join(
            f"- {name} sha256={session.dependency_hashes.get(name, 'live revision input')}"
            for name in names
        )
        + "\n- _gangof8_manifest.json contains the machine-readable manifest."
    )


def _prepare_package_working_set(
    session: Session, store: LogStore, member: CouncilMember, wave: str,
) -> str:
    """Copy complete, hash-sealed package inputs into a fresh author cwd."""
    artifacts = executor.artifacts_dir(store.data_dir, session.session_id)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", member.agent or "author")
    root = artifacts / "working_sets" / f"{wave}_{slug}_{time.monotonic_ns()}"
    root.mkdir(parents=True, exist_ok=False)
    roots = [
        artifacts,
        session.workspace_root,
        session.delivery_root,
        session.established_root,
    ]
    files: list[dict] = []
    missing: list[str] = []
    inputs = list(dict.fromkeys([
        *_normalized_paths(session.runtime_dependencies),
        *_normalized_paths(session.revision_targets),
        *_normalized_paths(
            session.materialization_plan.authoritative_inputs
            if session.materialization_plan else []
        ),
        *_normalized_paths([
            name for name in (
                session.materialization_plan.build.inputs
                if session.materialization_plan and session.materialization_plan.build
                else []
            )
            if name not in (
                session.materialization_plan.producing_files
                if session.materialization_plan else []
            )
        ]),
    ]))
    for name in inputs:
        source: Optional[Path] = None
        for candidate_root in roots:
            if not candidate_root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(candidate_root), name)
            except (ExecutionError, OSError):
                continue
            if candidate.is_file():
                source = candidate
                break
        if source is None:
            missing.append(name)
            continue
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        expected = (session.dependency_hashes.get(name)
                    or session.revision_base_hashes.get(name))
        if expected and digest != expected:
            missing.append(f"{name} (hash drift)")
            continue
        target = executor.resolve_in_workspace(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files.append({"path": name, "sha256": digest, "bytes": len(raw)})
        if session.materialization_plan:
            session.materialization_plan.input_hashes[name] = digest
    # Existing producers and failed/current outputs are repair baselines, not
    # mandatory upstream inputs. Include them whole when present, but do not
    # make a first authoring attempt fail merely because it is creating them.
    optional = list(dict.fromkeys([
        *_normalized_paths(session.required_files),
        *_normalized_paths(
            session.materialization_plan.producing_files
            if session.materialization_plan else []
        ),
    ]))
    copied = {item["path"] for item in files}
    for name in optional:
        if name in copied:
            continue
        source = None
        for candidate_root in roots:
            if not candidate_root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(candidate_root), name)
            except (ExecutionError, OSError):
                continue
            if candidate.is_file():
                source = candidate
                break
        if source is None:
            continue
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        target = executor.resolve_in_workspace(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files.append({"path": name, "sha256": digest, "bytes": len(raw),
                      "baseline": True})
    if missing:
        raise QualityGateFailed(
            "could not prepare complete package working set: " + ", ".join(missing)
        )
    manifest = {
        "session_id": session.session_id,
        "package_id": session.work_package_id,
        "author": member.agent,
        "wave": wave,
        "root": str(root),
        "files": files,
        "created_at": utcnow(),
    }
    (root / "_gangof8_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    history = list(session.working_set_manifest.get("history") or [])
    history.append(manifest)
    session.working_set_manifest = {"latest": manifest, "history": history[-24:]}
    store.log_event(
        session.session_id, "package_working_set_prepared",
        {"author": member.agent, "wave": wave, "root": str(root),
         "files": files},
    )
    store.save_session(session)
    return str(root)


def _normalized_paths(names: list[str]) -> list[str]:
    """Normalize only separators; path validity was enforced by Goal parsing."""
    out: list[str] = []
    for raw in names:
        name = (raw or "").strip().replace("\\", "/")
        if name and name not in out:
            out.append(name)
    return out


def _revision_targets(session: Session) -> list[str]:
    """Outputs that intentionally replace an input in the same project path."""
    explicit = _normalized_paths(session.revision_targets)
    if explicit:
        return explicit
    required = set(_normalized_paths(session.required_files))
    return [name for name in _normalized_paths(session.runtime_dependencies)
            if name in required]


def _is_in_place_revision(session: Session) -> bool:
    return bool(_revision_targets(session))


def _ensure_session_materialization_plan(session: Session) -> None:
    """Backfill a build contract for one-shot binary deliverables."""
    if session.materialization_plan or not session.classification:
        return
    formats = list(session.classification.deliverable_formats or [])
    if not formats:
        return
    contract_text = _requested_names_text(session)
    named: list[str] = []
    for fmt in formats:
        # Only quotes, or a Capitalised Title after "named"/"called"/"as", can
        # put a space in a filename. Otherwise the sentence became the name.
        ext = re.escape(fmt)
        match = (
            re.search(rf"[\"'`“]([\w][\w./\\ -]*\.(?i:{ext}))[\"'`”]", contract_text)
            or re.search(rf"\b(?i:named|called|titled|as)\s+((?:[A-Z0-9][\w-]* )+"
                         rf"[A-Z0-9][\w-]*\.(?i:{ext}))(?!\w)", contract_text)
            or re.search(rf"(?<![\w./\\-])(\w[\w./\\-]*\.(?i:{ext}))(?!\w)", contract_text)
        )
        if match:
            named.append(match.group(1).strip().replace("\\", "/"))
    outputs = list(dict.fromkeys(named))
    if not outputs:
        outputs = [f"deliverable.{fmt}" for fmt in formats]
    producer = "_gangof8/build_output.py"
    validators = [f"format:{fmt}" for fmt in formats]
    session.materialization_plan = MaterializationPlan(
        mode=MaterializationMode.build,
        producing_files=[producer],
        release_files=outputs,
        validator_ids=validators,
        contract_assertions=list(
            (session.outcome_contract or {}).get("acceptance_criteria") or []
        ),
        build=BuildRecipe(
            command=f"python {producer}", inputs=[producer], outputs=outputs,
            validator_ids=validators,
        ),
    )
    if not session.required_files:
        session.required_files = outputs


def _requires_file_output(session: Session) -> bool:
    """Whether success requires a real executed file mutation.

    ``task_type == code`` used to be the only unconditional branch at the
    delivery gate. That let a content/output task (or an explicitly seeded
    existing-file revision) fall through to the composer after every author
    had stubbed, timed out, or failed. Composer prose is not a deliverable.

    An intentional build-team analysis package may still declare no outputs;
    keep that narrow case answer-only unless the classifier itself says the
    package produces an output or it is an in-place revision.
    """
    classification = session.classification
    revision = _is_in_place_revision(session)
    if classification is None:
        return revision
    # ``action`` uses produces_output to mean an external side effect may be
    # proposed (send/delete/deploy), not that a file deliverable was promised.
    # Those actions have their own governance ledger and must not be forced
    # through the artifact gate merely because no write_file occurred.
    expects_output = bool(
        revision
        or classification.task_type == TaskType.code
        or (
            classification.produces_output
            and classification.task_type != TaskType.action
        )
    )
    analysis_only_package = bool(
        session.collaboration_mode == "build_team"
        and not session.required_files
        and not classification.produces_output
        and not revision
    )
    return expects_output and not analysis_only_package


def _intent_seat(session: Session, role_agents: Optional[dict[Role, str]],
                 registry: AgentRegistry) -> Optional[CouncilMember]:
    """Who answers the intent pass: a cheap seat that never authors.

    Defaults to the SUMMARIZER's model — conventionally the fast/cheap seat in
    this installation — and falls back to the lead so the pass still runs on a
    single-seat roster. Returns None when nothing is registered, which makes the
    whole pass a no-op rather than an error.
    """
    mapping = role_agents or config.ROLE_AGENTS
    names = registry.names()
    candidates = [
        config.INTENT_SEAT,
        mapping.get(Role.summarizer),
        mapping.get(Role.lead),
    ]
    for name in candidates:
        if name and name in names:
            return CouncilMember(role=Role.coordinator, agent=name, active=True)
    return None


def _intent_enabled(session: Session) -> bool:
    """Whether to spend one call reading the task with a model.

    'auto' (the default) skips the mock backend so the deterministic test suite
    and offline runs behave exactly as before; 'on' forces it everywhere.
    """
    mode = config.INTENT_MODE
    if mode == "off":
        return False
    if mode == "on":
        return True
    return (session.backend or config.BACKEND) != "mock"


def _refine_classification(
    session: Session, registry: AgentRegistry, store: LogStore,
    cls: Classification, task_text: str,
    role_agents: Optional[dict[Role, str]],
) -> Classification:
    """One cheap model call that reads the task, before anything expensive runs.

    Fail-open at every step: disabled, no seat, a failed call, an unparseable
    reply, or a reply that names nothing useful all leave the rule-based
    classification exactly as it was. The pass can improve the reading or raise
    a question about it; it can never block a run by itself.
    """
    if session.intent_reviewed or not _intent_enabled(session):
        return cls
    session.intent_reviewed = True
    member = _intent_seat(session, role_agents, registry)
    if member is None:
        store.log_event(session.session_id, "intent_skipped",
                        {"reason": "no registered seat"})
        return cls
    prompt = intent.intent_prompt(task_text, cls)
    if session.intent_clarification:
        prompt += (
            "\nThe user has already been asked about this and answered: "
            f"{session.intent_clarification!r}. Treat that as settled — report "
            "no ambiguity and give the reading it implies.\n"
        )
    try:
        reply = _agent_call(session, registry, store, member, prompt,
                            timeout_s=config.INTENT_TIMEOUT or None)
    except (AgentError, BudgetExceeded, AgentInputRequired) as e:
        store.log_event(session.session_id, "intent_skipped",
                        {"reason": str(e)[:200], "agent": member.agent})
        return cls
    parsed = intent.parse_intent(reply.content)
    if parsed is None:
        store.log_event(session.session_id, "intent_skipped",
                        {"reason": "reply was not parseable JSON",
                         "agent": member.agent})
        return cls

    session.intent = parsed.model_dump()
    new_type = None
    if parsed.task_type:
        try:
            new_type = TaskType(parsed.task_type)
        except ValueError:
            new_type = None
    # A revision session has already been pinned to `code` against the exact
    # recorded artifact; the intake analyst does not get to re-open that.
    if session.revision_targets:
        new_type = None
    changed = bool(
        (new_type is not None and new_type != cls.task_type)
        or parsed.deliverable_formats != cls.deliverable_formats
    )
    refined = classifier.with_intent(
        cls,
        task_type=new_type,
        produces_output=parsed.produces_output,
        deliverable_formats=parsed.deliverable_formats,
        note=(f"intent pass ({member.agent}, confidence {parsed.confidence:.2f}): "
              f"{parsed.deliverable or 'no deliverable stated'}"),
    )
    store.log_event(session.session_id, "intent_reviewed", {
        "agent": member.agent,
        "deliverable": parsed.deliverable,
        "confidence": parsed.confidence,
        "task_type": refined.task_type.value,
        "was_task_type": cls.task_type.value,
        "deliverable_formats": refined.deliverable_formats,
        "ambiguity": parsed.ambiguity,
        "options": parsed.options,
        "changed": changed,
    })
    return refined


def _maybe_ask_intent(
    session: Session, manager: SessionManager, store: LogStore,
) -> bool:
    """Ask ONE question when the reading genuinely forks. True ⇒ session paused.

    Deliberately hard to trigger. A coordinator that asks about everything is
    its own kind of useless, so all of these must hold: the analyst reported a
    concrete either/or, it was not confident, the user has not already been
    asked, and this is a real user request rather than a machine-generated
    package/goal prompt (those are written by the coordinator itself — there is
    nobody to clarify with and no ambiguity to resolve).
    """
    if not config.INTENT_CLARIFY or session.intent_clarified:
        return False
    if session.work_package_id or session.goal_id or session.goal_release:
        return False
    if not session.intent:
        return False
    parsed = intent.Intent(**session.intent)
    if not parsed.is_ambiguous():
        return False
    session.intent_clarified = True
    req = InputRequest(
        session_id=session.session_id, agent="system", role=Role.coordinator,
        round=session.current_round, purpose="clarify_intent", resume_token="",
        question=intent.clarifying_question(parsed),
    )
    session.input_requests.append(req)
    session.stop_reason = "the request reads two ways; asking before spending a run"
    store.log_event(session.session_id, "intent_clarification_requested", {
        "ambiguity": parsed.ambiguity, "options": parsed.options,
        "confidence": parsed.confidence,
    })
    manager.transition(session, SessionStatus.awaiting_input)
    return True


def _file_authors(session: Session) -> list[str]:
    """Every seat whose text is in the files as they now stand.

    Replayed in order, because a full rewrite replaces the earlier authors while
    an edit joins them."""
    by_file: dict[str, list[str]] = {}
    for action in session.proposed_actions:
        if action.role == Role.panelist or action.status != "executed":
            continue
        name = action.filename.replace("\\", "/")
        if action.kind == "write_file":
            by_file[name] = list(action.authors)
        elif action.kind == "edit_file":
            by_file.setdefault(name, []).extend(action.authors)
    return list(dict.fromkeys(a for names in by_file.values() for a in names if a))


def _review_seats(session: Session, council: Council, registry: AgentRegistry,
                  authors: list[str]) -> list[CouncilMember]:
    """Seats that may CHECK the deliverable, best first: registered models that
    wrote none of it.

    Ordered by the roles the user already mapped for checking (critic,
    fact_validator, red_team, ...) so an existing Settings role mapping decides
    who reviews — then any other registered seat. This is why the council lists
    nine talents across five models: the mapping is the product, it just was
    never obligatory. Returning a LIST (not one seat) is what lets a transient
    upstream failure fall through to the next model instead of dropping the
    check entirely.
    """
    names = set(registry.names())
    by_role = {m.role.value: m.agent for m in council.members if m.agent}
    ordered: list[str] = []
    for role_name in config.REVIEW_ROLE_PREFERENCE:
        agent = by_role.get(role_name)
        if agent and agent not in authors and agent in names and agent not in ordered:
            ordered.append(agent)
    for member in council.members:
        agent = member.agent
        if (agent and agent not in authors and agent in names
                and agent != "system" and agent not in ordered):
            ordered.append(agent)
    for name in sorted(names):
        if name not in authors and name not in ordered:
            ordered.append(name)
    return [CouncilMember(role=Role.critic, agent=a, active=True) for a in ordered]


def _review_deliverable(
    session: Session, council: Council, registry: AgentRegistry, store: LogStore,
    executed: list[ProposedAction], answer: str = "",
) -> None:
    """One model that did not write it checks the result before delivery.

    The floor of "one to do, one to check", guaranteed on EVERY route — not a
    routing profile, not a setting, and not dependent on session.panel (which
    the default route empties). Dynamic CONSULT/DELEGATE is untouched; this only
    makes the second pair of eyes obligatory.

    Covers answer-only runs too. Gating the check on file artifacts left every
    question and research task with exactly one model and no checker at all,
    which is the case the floor was introduced for; ``answer`` supplies the
    subject when a run produced prose rather than files.

    A FAIL is CONFIRMED by a second, different seat before it counts. One seat's
    bad call must not veto a good build (a live reviewer already failed a run
    whose PDF had in fact been built), but a confirmed FAIL is not commentary:
    the caller refuses delivery on it.
    """
    if session.review or config.REVIEW_MODE == "off":
        return
    if config.REVIEW_MODE != "on" and (session.backend or config.BACKEND) == "mock":
        return
    files: list[tuple[str, str]] = []
    for action in executed:
        try:
            text = Path(action.result_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            files.append((action.filename, text))
    # A BUILD's outputs ARE the deliverable, and they are usually binary — the
    # reviewer must be told they exist or it judges the generator alone and
    # rightly calls it "a script, not a PDF". Live: glm failed a run whose PDF
    # had in fact been built, because this list omitted it. Binary bytes are
    # useless in a prompt, so they are described (name, size, provenance) rather
    # than dumped; the executor already confirmed and hashed them.
    for action in session.proposed_actions:
        if (action.kind != "build_artifact" or action.status != "executed"
                or action.role == Role.panelist):
            continue
        for produced in _build_outputs(action):
            path = Path(produced)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            files.append((
                path.name,
                f"[BINARY DELIVERABLE — {size:,} bytes, produced and verified by "
                f"the approved build '{action.filename}'. Its bytes are not shown "
                "because they are not text. This file EXISTS and is what ships.]",
            ))
    subject = "files"
    if not files and answer.strip():
        # An answer-only run: the prose IS the deliverable, so it is what gets
        # checked. Without this the mandatory second pair of eyes silently did
        # not apply to questions or research at all.
        files = [("(the council's answer)", answer)]
        subject = "answer"
    if not files:
        return
    lead_agent = next((c.agent for c in reversed(session.contributions)
                       if c.role in (Role.lead, Role.implementer) and c.agent), "")
    authors = (_file_authors(session) if subject == "files"
               else list(session.final.authors) if session.final else [])
    if not authors and lead_agent:
        authors = [lead_agent]  # sessions saved before authorship was recorded
    author = ", ".join(authors) or "the author"
    candidates = _review_seats(session, council, registry, authors)
    if subject == "answer":
        # The lead supplied the substance a summarizer condensed, so it checks
        # that text only when nobody further from it is enabled.
        candidates.sort(key=lambda member: member.agent == lead_agent)
    if not candidates:
        # A single-model installation genuinely cannot check itself. Say so
        # rather than pretending a review happened.
        reason = ("every enabled model helped write it" if len(authors) > 1
                  else "no second model is enabled")
        session.review = {"verdict": "skipped", "reason": reason, "author": author}
        store.log_event(session.session_id, "review_skipped",
                        {"reason": reason, "author": author})
        return
    prompt = rounds.deliverable_review_prompt(session, files, author)
    # A transient upstream failure on ONE seat must not silently drop the check
    # when four other models are enabled and idle. Live: glm returned a truncated
    # HTTP payload and the whole review vanished. Try the next eligible seat.
    verdict, findings = "", []
    reviewer = None
    failures: list[str] = []
    for candidate in candidates[:config.REVIEW_SEAT_ATTEMPTS]:
        try:
            reply = _agent_call(session, registry, store, candidate, prompt,
                                timeout_s=config.REVIEW_TIMEOUT or None)
            verdict, findings = rounds.parse_review(reply.content)
            if verdict:
                reviewer = candidate
                break
            # A reply with no verdict checked nothing: ask the next seat.
            failures.append(f"{candidate.agent}: gave no verdict")
            store.log_event(session.session_id, "review_seat_failed",
                            {"reviewer": candidate.agent, "reason": "gave no verdict"})
        except (AgentError, AgentInputRequired) as e:
            failures.append(f"{candidate.agent}: {str(e)[:120]}")
            store.log_event(session.session_id, "review_seat_failed",
                            {"reviewer": candidate.agent, "reason": str(e)[:200]})
        except BudgetExceeded as e:
            failures.append(f"{candidate.agent}: {str(e)[:120]}")
            break
    if reviewer is None:
        session.review = {"verdict": "skipped", "author": author,
                          "reason": "; ".join(failures)[:400] or "no reviewer answered"}
        store.log_event(session.session_id, "review_skipped",
                        {"reason": "; ".join(failures)[:300]})
        return
    session.review = {"verdict": verdict, "reviewer": reviewer.agent,
                      "author": author, "findings": findings, "subject": subject,
                      "files": [name for name, _ in files]}
    store.log_event(session.session_id, "deliverable_reviewed", session.review)
    if verdict != "fail":
        return
    # Escalate to a DIFFERENT seat rather than trusting or retrying this one.
    session.review["confirmed"] = _confirm_review_failure(
        session, registry, store, candidates, reviewer, prompt)
    for finding in findings or ["the independent reviewer rejected the deliverable"]:
        note = f"independent review ({reviewer.agent}): {finding}"
        if note not in session.unresolved:
            session.unresolved.append(note)


def _confirm_review_failure(
    session: Session, registry: AgentRegistry, store: LogStore,
    candidates: list[CouncilMember], reviewer: CouncilMember, prompt: str,
) -> bool:
    """Does a second, independent seat agree the deliverable should be refused?

    Only a confirmed FAIL blocks delivery. A single seat is allowed to be wrong
    — and demonstrably is — so a lone FAIL degrades to the old advisory
    treatment instead of destroying a good run. With no second seat available
    the first verdict stands, because the alternative is to ignore the only
    check that ran.
    """
    if not config.REVIEW_CONFIRM:
        return True
    others = [c for c in candidates if c.agent != reviewer.agent]
    if not others:
        return True
    for candidate in others[:config.REVIEW_SEAT_ATTEMPTS]:
        try:
            reply = _agent_call(session, registry, store, candidate, prompt,
                                timeout_s=config.REVIEW_TIMEOUT or None)
        except (AgentError, AgentInputRequired) as e:
            store.log_event(session.session_id, "review_seat_failed",
                            {"reviewer": candidate.agent, "reason": str(e)[:200]})
            continue
        except BudgetExceeded:
            break
        verdict, findings = rounds.parse_review(reply.content)
        if not verdict:
            store.log_event(session.session_id, "review_seat_failed",
                            {"reviewer": candidate.agent, "reason": "gave no verdict"})
            continue
        agreed = verdict == "fail"
        session.review["confirmer"] = candidate.agent
        session.review["confirmer_verdict"] = verdict
        if agreed:
            for finding in findings or []:
                note = f"independent review ({candidate.agent}): {finding}"
                if note not in session.unresolved:
                    session.unresolved.append(note)
        store.log_event(session.session_id, "review_failure_confirmation",
                        {"confirmer": candidate.agent, "verdict": verdict, "agreed": agreed})
        return agreed
    # Nobody else answered; the one verdict that exists is the one we have.
    return True


def _frontier_seats(session: Session) -> tuple[str, ...]:
    """Frontier-class seats for THIS session.

    Resolved from the enabled roster at submit time and frozen on the session,
    so a settings change mid-run cannot move the goalposts. Sessions persisted
    before the field existed fall back to the configured names and therefore
    resume exactly as they originally ran.
    """
    return tuple(session.frontier_author_seats or config.FRONTIER_AUTHOR_SEATS)


def _build_outputs(action: ProposedAction) -> list[str]:
    """The files an executed build declared and actually produced."""
    try:
        return list(json.loads(action.args.get("produced_paths") or "[]"))
    except (json.JSONDecodeError, TypeError):
        return []


def _produced_deliverable_formats(session: Session) -> set[str]:
    """Binary deliverable formats this run actually BUILT.

    Only the outputs of an executed BUILD count. They never appear as write_file
    actions, and the executor confirmed and hashed them, so they are the one
    form of proof a binary format can have here.
    """
    produced: set[str] = set()
    for action in session.proposed_actions:
        if action.role == Role.panelist or action.status != "executed":
            continue
        # Only a BUILD can produce a binary format. A seat emits text, so a
        # hand-typed file merely NAMED .pdf/.docx is prose wearing an extension
        # — yet it used to satisfy this gate outright. Satisfying the gate made
        # the deliverable look present, which suppressed the BUILD requirement,
        # so the real generator was never run and its crash never surfaced.
        if action.kind != "build_artifact":
            continue
        for name in _build_outputs(action):
            fmt = binary_format_of(name)
            if fmt:
                produced.add(fmt)
    return produced


def _ensure_deliverable_promotes(session: Session, store: LogStore) -> None:
    """Safety net: a BUILT deliverable gets a promote proposal even if the seat
    emitted none. Without it a run could approve the build, produce the PDF, and
    still hand the user only the generator script that happened to carry a
    PROMOTE line. Still human-gated — this proposes; nothing lands without the
    approval, and the destination question is asked as usual."""
    if session.delivery_mode == "final_batch":
        return
    wanted = set(getattr(session.classification, "deliverable_formats", None) or [])
    if not wanted:
        return
    already = {a.filename for a in session.proposed_actions
               if a.kind == "promote" and a.filename}
    missing: list[ProposedAction] = []
    seen: set[str] = set()
    for action in session.proposed_actions:
        if (action.kind != "build_artifact" or action.status != "executed"
                or action.role == Role.panelist):
            continue
        for produced in _build_outputs(action):
            name = Path(produced).name
            if binary_format_of(name) not in wanted or name in already or name in seen:
                continue
            seen.add(name)
            missing.append(ProposedAction(
                session_id=session.session_id, kind="promote",
                role=Role.implementer, filename=name, args={"filename": name}))
    if missing:
        _append_proposals(session, store, missing)
        store.log_event(session.session_id, "deliverable_promote_autofilled",
                        {"files": [a.filename for a in missing]})


def _missing_deliverable_formats(session: Session) -> list[str]:
    """Formats the task NAMED as its deliverable that no produced file matches.

    ARTIFACT carries text by definition, so the only way a run lands a PDF, a
    .docx or a .zip is an approved BUILD. Authoring the generator is half the
    job. Without this check the gate only ever asked 'was a file written?' — a
    49KB reportlab script answered yes, passed verification, and was reported
    high-confidence as the finished cookbook while no PDF existed anywhere.
    """
    classification = session.classification
    wanted = list(getattr(classification, "deliverable_formats", None) or [])
    if not wanted:
        return []
    produced = _produced_deliverable_formats(session)
    return [fmt for fmt in wanted if fmt not in produced]


def _has_executed_file_mutation(session: Session) -> bool:
    """Return true only for a real non-panel write/edit/delivery action.

    A build counts: the executor confirmed every file it declared and hashed
    them, which is the same standard of proof as an authored artifact — and for
    a binary deliverable it is the ONLY way to meet it."""
    return any(
        action.role != Role.panelist
        and action.kind in {"write_file", "edit_file", "promote", "build_artifact"}
        and action.status == "executed"
        and bool(action.result_path)
        for action in session.proposed_actions
    )


_REVISION_WINDOW_EXPORT_RE = re.compile(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=", re.MULTILINE)
_REVISION_CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)\b")
_REVISION_EXTENDS_RE = re.compile(
    r"\b([A-Za-z_$][\w$]*)\s+extends\s+([A-Za-z_$][\w$]*)\b")
_REVISION_REGISTER_RE = re.compile(
    r"ArcadePortal\.register\(\s*['\"](?P<id>[^'\"]+)['\"]\s*,\s*"
    r"['\"](?P<title>[^'\"]+)['\"]\s*,\s*(?P<klass>[A-Za-z_$][\w$]*)\s*\)")


def _revision_public_contract(source: str) -> list[str]:
    """Stable surface a surgical revision must retain, not a whole-file diff."""
    exports = [f"window:{name}" for name in _REVISION_WINDOW_EXPORT_RE.findall(source or "")]
    classes = [f"class:{name}" for name in _REVISION_CLASS_RE.findall(source or "")]
    return list(dict.fromkeys(exports + classes))


def _revision_assertions(session: Session, source: str) -> list[str]:
    """Derive small behavior-facing checks from the task and current portal."""
    assertions: list[str] = []
    task = _execution_task(session)
    for sub, base in _REVISION_EXTENDS_RE.findall(task):
        if sub not in {"Game", "class"}:
            assertions.append(f"extends:{sub}:{base}")
            # If an existing Placeholder registration has the same game title,
            # require its replacement to point at the requested concrete class.
            wanted = re.sub(r"[^a-z0-9]", "", sub.lower())
            for reg in _REVISION_REGISTER_RE.finditer(source or ""):
                title = re.sub(r"[^a-z0-9]", "", reg.group("title").lower())
                if title == wanted and reg.group("klass") == "PlaceholderGame":
                    assertions.append(f"registry:{reg.group('id')}:{sub}")
    return list(dict.fromkeys(assertions))


def _revision_source_for(session: Session, data_dir, name: str) -> Optional[Path]:
    """Find the pre-edit source without accidentally selecting this session's copy.

    A corrective follow-up runs in its own sandbox, so a recorded "sandbox"
    source space belongs to the PARENT run, not to this one.  Resolving it here
    would hand back the very file being rewritten: the first pass reports the
    base as missing, the repair then writes it, and every later pass compares
    the repair's own output against the parent's hash and refuses to overwrite
    "externally changed" bytes.  That loop can never be won, so the parent's
    sandbox is consulted and this session's own sandbox is never a base.
    """
    own_sandbox = executor.artifacts_dir(Path(data_dir), session.session_id)

    def _usable(candidate: Path) -> bool:
        if not candidate.is_file():
            return False
        try:
            return candidate.resolve().parent != own_sandbox.resolve()
        except OSError:
            return True

    preferred = (session.revision_source_spaces or {}).get(name)
    if preferred:
        try:
            if preferred == "delivery" and session.delivery_root:
                candidate = executor.resolve_in_workspace(
                    Path(session.delivery_root), name
                )
            elif preferred == "sandbox" and session.parent_session_id:
                candidate = executor.resolve_in_workspace(
                    executor.artifacts_dir(Path(data_dir), session.parent_session_id), name
                )
            else:
                candidate = executor.resolve_space(
                    session, Path(data_dir), preferred, name
                )
            if _usable(candidate):
                return candidate
        except (ExecutionError, OSError):
            pass
    if session.parent_session_id:
        try:
            candidate = executor.resolve_in_workspace(
                executor.artifacts_dir(Path(data_dir), session.parent_session_id), name)
            if _usable(candidate):
                return candidate
        except (ExecutionError, OSError):
            pass
    for root in (session.workspace_root, session.delivery_root, session.established_root):
        if not root:
            continue
        try:
            candidate = executor.resolve_in_workspace(Path(root), name)
        except ExecutionError:
            continue
        if _usable(candidate):
            return candidate
    return None


def _prepare_in_place_revision(session: Session, store: LogStore) -> bool:
    """Seed exact existing targets into sandbox and capture their public contract.

    ``EDIT`` is only reliable if it works against the actual current bytes.  The
    old path showed the model a truncated overview, then demanded a full rewrite
    of a 44 KB file.  This copies the real source once and lets every edit apply
    against that copy.
    """
    targets = _revision_targets(session)
    if not targets:
        return True
    sandbox = executor.artifacts_dir(store.data_dir, session.session_id)
    for name in targets:
        source = _revision_source_for(session, store.data_dir, name)
        if source is None:
            session.unresolved.append(f"revision target is missing from the project: {name}")
            return False
        try:
            body = source.read_bytes()
        except OSError as e:
            session.unresolved.append(f"could not read revision target {name}: {e}")
            return False
        actual = hashlib.sha256(body).hexdigest()
        expected = session.revision_base_hashes.get(name)
        if expected and actual != expected:
            session.unresolved.append(
                f"revision base changed before authoring: {name}; refusing to overwrite a newer file")
            return False
        try:
            destination = executor.resolve_in_workspace(sandbox, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(body)
            text = body.decode("utf-8", errors="replace")
        except (OSError, ExecutionError) as e:
            session.unresolved.append(f"could not seed revision target {name}: {e}")
            return False
        session.revision_base_hashes[name] = actual
        session.revision_api_contract[name] = _revision_public_contract(text)
        session.revision_assertions[name] = _revision_assertions(session, text)
    session.revision_targets = targets
    store.log_event(session.session_id, "revision_seeded",
                    {"targets": targets, "bytes": [
                        executor.resolve_in_workspace(sandbox, name).stat().st_size for name in targets
                    ]})
    store.save_session(session)
    return True


def _revision_source_context(session: Session, store: LogStore) -> str:
    """Exact source for the primary author, bounded only at a generous ceiling."""
    sandbox = executor.artifacts_dir(store.data_dir, session.session_id)
    chunks: list[str] = []
    for name in _revision_targets(session):
        try:
            path = executor.resolve_in_workspace(sandbox, name)
            body = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ExecutionError):
            continue
        if len(body) > config.REVISION_SOURCE_MAX_CHARS:
            head = body[: config.REVISION_SOURCE_MAX_CHARS // 2]
            tail = body[-config.REVISION_SOURCE_MAX_CHARS // 2:]
            body = head + "\n\n/* SOURCE OMITTED IN THE MIDDLE — use SKILL: read_file for exact bytes */\n\n" + tail
        chunks.append(f"===== {name} =====\n{body}")
    return "\n\n".join(chunks)


# README / manifests give the app's self-description; source files give how it
# ACTUALLY works. The council needs BOTH or it produces README-grade advice.
_OVERVIEW_DOC_FILES = (
    "README.md", "README", "readme.md", "README.txt", "package.json", "go.mod",
    "pyproject.toml", "requirements.txt", "Cargo.toml", "wails.json", "CLAUDE.md",
)
# Entry points worth always reading if present (the app's "spine").
_OVERVIEW_ENTRY_FILES = (
    "main.go", "app.go", "main.py", "app.py", "cmd/main.go", "src/main.py",
    "src/index.ts", "src/index.js", "src/App.svelte", "src/App.tsx", "index.js",
)
_OVERVIEW_CODE_EXTS = {
    ".go", ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".java", ".rb", ".php",
    ".c", ".cpp", ".cs", ".svelte", ".vue", ".kt", ".swift", ".html", ".htm",
}
_OVERVIEW_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    ".mypy_cache", ".pytest_cache", "dist", "build", ".idea", ".vscode", ".next",
    "target", "vendor", "third_party", "testdata", "tests", "test", "__tests__",
}
# Files that define a CONTRACT/interface — usually small, so the largest-file
# heuristic misses them (missing registry.py is why the council "recommended" a
# Protocol that already exists). Always pulled in.
_OVERVIEW_CONTRACT_HINTS = (
    "registry", "protocol", "interface", "factory", "abc", "schema",
)
# Other architecturally CENTRAL files worth surfacing.
_OVERVIEW_CORE_HINTS = (
    "config", "settings", "models", "types", "router", "service", "app", "main",
    "core", "engine", "client", "api", "store", "database",
)


def _portfolio_evidence_overview(root: Path) -> str:
    """Guarantee bounded first-party evidence for every top-level project.

    A generic tree cap is appropriate for one repository but not for a folder
    containing many apps. One early virtualenv previously consumed the whole
    inventory, after which the author guessed verdicts for unseen projects.
    This index names concrete README/manifest/entry-point paths for every app
    and includes small excerpts so none can disappear behind traversal order.
    """
    try:
        apps = sorted(
            (
                path for path in root.iterdir()
                if path.is_dir() and not path.is_symlink()
                and not skills.is_ignored_path((path.name,))
            ),
            key=lambda path: path.name.casefold(),
        )
    except OSError:
        return ""
    if not 4 <= len(apps) <= 100:
        return ""

    manifest_names = {
        "package.json", "pyproject.toml", "requirements.txt", "go.mod",
        "cargo.toml", "wails.json", "pom.xml", "build.gradle",
        "build.gradle.kts", "composer.json",
    }
    entry_paths = tuple(dict.fromkeys(_OVERVIEW_ENTRY_FILES + (
        "main.ts", "main.js", "index.ts", "index.html", "src/main.ts",
        "src/main.js", "src/app.py", "cmd/app/main.go",
    )))
    index_lines: list[str] = []
    excerpt_blocks: list[str] = []
    for app in apps:
        try:
            direct = sorted(
                (path for path in app.iterdir() if path.is_file()),
                key=lambda path: path.name.casefold(),
            )
        except OSError:
            direct = []
        readme = next(
            (path for path in direct if path.name.casefold().startswith("readme")),
            None,
        )
        manifest = next(
            (path for path in direct if path.name.casefold() in manifest_names),
            None,
        )
        entry = next(
            (candidate for name in entry_paths
             if (candidate := app / name).is_file()),
            None,
        )
        if entry is None:
            entry = next(
                (path for path in direct
                 if path.suffix.casefold() in _OVERVIEW_CODE_EXTS),
                None,
            )
        selected = list(dict.fromkeys(
            path for path in (readme, manifest, entry) if path is not None
        ))
        relative = [path.relative_to(root).as_posix() for path in selected]
        index_lines.append(
            f"- {app.name}: "
            + (", ".join(relative) if relative else "NO SHALLOW EVIDENCE; list this folder")
        )
        snippets: list[str] = []
        for path in selected[:3]:
            try:
                body = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            compact = " ".join(body[:1200].split())[:360]
            if compact:
                snippets.append(
                    f"{path.relative_to(root).as_posix()}: {compact}"
                )
        excerpt_blocks.append(
            f"APP {app.name}\n" + (
                "\n".join(snippets) if snippets else
                "No readable shallow evidence was found; inspect this folder explicitly."
            )
        )
    return (
        "MULTI-PROJECT EVIDENCE MAP (all top-level folders):\n"
        "A verdict or ranking is forbidden until it is grounded in files from "
        "that app. Read the listed README/manifest and entry point when present; "
        "if evidence is absent or insufficient, use SKILL: list_dir <app> and "
        "SKILL: read_file <path>. Never infer purpose or quality from a folder "
        "name, and never call an app inspected merely because it appears here.\n"
        + "\n".join(index_lines)
        + "\n\nBOUNDED FIRST-PARTY EXCERPTS:\n"
        + "\n\n".join(excerpt_blocks)
    )[:config.PORTFOLIO_OVERVIEW_MAX_CHARS]


def _read_established(session: Session, data_dir, name: str) -> str:
    try:
        return skills.HANDLERS["read_file"](
            session,
            ProposedAction(session_id=session.session_id, kind="read_file",
                           role=Role.researcher, args={"filename": name, "target": "established"}),
            Path(data_dir))
    except Exception:  # noqa: BLE001 — absent/unreadable: skip
        return ""


# Declarations that define a file's CONTRACT: classes, functions, prototype
# methods, registration calls, exported bindings. Extracted from the WHOLE body
# whenever the overview's head excerpt truncates a file, so seats bind to the
# real API instead of burning SKILL chains rediscovering it (live: the overview
# cut a 37KB shell.html off right at the engine namespace and every seat's
# first act was re-reading the file to find ARCADE.register / the Game class).
_API_DECL_RE = re.compile(
    r"^[ \t]*(?:export\s+(?:default\s+)?)?"
    r"(?:public\s+|private\s+|protected\s+|static\s+)*(?:async\s+)?(?:"
    r"class\s+\w+[^\r\n{]*"
    r"|(?:def|function)\s+[\w$]+\s*\([^\r\n]*"
    r"|[\w$][\w$.]*\.prototype\.[\w$]+\s*=[^\r\n]*"
    r"|(?:const|let|var)\s+[\w$]+\s*=\s*(?:async\s*)?(?:function\b|\()[^\r\n]*"
    r"|(?:this|[\w$][\w$.]*)\.[\w$]+\s*=\s*(?:async\s*)?function[^\r\n]*"
    r"|[\w$][\w$.]*\.register\s*[=(][^\r\n]*"
    r")",
    re.MULTILINE,
)


def _api_surface(body: str) -> str:
    """One line per declaration found in the WHOLE body, deduped, bounded.
    Returns '' when there's too little to be a real surface (the head excerpt
    already covers a file that small)."""
    lines: list[str] = []
    seen: set[str] = set()
    for m in _API_DECL_RE.finditer(body or ""):
        line = " ".join(m.group(0).split())
        if line not in seen:
            seen.add(line)
            lines.append(line)
    if len(lines) < 3:
        return ""
    return "\n".join(lines)[:config.OVERVIEW_API_SURFACE_MAX_CHARS]


_SOURCE_DIGEST_MAX_CHARS = 8000
_HEADING_LINE = re.compile(r"^(?P<marks>#{1,6})\s+(?P<title>.+?)\s*$", re.MULTILINE)
_SPREAD_HEADING = re.compile(r"\b(?:spread|page)\s*(?:#\s*)?\d+\b", re.IGNORECASE)
_LEADING_ARTIFACT_HEADER = re.compile(
    r"^\s*(?:\*\*)?ARTIFACT(?:\*\*)?\s*:\s*[^\r\n]+(?:\r?\n|$)",
    re.IGNORECASE,
)


def _task_named_paths(session: Session) -> list[Path]:
    """Established files whose NAME appears in the task text — the source(s) the
    task explicitly told the council to read ("read Benny's Splash.txt and match
    its style"). A file's STEM alone is deliberately NOT enough: a task names its
    *deliverable* by title without an extension ("Benny's First Car Ride"), and a
    prior copy of that sitting in the source folder is NOT authorized source — the
    name-with-extension test keeps the real source in and the prior answer out."""
    if not session.established_root:
        return []
    root = Path(session.established_root)
    if not root.is_dir():
        return []
    task_text = session.task.text or ""
    out: list[Path] = []
    for p in skills.iter_visible_files(root):
        rel = p.relative_to(root)
        if (skills.is_ignored_path(rel.parts)
                or any(part.casefold() in _OVERVIEW_SKIP_DIRS for part in rel.parts)):
            continue
        if p.is_file() and p.name and p.name in task_text:
            out.append(p)
    return out


def _source_digest(session: Session) -> str:
    """A compact 'here is the source the output must match' block for the blind
    judges / chair / finisher — who otherwise never see it. The panel AUTHORS get
    the source in the round-0 overview, but scoring/chair/finish run with only the
    candidate bodies, so 'matched-set' fidelity was literally unjudgeable (a
    plain-prose candidate that dropped the source's whole illustrated-spread format
    won a 'match the first book exactly' task). Empty when no source was named."""
    named = _task_named_paths(session)
    if not named:
        return ""
    root = Path(session.established_root)
    parts: list[str] = []
    matched = bool(session.classification and session.classification.match_source)
    limit = config.MATCHED_SOURCE_MAX_CHARS if matched else _SOURCE_DIGEST_MAX_CHARS
    for p in named[:2]:
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"----- SOURCE: {p.relative_to(root).as_posix()} -----\n"
                         f"{body[:limit]}")
    contract = _matched_source_contract(session)
    if contract:
        parts.append(contract)
    return "\n\n".join(parts)


def _normalize_heading(title: str) -> str:
    """Canonicalize presentation-only Markdown around a source heading."""
    text = re.sub(r"[*`_]+", "", title or "")
    return re.sub(r"\s+", " ", text).strip().upper()


def _heading_signature(text: str) -> list[tuple[int, str]]:
    """A title-agnostic structure signature for a matched prose source."""
    out: list[tuple[int, str]] = []
    for match in _HEADING_LINE.finditer(text or ""):
        level = len(match.group("marks"))
        title = _normalize_heading(match.group("title"))
        if level == 1:
            kind = "TITLE"  # A sequel title should differ while its shape matches.
        elif _SPREAD_HEADING.search(title):
            kind = "SPREAD"
        else:
            kind = title
        out.append((level, kind))
    return out


def _source_signature(session: Session) -> tuple[str, list[tuple[int, str]]]:
    """Return the first task-named source and its heading structure."""
    if not (session.classification and session.classification.match_source):
        return "", []
    for path in _task_named_paths(session):
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        signature = _heading_signature(body)
        if signature:
            return path.name, signature
    return "", []


def _matched_source_contract(session: Session) -> str:
    """A compact hard format contract placed beside a matched source."""
    source_name, signature = _source_signature(session)
    if not signature:
        return ""
    labels = " -> ".join(f"h{level} {kind}" for level, kind in signature)
    return (
        "MATCHED-SOURCE FORMAT CONTRACT (hard delivery requirement):\n"
        f"Source: {source_name}\n"
        f"Heading/spread sequence: {labels}\n"
        "The sequel may change TITLE text, but must preserve this complete heading "
        "and spread structure."
    )


def _matched_source_structure_failures(session: Session, output: str) -> list[str]:
    """Return hard failures when a requested matched set loses source format."""
    source_name, expected = _source_signature(session)
    if not expected:
        return []
    actual = _heading_signature(output)
    if actual == expected:
        return []
    expected_spreads = sum(kind == "SPREAD" for _, kind in expected)
    actual_spreads = sum(kind == "SPREAD" for _, kind in actual)
    return [
        f"does not preserve the matched-source structure from {source_name} "
        f"(expected {len(expected)} headings/{expected_spreads} spreads; found "
        f"{len(actual)} headings/{actual_spreads} spreads)"
    ]


def _established_overview(session: Session, data_dir) -> str:
    """Proactively read the established folder so EVERY agent starts with concrete
    content — NOT just the README/manifests (which yield generic advice) but the
    ACTUAL SOURCE: entry points plus the largest code files (the core logic). The
    council shouldn't depend on a flaky agent remembering to request a SKILL just
    to see the code it was asked to examine. Bounded; read-only."""
    if not session.established_root:
        return ""
    root = Path(session.established_root)
    if not root.is_dir():
        return ""
    parts: list[str] = []
    portfolio = _portfolio_evidence_overview(root)
    if portfolio:
        parts.append(portfolio)

    # 1. directory tree
    try:
        listing = skills.HANDLERS["list_dir"](
            session,
            ProposedAction(session_id=session.session_id, kind="list_dir",
                           role=Role.researcher, args={"path": ".", "target": "established"}),
            Path(data_dir))
        if listing:
            parts.append("Directory tree:\n" + listing[:config.OVERVIEW_TREE_MAX_CHARS])
    except Exception:  # noqa: BLE001
        pass

    # 2. README + manifests (the app's self-description) — trimmed
    docs = 0
    for name in _OVERVIEW_DOC_FILES:
        if docs >= 3:
            break
        body = _read_established(session, data_dir, name)
        if body and body.strip():
            parts.append(f"--- {name} ---\n{body[:1100]}")
            docs += 1

    # 2b. SOURCE FILES THE TASK NAMED — read them regardless of extension. The
    # code-extension filter in section 3 SKIPS a .txt/.md the task explicitly told
    # the council to read ("read Benny's Splash.txt and match its style"), so
    # seats invented the canon (the owner's name, the voice) instead of matching
    # it. Any established file whose name appears in the task text is source
    # material and is read here, prose or code, near the front of the overview.
    named = _task_named_paths(session)
    for p in named[:3]:
        limit = (config.MATCHED_SOURCE_MAX_CHARS
                 if session.classification and session.classification.match_source
                 else _SOURCE_DIGEST_MAX_CHARS)
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"--- {p.relative_to(root).as_posix()} "
                         f"(source the task named — read in full) ---\n{body[:limit]}")
            if len(body) > limit:
                surface = _api_surface(body)
                if surface:
                    parts.append(
                        f"--- {p.relative_to(root).as_posix()} (API SURFACE — the file "
                        "above was truncated; these are ALL its declarations, extracted "
                        "from the whole file. Bind to these exact signatures instead of "
                        f"re-reading it) ---\n{surface}")

    # 3. ACTUAL SOURCE — entry points + architecturally CENTRAL files (registry/
    # protocol/config/models/…) + the largest code files, excluding tests/vendored.
    # Central files are often small (an interface/Protocol) so the largest-file
    # heuristic alone misses them — which made the council "recommend" things that
    # already exist. Shows HOW the app works.
    picked: list[Path] = []
    for name in _OVERVIEW_ENTRY_FILES:
        p = (root / name)
        if p.is_file():
            picked.append(p)
    candidates: list[tuple[int, Path]] = []
    for p in skills.iter_visible_files(root):
        rel = p.relative_to(root)
        if (skills.is_ignored_path(rel.parts)
                or any(part.casefold() in _OVERVIEW_SKIP_DIRS for part in rel.parts)):
            continue
        if p in named:  # already read in full as task-named source
            continue
        if not p.is_file() or p.suffix.lower() not in _OVERVIEW_CODE_EXTS:
            continue
        low = p.name.lower()
        if "test" in low or ".min." in low or low.endswith(".d.ts"):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > 250_000:  # skip generated/bundled
            continue
        candidates.append((size, p))
    cap = 8
    # First, CONTRACT/interface files (registry/protocol/factory/…) — usually
    # small, so the largest-file heuristic misses them; missing them is exactly
    # why the council "recommended" a Protocol that already exists. Then a couple
    # of central-by-name files, then FILL THE REST with the largest (core logic).
    by_size = sorted(candidates, key=lambda t: t[0], reverse=True)
    contracts = [p for _, p in by_size
                 if any(h in p.stem.lower() for h in _OVERVIEW_CONTRACT_HINTS)]
    central = [p for _, p in by_size
               if any(h in p.stem.lower() for h in _OVERVIEW_CORE_HINTS)]
    for p in contracts[:2] + central[:2]:
        if p not in picked:
            picked.append(p)
    for _, p in by_size:
        if len(picked) >= cap:
            break
        if p not in picked:
            picked.append(p)
    for p in picked[:cap]:
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"--- {p.relative_to(root).as_posix()} (source, head) ---\n{body[:1500]}")
            if len(body) > 1500:
                surface = _api_surface(body)
                if surface:
                    parts.append(f"--- {p.relative_to(root).as_posix()} (API surface — "
                                 f"declarations from the whole file) ---\n{surface}")

    if not parts:
        return ""
    # The "HOW TO RECOMMEND" directive is for ANALYSIS tasks (research/question)
    # whose deliverable is advice. For a task that PRODUCES output — a story to
    # write, a file to build — it is wrong-altitude noise that reframes "write
    # Benny's next story" as "recommend improvements", so omit it there.
    cls = session.classification
    directive = "" if (cls and cls.produces_output) else (
        "\n\nHOW TO RECOMMEND:\n"
        "1. FIRST infer WHAT THIS APP IS and its constraints from its README/docs "
        "and code — e.g. a LOCAL single-user tool vs a production multi-user "
        "service. Recommendations MUST fit that. Do NOT propose production/scale/"
        "multi-user hardening (auth/JWT, rate-limiting, async ORM + connection "
        "pooling, Docker, OpenTelemetry/Prometheus, field encryption, 'concurrency "
        "under load') for a LOCAL single-user app — that is wrong-altitude advice.\n"
        "2. Do NOT recommend adding something that ALREADY EXISTS in the code shown "
        "(e.g. an adapter Protocol, a backend, tests) — check first; if it exists, "
        "suggest improving it, not introducing it.\n"
        "3. GROUND each recommendation in specific code — name the file/function/"
        "feature. Avoid generic best-practice filler ('add docs/tests/observability') "
        "unless the code visibly lacks it and you point to where.\n"
        "4. Prefer concrete, app-specific improvements a developer could start today."
    )
    overview = ("ESTABLISHED FOLDER (real content the coordinator read for you from "
            f"{session.established_root} — analyze THIS, not assumptions):\n"
            + "\n\n".join(parts))
    # Matched-source files are individually bounded above. Do not silently cut
    # their endings again with the generic project-overview cap.
    if cls and cls.match_source:
        return overview + directive
    limit = (
        config.PORTFOLIO_OVERVIEW_MAX_CHARS
        if portfolio else config.OVERVIEW_MAX_CHARS
    )
    return overview[:limit] + directive


def _conversation_overview(session: Session) -> str:
    """For a CONTINUED conversation: the prior turns plus the human's latest
    response, so the council builds on the discussion and engages with what the
    human said instead of re-stating its earlier conclusion. Empty on turn one."""
    turns = session.turns or []
    if not turns:
        return ""
    prior = turns[:-1]
    latest = turns[-1]
    parts: list[str] = []
    if prior:
        hist = "\n\n".join(
            f"{'YOU (human)' if t.get('role') == 'user' else 'COUNCIL'}: {str(t.get('text',''))[:1400]}"
            for t in prior)
        parts.append("CONVERSATION SO FAR:\n" + hist)
    if latest.get("role") == "user":
        parts.append(
            "THE HUMAN'S LATEST RESPONSE — address THIS directly. Engage with their "
            "point (agree, push back with evidence, or refine); do NOT just repeat your "
            f"previous conclusion:\n{latest.get('text','')}")
    return "\n\n".join(parts)


# session_id -> why the proactive web lookup failed, so the end of the run can
# explain the gap instead of leaving it to be inferred from an empty trail.
_WEB_FAILURES: dict[str, str] = {}
_WEB_SKILLS = ("web_search", "public_web_search", "web_fetch")


# "Source" alone is usually source CODE: a live read-only review of local apps
# ("read enough of the source to explain what the app does") was stopped as
# unsourced research because a web lookup found no citations. Only the
# citation sense counts: sources that are cited, listed, external, credible...
_CITED_SOURCES = (
    r"(?:cite|cited|citing|with|include|including|list|listing|provide|add|"
    r"reputable|credible|primary|secondary|external|online|web|published|"
    r"authoritative|academic|reliable|trusted)\s+(?:the\s+|your\s+|its\s+|their\s+)?"
    r"sources|sources?\s+(?:cited|for\s+(?:each|every|all)|and\s+citations)|"
    r"source-backed"
)


def _requires_retrieved_research(session: Session) -> bool:
    text = _execution_task(session).lower()
    return bool(re.search(
        r"\b(?:research(?:ed|ing)?|cite|citations?|verify online|"
        r"look up|web research|current information|" + _CITED_SOURCES + r")\b",
        text,
    ))


def _requires_auditable_research(session: Session) -> bool:
    text = _execution_task(session).lower()
    return bool(re.search(
        r"\b(?:research\s+heavily|cite|citations?|documented research|"
        + _CITED_SOURCES + r")\b", text,
    ))


def _has_usable_retrieved_research(session: Session) -> bool:
    if session.research_mode != "retrieved":
        return False
    if not _requires_auditable_research(session):
        return True
    return any(
        item.get("mode") == "retrieved" and item.get("sources")
        for item in session.research_provenance
    )


def _research_provenance_note(session: Session, store: LogStore) -> None:
    """Say so when a task that asked for research did none.

    A model answering from memory and a model answering from sources are not
    the same claim, and only one of them is what "research heavily the works of
    Auguste Escoffier" asks for. Every run to date performed ZERO web lookups
    while producing content presented as researched -- the capability is
    enabled and allowed to every role, but it is Google Search grounding via
    the Gemini SDK and there was no key, so it was inert and silent.

    Unverified recall is a legitimate result. Passing it off as research is not.
    """
    cls = session.classification
    if not cls:
        return
    wanted = _requires_retrieved_research(session) or (
        bool(cls.needs_facts) and cls.task_type != TaskType.code)
    if not wanted:
        return
    # Repair/release sessions legitimately inherit a hash-bound retrieved
    # corpus from the goal. They need not pay for the same web call again, and
    # the absence of a current-session tool event does not erase provenance.
    if _has_usable_retrieved_research(session):
        session.research_mode = "retrieved"
        return
    reason = _WEB_FAILURES.pop(session.session_id, "")
    if not config.WEB_ENABLED:
        # An operator who switched web access off already knows. This note is
        # for the SILENT gap -- a capability that is enabled, permitted, and
        # inert -- not for a choice somebody made deliberately.
        return
    if "api key" in reason.lower() or "gemini" in reason.lower():
        why = ("no Gemini API key is configured — web_search is Google Search "
               "grounding through that SDK, so it cannot run (Settings → API keys)")
    elif reason:
        why = f"the web lookup failed: {reason[:160]}"
    else:
        why = "no seat requested a web lookup"
    note = (f"this task asked for research but NO web lookup was performed ({why}); "
            f"the content is the models' own recall and is unverified against sources")
    session.research_mode = (
        "capability_gap" if reason or not config.WEB_ENABLED else "recall_only"
    )
    session.research_provenance.append({
        "mode": session.research_mode, "reason": why, "recorded_at": utcnow(),
    })
    session.unresolved.append(note)
    store.log_event(session.session_id, "research_unsourced",
                    {"reason": why, "tools_called": list(session.tools_called or [])})


def _web_overview(session: Session, data_dir: Path) -> str:
    """Proactively look up current info ONCE up front for fact-needing tasks with
    no local source — so the council has REAL web data even if the researcher
    seat fails or no agent thinks to call web_search. (Having internet access
    available is not the same as using it; this uses it.) Best-effort; bounded."""
    cls = session.classification
    if not config.WEB_ENABLED:
        if _requires_retrieved_research(session):
            session.research_mode = "capability_gap"
            _WEB_FAILURES[session.session_id] = "web research is disabled"
        return ""
    if not (cls and cls.needs_facts):
        return ""
    if _has_usable_retrieved_research(session):
        cached = next(
            (str(item.get("evidence") or "")
             for item in reversed(session.research_provenance)
             if item.get("mode") == "retrieved" and item.get("evidence")),
            "",
        )
        if cached:
            return (
                "VERIFIED RESEARCH REUSED FROM THE GOAL CHECKPOINT:\n" + cached
            )
    # A from-scratch build (code/greenfield) doesn't need up-front web research —
    # skip the slow web call; the lead can still request web_search if it needs it.
    if cls.task_type == TaskType.code:
        return ""
    # An attached document is the source. A paid search is added only when the
    # task asks for one, and the document's own text is never the query.
    if session.attachments and not _requires_retrieved_research(session):
        return ""
    query = (session.task.text or "").split(_ATTACHMENTS_MARKER, 1)[0]
    from . import usage, web
    result = ""
    lookup_error: Optional[Exception] = None
    attempts = 1 + config.WEB_SEARCH_TRANSPORT_RETRIES
    for attempt in range(attempts):
        try:
            with usage.for_run(session.session_id):
                result = web.web_search(query, data_dir=data_dir)
            lookup_error = None
            break
        except Exception as e:  # noqa: BLE001 — classified below
            lookup_error = e
            message = str(e).lower()
            transient = any(marker in message for marker in (
                "connection", "timed out", "timeout", "getaddrinfo",
                "temporarily unavailable", "10053", "10054",
            ))
            if not transient or attempt + 1 >= attempts:
                break
    primary_error = str(lookup_error) if lookup_error is not None else ""
    if lookup_error is not None:
        try:
            result = web.public_web_search(query)
            lookup_error = None
            if "public_web_search" not in session.tools_called:
                session.tools_called.append("public_web_search")
            store_note = {
                "mode": "provider_failover",
                "from": "gemini_google_search",
                "to": "bing_rss",
                "reason": primary_error[:300],
                "recorded_at": utcnow(),
            }
            session.research_provenance.append(store_note)
        except Exception as fallback_error:  # noqa: BLE001 - both errors retained
            lookup_error = RuntimeError(
                f"primary web provider failed ({primary_error}); "
                f"fallback provider failed ({fallback_error})"
            )
    if lookup_error is not None:
        # Best-effort must still be VISIBLE. This swallowed every failure, so a
        # run asked to "research heavily" performed zero lookups, said nothing,
        # and shipped a hundred recipes recalled from model memory. The most
        # common cause is no Gemini API key: web_search is Google Search
        # grounding through that SDK, so with no key the capability is present,
        # permitted to every seat, and inert.
        _WEB_FAILURES[session.session_id] = str(lookup_error)
        session.research_mode = "capability_gap"
        session.research_provenance.append({
            "mode": "capability_gap", "reason": str(lookup_error)[:300],
            "attempts": attempt + 1,
            "recorded_at": utcnow(),
        })
        return ""
    if not result or not result.strip():
        session.research_mode = "capability_gap"
        _WEB_FAILURES[session.session_id] = "web lookup returned no usable evidence"
        return ""
    session.research_mode = "retrieved"
    if "web_search" not in session.tools_called:
        session.tools_called.append("web_search")
    urls = list(dict.fromkeys(
        item.rstrip(".,;:")
        for item in re.findall(r"https?://[^\s)>\]]+", result)
    ))
    if _requires_auditable_research(session) and not urls:
        reason = "web lookup returned no source citations"
        session.research_mode = "capability_gap"
        _WEB_FAILURES[session.session_id] = reason
        session.research_provenance.append({
            "mode": "capability_gap", "reason": reason,
            "recorded_at": utcnow(),
        })
        return ""
    session.research_provenance.append({
        "mode": "retrieved", "query": query[:500],
        "sources": urls[:40], "evidence": result[:config.WEB_SEARCH_MAX_CHARS],
        "recorded_at": utcnow(),
    })
    return ("WEB RESEARCH (current information the coordinator looked up on the live "
            "web for this task — trust and use it; you may request more with "
            "'SKILL: web_search <query>' / 'SKILL: web_fetch <url>'):\n" + result)


# An agent pulls a no-approval capability mid-round with a plain-text line
# 'SKILL: <name> <arg>' (bullets, bold, and :—–- separators tolerated — the
# same envelope-surviving style as ARTIFACT:/DISAGREEMENT:).
_SKILL_REQUEST_MARKER = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*)?SKILL(?:\*\*)?\s*[:—–-]\s*(?:\*\*)?\s*(\w+)\s+(.+?)\s*(?:\*\*)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _unquote_path_arg(arg: str) -> str:
    """Drop one matching pair of quotes or backticks around a path argument.

    Models quote names with spaces the way a shell would: a live app review
    asked for `list_dir "Gemini Thumbnail Gen"` and `read_file 'Kids4/README.md'`
    dozens of times, the quotes were taken as part of the name, and the reports
    came back incomplete ("I couldn't read the folders directly")."""
    arg = (arg or "").strip()
    if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in "'\"`":
        return arg[1:-1].strip()
    return arg


# The lead pulls in a talent with a plain-text line 'CONSULT: <talent> - <q>' or
# 'DELEGATE: <talent> - <subtask>' (bullets/bold tolerated, : - or — separators).
_DELEGATION_MARKER = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*)?(?P<kind>CONSULT|DELEGATE)(?:\*\*)?\s*[:—–-]\s*"
    r"(?:\*\*)?(?P<talent>[a-z_]+)(?:\*\*)?\s*[—–:-]\s*"
    r"(?P<reason>.+?)\s*(?:\*\*)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def _parse_role(raw: str) -> Optional[Role]:
    key = (raw or "").strip().lower().replace("-", "_")
    for role in Role:
        if role.value == key:
            return role
    return None


def _delegation_decision(role: Optional[Role]) -> tuple[bool, str]:
    """A talent is grantable iff it's one of the advertised specialist roles."""
    if role is None:
        return False, "unknown talent"
    if role not in config.TALENTS:
        return False, f"'{role.value}' is not an available talent"
    return True, "granted"


def _repeat_delivery_refusal(session: Session, role: Role, kind: str) -> str:
    """Refuse a SECOND production grant to a talent that already delivered.

    ``budgets.max_delegations`` bounds fan-out per SCAN, so across rounds a lead
    could re-commission work it already had. Live: deepseek was paid twice to
    research the same recipes and twice to author the same generator, because
    each round's scan started from a fresh budget.

    Only DELEGATE (production) is refused, and only when that role already put
    files into the council space — a talent whose first grant produced nothing
    is genuinely worth retrying. CONSULT stays free: advice is cheap, does not
    author, and is how the lead should be asking follow-up questions anyway.
    Returns '' when the grant may proceed.
    """
    if kind != "delegate":
        return ""
    delivered = list((session.delegation_ledger or {}).get(role.value) or [])
    if not delivered:
        return ""
    return (
        f"already delivered: {role.value} authored {', '.join(delivered)} earlier "
        "in this run and they are captured in the council space. Integrate that "
        "work, or CONSULT this talent for a specific follow-up question — do not "
        "re-commission it."
    )


_DELEGATION_FALLBACK_ROLES: dict[Role, tuple[Role, ...]] = {
    Role.code_generator: (Role.implementer, Role.architect, Role.lead),
    Role.implementer: (Role.code_generator, Role.lead, Role.architect),
    Role.fact_validator: (Role.critic, Role.red_team, Role.researcher),
    Role.critic: (Role.fact_validator, Role.red_team, Role.architect),
    Role.researcher: (
        Role.knowledge_retriever,
        Role.fact_validator,
        Role.lead,
    ),
    Role.architect: (Role.code_generator, Role.critic, Role.lead),
}


def _distinct_delegation_fallback(
    council: Council,
    role: Role,
    failed_agent: str,
) -> Optional[CouncilMember]:
    """Pick a configured, distinct seat before repeating a failed call."""
    ranked: list[CouncilMember] = []
    for wanted in _DELEGATION_FALLBACK_ROLES.get(role, ()):
        member = council.get(wanted)
        if member is not None:
            ranked.append(member)
    ranked.extend(council.members)
    seen: set[str] = set()
    for member in ranked:
        agent = (member.agent or "").strip()
        if (
            not agent
            or agent in {"system", failed_agent}
            or agent in seen
        ):
            continue
        seen.add(agent)
        member.active = True
        return CouncilMember(
            role=role,
            agent=agent,
            active=True,
        )
    return None


def delegate_prompt(session: Session, role: Role, kind: str, reason: str,
                    *, by: str = "lead", may_subconsult: bool = False,
                    extra: str = "") -> str:
    produces = bool(session.classification and session.classification.produces_output)
    lines = [
        f"Task: {_execution_task(session)}",
        # The no-native-tools context is NOT optional here: an agentic CLI seat
        # (codex) told to "author a file" without it tries to CREATE the file
        # with its own tools inside its read-only sandbox and dies (live:
        # 'delegation to code_generator failed: codex CLI exited 1 …
        # sandbox: read-only'). The panel prompt always carries this; the
        # delegate prompt must too — the reply TEXT is the deliverable.
        rounds._GOVERNANCE_CONTEXT,
        f"The {by} has assigned you ({role.value}) a piece of this task.",
        f"Assignment: {reason}",
        role_instruction(role),
    ]
    if kind == "delegate":
        lines.append(
            "You are the specialist DOING this piece — produce it yourself, "
            "complete and ready to integrate, not advice about how someone else "
            "might do it.")
        if produces:
            lines.append(rounds.DELEGATE_FILE_CONTRACT)
    else:
        lines.append(
            "Answer ONLY that request — concise, concrete, task-relevant. Do not "
            "produce final deliverables or restate the whole task.")
    if may_subconsult:
        others = ", ".join(r.value for r in config.TALENTS if r != role)
        lines.append(
            "If — and ONLY if — exactly one other specialist would materially sharpen "
            "your answer, you MAY pull in ONE with a single line "
            "'CONSULT: <talent> - <specific question>' (do not convene a panel; "
            f"usually just answer). Talents: {others}.")
    if extra:
        lines.append(extra)
    lines.append(rounds.RESULT_CONTRACT)
    lines.append(f"Context so far:\n{_recent_context(session, limit=5)}")
    return "\n".join(lines)


def _resolve_one_delegation(
    session: Session, council: Council, requester: CouncilMember, m: "re.Match",
    call: AgentCall, store: LogStore, depth: int, can_subconsult: bool,
    context_extra: str = "",
) -> str:
    """Resolve ONE CONSULT:/DELEGATE: grant and return its folded result string.
    Runs on a worker thread when siblings fan out, so every mutation of shared
    session state is done under _SESSION_LOCK; the agent call and any deeper
    recursion happen OUTSIDE the lock so real work overlaps."""
    sid = session.session_id
    kind = m.group("kind").lower()
    role = _parse_role(m.group("talent"))
    reason = " ".join(m.group("reason").strip().split())
    with _SESSION_LOCK:
        store.log_event(sid, "delegation_requested",
                        {"kind": kind, "to": role.value if role else m.group("talent"),
                         "reason": reason, "depth": depth, "by": requester.role.value})
    ok, why = _delegation_decision(role)
    if ok and role == requester.role:
        ok, why = False, "a seat cannot consult itself"  # no trivial self-loop
    if ok and role is not None:
        with _SESSION_LOCK:
            repeat = _repeat_delivery_refusal(session, role, kind)
        if repeat:
            ok, why = False, repeat
    if not ok or role is None:
        with _SESSION_LOCK:
            store.log_event(sid, "delegation_denied",
                            {"to": m.group("talent"), "reason": reason,
                             "decision": why, "depth": depth})
        return f"{kind.upper()} {m.group('talent')}: unavailable - {why}"
    with _SESSION_LOCK:
        helper = council.get(role)
        if helper is None:
            helper = CouncilMember(role=role, agent=(config.ROLE_AGENTS.get(role) or requester.agent))
            council.members.append(helper)
        helper.active = True
        store.log_event(sid, "delegation_granted",
                        {"to": role.value, "agent": helper.agent, "kind": kind,
                         "reason": reason, "depth": depth})
        store.save_session(session)  # the talent's roster chip appears the moment it's recruited
    try:
        # Move immediately to one distinct configured model after a failure.
        # Repeating the exact same timed-out call before trying another capable
        # seat was both slow and less likely to recover.
        def _ask(member: CouncilMember) -> Contribution:
            return call(member, delegate_prompt(
                session, role, kind, reason,
                by=requester.role.value, may_subconsult=can_subconsult,
                extra=context_extra))

        try:
            answer = _ask(helper)
        except AgentError as first:
            fallback = _distinct_delegation_fallback(
                council, role, helper.agent
            )
            if fallback is not None:
                with _SESSION_LOCK:
                    store.log_event(sid, "delegation_reseated",
                                    {"role": role.value, "from": helper.agent,
                                     "to": fallback.agent,
                                     "error": str(first)[:200]})
                helper = fallback
                answer = _ask(helper)
            else:
                with _SESSION_LOCK:
                    store.log_event(sid, "delegation_retry",
                                    {"to": role.value, "agent": helper.agent,
                                     "error": str(first)[:200],
                                     "reason": "no distinct fallback"})
                answer = _ask(helper)
        # ORCHESTRATOR model: a DELEGATED talent produces its piece of the
        # deliverable itself. Its ARTIFACT/EDIT/RUNTESTS blocks become real
        # proposals HERE, stamped with the talent's role — the folded summary
        # below is capped at DELEGATION_RESULT_MAX_CHARS, a pipe that would
        # truncate a whole file to nothing. PROMOTE is deliberately NOT
        # captured from a talent: delivery stays the lead's decision (and the
        # human's gate). CONSULT stays pure advice — no capture.
        captured: list[ProposedAction] = []
        if kind == "delegate":
            captured = [a for a in _parse_proposals(sid, answer.content, role=role,
                                                    author=answer.agent)
                        if a.kind in ("write_file", "edit_file", "run_tests")]
            if captured:
                with _SESSION_LOCK:
                    _append_proposals(session, store, captured)
                    # Record the delivery so a later round cannot re-commission
                    # the same talent for work it already handed back.
                    ledger = session.delegation_ledger.setdefault(role.value, [])
                    for action in captured:
                        if action.filename and action.filename not in ledger:
                            ledger.append(action.filename)
                    store.log_event(sid, "delegate_artifacts_captured",
                                    {"talent": role.value, "agent": helper.agent,
                                     "files": [a.filename for a in captured]})
                    store.save_session(session)
        # Fold the reply back with the CONCLUSION intact: the RESULT: block is
        # kept whole and the preamble absorbs the truncation. A reply without
        # the block falls back to plain head-truncation. When files were
        # captured, fold their NAMES plus the talent's rationale — never the
        # file bodies (they are already real proposals; re-folding them would
        # both truncate and tempt the lead to re-emit them).
        cap = config.DELEGATION_RESULT_MAX_CHARS
        preamble, result_block = rounds.split_result_block(answer.content)
        if captured:
            first_block = min(m.start() for m in _BLOCK_START.finditer(answer.content))
            rationale = answer.content[:first_block].strip()
            names = ", ".join(a.filename for a in captured)
            piece = (f"[{role.value} authored directly into the council space: {names} — "
                     "already captured as real files; do NOT re-emit their contents. "
                     "Review them and emit PROMOTE lines for what should ship.]\n"
                     f"{rationale}\n\n{result_block}")[:cap]
        elif result_block:
            result_block = result_block[:cap]  # a runaway block is still bounded
            head = preamble.strip()[: max(0, cap - len(result_block))].rstrip()
            piece = f"{head}\n\n{result_block}" if head else result_block
        else:
            piece = answer.content[:cap]
        # The sub-agent tier: let the consulted specialist itself consult one level
        # deeper. Its (already-capped) sub-results are folded in below the
        # specialist's own answer, so the requester sees the whole chain.
        if can_subconsult:
            sub = _run_delegations(
                session, council, helper, answer.content, call, store, depth + 1)
            if sub:
                piece += "\n\nSub-consultations this seat pulled in:\n" + "\n\n".join(sub)
        with _SESSION_LOCK:
            store.log_event(sid, "delegation_resolved",
                            {"to": role.value, "chars": len(piece), "depth": depth})
        return f"{kind.upper()} {role.value}@{helper.agent}:\n{piece}"
    except (AgentError, BudgetExceeded) as e:
        with _SESSION_LOCK:
            session.unresolved.append(f"delegation to {role.value} failed: {e}")
            store.log_event(sid, "delegation_failed",
                            {"to": role.value, "error": str(e), "depth": depth})
        return f"{kind.upper()} {role.value}: failed - {e}"


def _run_delegations(
    session: Session, council: Council, requester: CouncilMember, content: str,
    call: AgentCall, store: LogStore, depth: int,
    produce_call: Optional[AgentCall] = None,
) -> list[str]:
    """Resolve the CONSULT:/DELEGATE: lines in `content` (authored by `requester`),
    returning one folded result string per grant, in request order.

    Independent siblings (a seat emitting several CONSULT: lines at once) run
    CONCURRENTLY — each is a blocking CLI call, so this is the real wall-clock win.
    A single consult (the common case) skips the pool. Every consulted specialist's
    OWN answer is re-scanned one level deeper (up to budgets.max_delegation_depth,
    scaled by task complexity) — the primary lead → specialist → sub-agent
    hierarchy. Concurrency is bounded by the per-kind semaphores (CLI subprocess
    count / API request count) and the session agent-call budget; fan-out by
    budgets.max_delegations per scan.
    Per-level pools keep parents from waiting on children in the same pool, so
    nested fan-out can't deadlock."""
    reqs = list(_DELEGATION_MARKER.finditer(content))
    if not reqs:
        return []
    can_subconsult = depth < session.budgets.max_delegation_depth
    # Asking the SAME talent for the same kind of grant twice in one reply is
    # always waste — keep the first line and drop the duplicates before they
    # each cost a call. (The cross-round case is handled by the delivery ledger
    # in _repeat_delivery_refusal.)
    deduped: list = []
    seen_pairs: set[tuple[str, str]] = set()
    for m in reqs:
        role = _parse_role(m.group("talent"))
        key = (m.group("kind").lower(), role.value if role else m.group("talent").lower())
        if key in seen_pairs:
            store.log_event(session.session_id, "delegation_deduped",
                            {"kind": key[0], "to": key[1], "depth": depth})
            continue
        seen_pairs.add(key)
        deduped.append(m)
    # A session-wide backstop: max_delegations bounds ONE scan, so a lead that
    # keeps re-planning across rounds could otherwise fan out without limit.
    remaining = max(0, config.MAX_SESSION_DELEGATIONS - session.delegations_used)
    batch = deduped[: min(session.budgets.max_delegations, remaining)]
    if deduped and not batch:
        store.log_event(session.session_id, "delegation_budget_exhausted",
                        {"used": session.delegations_used,
                         "cap": config.MAX_SESSION_DELEGATIONS})
        return [f"CONSULT/DELEGATE: refused - this run has used its "
                f"{config.MAX_SESSION_DELEGATIONS} delegations; integrate what you "
                "already have and finish."]
    session.delegations_used += len(batch)
    # Two phases: DELEGATE lines (production) resolve FIRST, then CONSULT lines
    # (advice/review) with the delegates' freshly authored files folded into
    # their context — so "coder writes, critic reviews the actual file" works
    # within one scan. All-concurrent siblings made a review consult fire
    # before the thing it was meant to review existed (live: the critic
    # answered 'I am awaiting the artifact' — a wasted call).
    delegates = [m for m in batch if m.group("kind").upper() == "DELEGATE"]
    consults = [m for m in batch if m.group("kind").upper() == "CONSULT"]

    def resolve_batch(ms: list, extra: str, use_call: AgentCall) -> list[str]:
        if not ms:
            return []
        if len(ms) == 1:
            return [_resolve_one_delegation(session, council, requester, ms[0],
                                            use_call, store, depth, can_subconsult, extra)]
        workers = min(len(ms), _MAX_FANOUT_WORKERS)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="consult") as ex:
            futures = [ex.submit(_resolve_one_delegation, session, council, requester,
                                 m, use_call, store, depth, can_subconsult, extra)
                       for m in ms]
            return [f.result() for f in futures]  # order preserved → stable folded output

    n0 = len(session.proposed_actions)
    # PRODUCTION (delegate) calls author whole files — they need the lead-grade
    # timeout, not the quick-specialist one (live: the reseated coder was killed
    # at 240s four minutes into authoring a complete game).
    out = resolve_batch(delegates, "", produce_call or call)
    extra = ""
    if consults and len(session.proposed_actions) > n0:
        with _SESSION_LOCK:
            authored = [(a.filename, a.content) for a in session.proposed_actions[n0:]
                        if a.kind == "write_file" and (a.content or "").strip()]
        if authored:
            parts = [f"----- {fn} -----\n{body[:config.SKILL_RESULT_SANDBOX_MAX_CHARS]}"
                     for fn, body in authored]
            extra = ("\nFILES JUST AUTHORED by delegated talents this round — "
                     "review these ACTUAL contents, not a promise of them:\n"
                     + "\n\n".join(parts))
    return out + resolve_batch(consults, extra, call)


def _flush_delegate_writes(
    session: Session, governance: Governance, store: LogStore,
) -> list[str]:
    """Make a delegated talent's authored files REAL on disk at the delegation
    barrier — before the lead's follow-up call, not after the whole round loop.

    Captured ARTIFACT blocks used to sit at status 'proposed' until step 7b
    (_execute_actions, after every round has run). Inside the loop the lead
    reads through _resolve_skill_requests, which goes straight to the executor
    and only sees real bytes — so a lead that delegated, then asked to read
    what its talent had just written, got 'file not found in any space' and
    re-planned around content that existed only in the session record. Live
    failure: a research/PDF run spent its entire 30-minute wall budget and 12
    calls with six unwritten files (~100k chars of research, architecture, and
    a build pipeline) trapped as proposals, while the lead kept waiting for a
    manuscript that was never going to appear.

    Only FREE council-space writes/edits are flushed here. run_tests can need
    approval and promote crosses the user boundary; both stay for 7b, which
    owns pausing — this helper never transitions the session. Whatever runs
    here is left 'executed', which 7b skips, so the pass stays idempotent.
    """
    written: list[str] = []
    for action in list(session.proposed_actions):
        if action.status != "proposed" or action.kind not in ("write_file", "edit_file"):
            continue
        # The lead's own draft is collected and executed by 7b; panel drafts are
        # advisory. This barrier exists for the DELEGATED talents' output only.
        if action.role in (Role.lead, Role.implementer, Role.panelist):
            continue
        skill = get_skill(action.kind)
        # Never create an approval here: request_approval would append a pending
        # ApprovalRequest that 7b would then duplicate. Anything gated is left
        # untouched at 'proposed' for the pass that can actually pause.
        if skill is None or skill.requires_approval:
            continue
        governance.authorize_action(session, action)  # role check; free skill -> None
        if action.status == "denied":
            session.unresolved.append(f"action '{action.kind}' denied: {action.error}")
            continue
        try:
            store.log_event(
                session.session_id,
                "action_execution_started",
                {"action_id": action.action_id, "kind": action.kind,
                 "filename": action.filename},
            )
            result = executor.execute(session, action, store.data_dir)
        except ExecutionError as e:
            _record_action_execution_failure(session, action, e)
            session.unresolved.append(f"artifact '{action.filename}' failed: {e}")
            store.log_event(session.session_id, "action_failed",
                            {"action_id": action.action_id, "error": str(e)})
            continue
        action.status = "executed"
        action.result_path = result
        session.files_changed.append(result)
        session.tools_called.append(action.kind)
        written.append(action.filename)
        store.log_event(
            session.session_id, "action_executed",
            {"action_id": action.action_id, "kind": action.kind, "result": result[:500]},
        )
    if written:
        store.log_event(session.session_id, "delegate_artifacts_written", {"files": written})
        store.save_session(session)
    return written


def _resolve_delegations(
    session: Session, council: Council, lead: CouncilMember, prompt: str,
    contribution: Contribution, call: AgentCall, governance: Governance,
    store: LogStore, recall: Optional[AgentCall] = None,
) -> Contribution:
    """Handle the lead's CONSULT:/DELEGATE: lines (level 1), letting each consulted
    specialist itself consult ONE bounded level deeper (the sub-agent tier — see
    _run_delegations), then re-call the lead ONCE with the folded results. Bounded
    by budgets.max_delegations per scan, budgets.max_delegation_depth levels, and
    the agent-call budget."""
    results = _run_delegations(session, council, lead, contribution.content,
                               call, store, depth=1, produce_call=recall)
    if not results:
        return contribution
    # The talents' files become real BEFORE the lead is re-called, so the next
    # 'SKILL: read_file <that file>' resolves instead of sending the lead off to
    # re-plan around work it cannot see.
    _flush_delegate_writes(session, governance, store)
    followup = (
        f"{prompt}\n\nResults from the talents you pulled in (use these; finish the "
        "task now — do not request the same help again):\n" + "\n\n".join(results)
    )
    # the lead authors whole files in this follow-up — it needs ITS timeout,
    # not the quick-specialist one
    return (recall or call)(lead, followup)


def _is_analysis_task(session: Session) -> bool:
    cls = session.classification
    return bool(cls and cls.task_type in (TaskType.research, TaskType.question, TaskType.design))


def _skill_request_cap(session: Session) -> int:
    """Use one task-type-neutral context allowance for every council job."""
    return max(config.MAX_SKILL_REQUESTS_ANALYSIS,
               config.MAX_SKILL_REQUESTS_PER_TURN)


def _skill_result_cap(session: Session) -> int:
    """How much of each skill result is fed back. Analysis tasks get deeper
    reads — a 2000-char window on a large source file is a truncation the
    agent can't see, and it reasons wrongly from the fragment."""
    cls = session.classification
    if cls and cls.match_source:
        return config.MATCHED_SOURCE_MAX_CHARS
    return max(config.SKILL_RESULT_ANALYSIS_MAX_CHARS,
               config.SKILL_RESULT_MAX_CHARS)


def _reply_has_artifact(sid: str, content: str) -> bool:
    """Does this reply carry a COMPLETE file (an ARTIFACT/write block)? Used to
    preserve a seat's authored candidate across the skill-resolution chain."""
    return any(a.kind == "write_file"
               for a in _parse_proposals(sid, content or "", role=Role.panelist))


def _resolve_skill_requests(
    session: Session, member: CouncilMember, prompt: str, contribution: Contribution,
    call: AgentCall, governance: Governance, store: LogStore,
    recall: Optional[AgentCall] = None,
) -> Contribution:
    """If the agent requested no-approval skills (SKILL: <name> <arg>), run each
    through the permission kernel, execute the authorized ones, and re-call the
    agent with the results appended so it can use them. The re-called reply may
    itself open with NEW requests (read one file → the next read depends on
    what it said) — those are resolved too, chained, up to MAX_SKILL_CHAIN_TURNS
    re-calls, every result accumulated. A repeated request is never re-executed;
    a reply whose requests are ALL repeats stands as-is (the stub check judges
    what's left). Approval-gated skills (write_file) are NOT honored here —
    those go through the ARTIFACT proposal path. Returns the (possibly
    re-called) contribution.

    `recall` is the call used for the follow-ups; the LEAD must pass its own
    long-timeout call here — a read-then-write task authors whole files in the
    follow-up, and the generic 120s specialist timeout killed exactly that
    (live: 'modify the existing game' read index.html, then timed out
    regenerating it)."""
    sid = session.session_id
    results: list[str] = []
    seen: set[tuple[str, str]] = set()
    # A seat may AUTHOR its complete candidate in the same reply that requests a
    # read (or in an early chain step, then re-stub on the follow-up). Each
    # re-call below REPLACES `contribution`, so without this the authored ARTIFACT
    # is silently discarded and the seat is dropped as a stub — which is exactly
    # how reading-the-source-before-writing (the responsible behavior) lost two
    # complete story candidates. Remember the most recent artifact-bearing reply
    # and fall back to it whenever the final reply carries no file of its own.
    authored = contribution if _reply_has_artifact(sid, contribution.content) else None
    for _ in range(config.MAX_SKILL_CHAIN_TURNS):
        reqs = [(n.lower(), a.strip())
                for n, a in _SKILL_REQUEST_MARKER.findall(contribution.content)]
        fresh = [r for r in reqs if r not in seen]
        if not fresh:
            return authored or contribution
        for name, arg in fresh[: _skill_request_cap(session)]:
            seen.add((name, arg))
            # Panel seats resolve their skills on fan-out worker threads, so
            # every shared-state mutation here goes under _SESSION_LOCK (the
            # skill execution itself — file/web I/O — stays outside it).
            with _SESSION_LOCK:
                store.log_event(sid, "skill_requested",
                                {"skill": name, "role": member.role.value, "arg": arg})
            skill = get_skill(name)
            if skill is None:
                results.append(f"SKILL {name}: unknown skill")
                continue
            # Mid-deliberation SKILL: requests are for DISCOVERY only — reads and
            # web lookups. Writes/edits/tests/stage/promote carry structured
            # content and go through the draft's ARTIFACT/EDIT/RUNTESTS/PROMOTE
            # contracts.
            if skill.category not in ("read", "web"):
                results.append(
                    f"SKILL {name}: not available mid-deliberation (it changes state) — "
                    "produce it as an ARTIFACT/EDIT/PROMOTE block in your draft instead")
                continue
            # map the single positional arg to the skill's first declared input
            # (read_file→filename, search_project→query)
            arg_key = skill.inputs[0] if skill.inputs else "filename"
            if arg_key in ("filename", "path"):
                arg = _unquote_path_arg(arg)
            action = ProposedAction(session_id=sid, kind=name, args={arg_key: arg}, role=member.role)
            governance.authorize_action(session, action)  # no-approval skill → None; may deny on role
            with _SESSION_LOCK:
                session.proposed_actions.append(action)
            if action.status == "denied":
                results.append(f"SKILL {name}: denied — {action.error}")
                continue
            try:
                out = executor.execute(session, action, store.data_dir)
                action.status = "executed"
                with _SESSION_LOCK:
                    session.tools_called.append(name)
                    store.log_event(sid, "skill_resolved", {"skill": name, "arg": arg, "chars": len(out)})
                cap_chars = _skill_result_cap(session)
                if name == "read_file":
                    try:
                        in_sandbox = (executor.artifacts_dir(store.data_dir, sid)
                                      / _basename(arg)).is_file()
                    except OSError:
                        in_sandbox = False
                    if in_sandbox:
                        # a council-authored draft must be reviewable WHOLE —
                        # the 2k window starved the lead on its own drafts
                        cap_chars = config.SKILL_RESULT_SANDBOX_MAX_CHARS
                cut = (f"\n[CUT HERE: first {cap_chars:,} of {len(out):,} characters]"
                       if len(out) > cap_chars else "")
                results.append(f"SKILL {name} '{arg}' result:\n{out[:cap_chars]}{cut}")
            except ExecutionError as e:
                _record_action_execution_failure(session, action, e)
                with _SESSION_LOCK:
                    store.log_event(sid, "skill_failed", {"skill": name, "arg": arg, "error": str(e)})
                results.append(f"SKILL {name}: error — {e}")
        followup = (
            f"{prompt}\n\nSkill results (use these; do not request them again):\n"
            + "\n\n".join(results)
        )
        contribution = (recall or call)(member, followup)
        if _reply_has_artifact(sid, contribution.content):
            authored = contribution
    if _SKILL_REQUEST_MARKER.search(contribution.content or ""):
        # A bounded context chain must end in a final answer request, not leak a
        # dangling SKILL line into the caller's protocol parser. This is the
        # exact Gemini failure seen in collaboration reviews.
        final_prompt = (
            f"{prompt}\n\nAccumulated skill results:\n"
            + "\n\n".join(results)
            + "\n\nThe bounded context-gathering phase is now complete. Do not "
              "request another skill. Return the final response now using the "
              "exact response contract in the original assignment."
        )
        contribution = (recall or call)(member, final_prompt)
        if _SKILL_REQUEST_MARKER.search(contribution.content or ""):
            store.log_event(
                sid, "skill_chain_exhausted",
                {"agent": member.agent, "role": member.role.value,
                 "requests": len(seen)},
            )
    return authored or contribution


def _council_confidence(session: Session) -> str:
    """High confidence requires every scheduled council voice to stay available."""
    for item in session.unresolved:
        lower = item.lower()
        if (("dropped" in lower or "unavailable before run" in lower)
                and ("panel seat" in lower or "judge" in lower)):
            return "medium"
    return "high"


def _synthesis_final(session: Session) -> Optional[FinalAnswer]:
    """The lead's final synthesis as the FinalAnswer, when it can stand as one:
    substantial, not a stub, and declared DONE (a CONTINUE synthesis is
    explicitly unfinished — e.g. the human answered 'no' at the consent gate —
    so the summarizer aggregates instead). Confidence is high only when panel
    seats actually contributed to what the lead weighed."""
    synth = next((c for c in reversed(session.contributions) if c.role == Role.lead), None)
    if synth is None:
        return None
    decision, _ = rounds.parse_round_decision(synth.content)
    if decision != "DONE":
        return None
    text = rounds.strip_round_marker(synth.content)
    if len(text) < config.SYNTHESIS_FINAL_MIN_CHARS \
            or rounds.reply_is_stub(text, skills_resolved=True):
        return None
    had_panel = any(c.role == Role.panelist for c in session.contributions)
    return FinalAnswer(
        answer=text,
        confidence=_council_confidence(session) if had_panel else "medium",
        assumptions=[],
        risks_unresolved=list(session.unresolved),
        authors=[synth.agent],
    )


def _candidate_artifact_problem(session: Session, filename: str) -> str:
    """Return why a panel ARTIFACT name cannot be a deliverable candidate."""
    normalized = str(filename or "").strip().replace("\\", "/")
    allowed_contract_paths = _normalized_paths(session.required_files)
    if session.materialization_plan:
        allowed_contract_paths.extend(
            name for name in _normalized_paths(session.materialization_plan.producing_files)
            if name not in allowed_contract_paths
        )
    if (session.collaboration_mode == "build_team" and allowed_contract_paths
            and normalized not in allowed_contract_paths):
        return (
            "artifact path does not exactly match the package contract; expected one of: "
            + ", ".join(allowed_contract_paths)
        )
    base = _basename(filename)
    if not base or base in {".", ".."}:
        return "artifact did not name a file"
    if session.delivery_root and base.casefold() == Path(session.delivery_root).name.casefold():
        return "artifact named the delivery folder instead of a file"
    # When the package declares its outputs, THOSE are the contract. Scraping
    # the prose instead reads the package's INPUTS as if they were its output:
    # wp_5 must consume research/*.json to author Escoffier.pdf, so the regex
    # concluded the deliverable had to be .json and rejected the PDF three
    # times, failing the run before the BUILD that produces it could be asked
    # for. The heuristic stays only for tasks that never declared a filename.
    if allowed_contract_paths:
        expected_suffixes = {Path(p).suffix.lower() for p in allowed_contract_paths}
    else:
        task = _execution_task(session)
        named_suffixes = {Path(m.group(1)).suffix.lower() for m in _FILENAME_RE.finditer(task)}
        direct_suffixes = {f".{ext.lower()}" for ext in re.findall(
            r"(?<![\w.])\.([a-z0-9]{1,10})\b", task, re.IGNORECASE)}
        expected_suffixes = named_suffixes | direct_suffixes
    expected_suffixes = {s for s in expected_suffixes if s and s != "."}
    suffix = Path(base).suffix.lower()
    if expected_suffixes and suffix not in expected_suffixes:
        return f"artifact filename does not match requested extension(s): {', '.join(sorted(expected_suffixes))}"
    return ""


def _is_strict_best_of_n(session: Session) -> bool:
    return bool(
        session.execution_profile == "best_of_n"
        or (session.routing_decision or {}).get("selected_route") == "best_of_n"
    )


_LOCAL_CANDIDATE_LINK = re.compile(
    r"\]\(\s*<?((?:[A-Za-z]:[\\/]|/)[^>\r\n)]*)>?\s*\)",
    re.IGNORECASE,
)


def _linked_candidate_envelope(
    session: Session,
    member: CouncilMember,
    content: str,
    call_started_at: float,
    store: LogStore,
) -> str:
    """Recover one freshly tool-written candidate referenced by a model reply.

    Some Codex CLI versions use their filesystem tool despite the explicit
    ARTIFACT contract, then return a Markdown download link. Only a single,
    current-call file inside GangOf8's own sandbox is eligible. This never reads
    arbitrary workspace/user paths and never guesses among multiple outputs.
    """
    roots = [
        (config.SANDBOX_ROOT / "cli-neutral").resolve(),
        (config.SANDBOX_ROOT / session.session_id).resolve(),
    ]
    eligible: list[Path] = []
    for raw in dict.fromkeys(_LOCAL_CANDIDATE_LINK.findall(content or "")):
        try:
            path = Path(raw.strip().strip("\"'")).resolve(strict=True)
            stat = path.stat()
        except (OSError, ValueError):
            continue
        if not path.is_file():
            continue
        if not any(path == root or root in path.parents for root in roots):
            continue
        # Files that predate this call can be leftovers from a different run.
        if stat.st_mtime < call_started_at - 2:
            continue
        if stat.st_size <= 0 or stat.st_size > config.BEST_OF_N_LINKED_CANDIDATE_MAX_BYTES:
            continue
        if _candidate_artifact_problem(session, path.name):
            continue
        eligible.append(path)
    if len(eligible) != 1:
        return ""
    path = eligible[0]
    try:
        body = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    store.log_event(
        session.session_id,
        "candidate_file_recovered",
        {"agent": member.agent, "file": path.name, "chars": len(body)},
    )
    return f"ARTIFACT: {path.name}\n{body}\nEND_ARTIFACT"


def _refresh_candidate_author_metrics(session: Session) -> None:
    """Expose artifact acceptance separately from mere model-call success."""
    if not _is_strict_best_of_n(session):
        return
    actions = [
        action for action in session.proposed_actions
        if action.kind == "write_file"
        and action.role == Role.panelist
        and action.status == "executed"
        and (action.content or "").strip()
    ]
    accepted_agents = list(dict.fromkeys(
        (action.args or {}).get("package_author")
        or (action.filename.split("__", 1)[0] if "__" in action.filename else "")
        for action in actions
    ))
    accepted_agents = [agent for agent in accepted_agents if agent]
    expected_agents = list(dict.fromkeys(seat for seat in session.panel if seat))
    evaluated = bool((session.candidate_metrics or {}).get("runtime_evaluated"))
    session.candidate_metrics = {
        **(session.candidate_metrics or {}),
        "expected": len(expected_agents),
        "authored": len(actions),
        "accepted_agents": accepted_agents,
        "missing_authors": [
            agent for agent in expected_agents if agent not in accepted_agents
        ],
        "runtime_evaluated": evaluated,
        "runnable": (
            (session.candidate_metrics or {}).get("runnable") if evaluated else None
        ),
    }


def _capture_panel_artifacts(
    session: Session, member: CouncilMember, content: str,
    governance: Governance, store: LogStore,
) -> bool:
    """A panel seat that wrote a COMPLETE file gets it saved into the council
    sandbox IMMEDIATELY, namespaced to the seat (codex__index.html) so seven
    parallel takes can never clobber one another or the deliverable. These are
    advisory drafts the lead can read/compare (they appear in its readable
    list) — they never count as the delivery itself (_has_proposals excludes
    the panelist role), so materialization/salvage still guard the pipeline."""
    captured = False
    for a in _parse_proposals(session.session_id, content, role=Role.panelist,
                              author=member.agent):
        if a.kind in {"install_deps", "build_artifact"}:
            plan = session.materialization_plan
            if (session.collaboration_mode != "build_team" or not plan
                    or str(plan.mode.value) != "build"
                    or member.agent != session.work_package_owner):
                continue
            if a.kind == "build_artifact":
                declared = {item.strip().replace("\\", "/") for item in
                            str(a.args.get("produces") or "").split(",") if item.strip()}
                expected = {name.replace("\\", "/") for name in
                            (plan.build.outputs if plan.build else [])}
                if declared != expected:
                    store.log_event(
                        session.session_id, "panel_build_rejected",
                        {"agent": member.agent, "declared": sorted(declared),
                         "expected": sorted(expected)},
                    )
                    continue
            a.role = Role.implementer
            a.args["package_author"] = member.agent or ""
            with _SESSION_LOCK:
                duplicate = any(
                    existing.kind == a.kind and existing.args == a.args
                    for existing in session.proposed_actions
                )
                if not duplicate:
                    session.proposed_actions.append(a)
                    store.log_event(
                        session.session_id, "package_materialization_action_captured",
                        {"agent": member.agent, "kind": a.kind,
                         "command": a.args.get("command", ""),
                         "produces": a.args.get("produces", "")},
                    )
                    store.save_session(session)
            continue
        if a.kind != "write_file":
            continue  # edits/tests/promotes in a panel take are advice, not actions
        problem = _candidate_artifact_problem(session, a.filename)
        if problem:
            store.log_event(session.session_id, "panel_artifact_rejected",
                            {"agent": member.agent, "file": a.filename, "reason": problem})
            continue
        contract_filename = a.filename.replace("\\", "/")
        # Encode the structural path in the advisory filename so two files with
        # the same basename cannot clobber one another in the sandbox.
        namespaced_path = contract_filename.replace("/", "__")
        fn = f"{member.agent}__{namespaced_path}"
        a.filename = fn
        a.args["filename"] = fn
        # Preserve the exact contracted path before namespacing the sandbox
        # draft.  Basename-only adoption was ambiguous for e.g. two index.js
        # files in different folders and could not safely enforce assignments.
        a.args["contract_filename"] = contract_filename
        a.args["package_author"] = member.agent
        # Build-team owner drafts are an internal handoff, not an executable
        # namespaced artifact.  Capture their bytes for exact-path adoption and
        # avoid generating a fake God-mode scope denial for a scratch filename.
        if session.collaboration_mode == "build_team":
            a.status = "captured"
            path = None
            captured = True
        else:
            governance.authorize_action(session, a)
        if session.collaboration_mode != "build_team" and a.status != "denied":
            try:
                if (session.worker_lease
                        and not store.lease_is_current(session.session_id, session.worker_lease)):
                    raise SessionCancelled()
                path = executor.execute(session, a, store.data_dir)
                a.status = "executed"
            except ExecutionError as e:
                _record_action_execution_failure(session, a, e)
                path = None
        elif session.collaboration_mode != "build_team":
            path = None
        with _SESSION_LOCK:
            session.proposed_actions.append(a)
            if a.status == "executed":
                captured = True
                if path and path not in session.files_changed:
                    session.files_changed.append(path)
                store.log_event(session.session_id, "panel_artifact_saved",
                                {"agent": member.agent, "file": fn,
                                 "chars": len(a.content or "")})
            _refresh_candidate_author_metrics(session)
            store.save_session(session)
    return captured


def _panel_one(
    session: Session, member: CouncilMember, prompt: str,
    call: AgentCall, governance: Governance, store: LogStore,
    timeout_s: Optional[int] = None,
) -> Optional[Contribution]:
    """One panel seat's contribution, fan-out-safe. Ordinary failures are
    dropped for the round; frontier implementation failures are re-called as the
    same author and later enforced as a hard quorum. A panel seat asking the human a
    question is also treated as a drop — pausing mid-fan-out with sibling
    threads in flight is not sound; only the lead's calls may pause the run.
    Panel seats have the same discovery skills as the lead (chained SKILL:
    resolution) and their complete files are saved to the sandbox, namespaced
    per seat."""
    dropped_contribution = None
    budget_failure = False
    operator_stopped = False
    call_started_at = time.time()
    requires_candidate = bool(
        _is_strict_best_of_n(session)
        and session.classification
        and session.classification.produces_output
    )
    try:
        # authoring a whole candidate needs headroom; pass the timeout only when set
        # so plain 2-arg callers keep working
        c = call(member, prompt, timeout_s) if timeout_s is not None else call(member, prompt)
        # Preserve the authoring timeout across read/list/search follow-ups.  The
        # old chain silently fell back to the ordinary 320-second CLI timeout
        # after Claude requested source, dropping a healthy owner mid-package.
        def recall(m: CouncilMember, p: str) -> Contribution:
            return call(m, p, timeout_s) if timeout_s is not None else call(m, p)
        if (session.assembly_mode == assembly.HTML_INLINE
                and _SKILL_REQUEST_MARKER.search(c.content or "")):
            # Assembly dependencies are already accepted and manifest-bound.
            # Feeding them through read_file would reintroduce the serial,
            # truncated byte-copy loop this path exists to eliminate.
            reason = "assembly template requested dependency reads instead of emitting compact glue"
            dropped_contribution = c
            store.log_event(
                session.session_id, "assembly_skill_request_rejected",
                {"agent": member.agent, "reason": reason},
            )
        else:
            c = _resolve_skill_requests(
                session, member, prompt, c, call, governance, store, recall=recall)
        if requires_candidate and not _reply_has_artifact(session.session_id, c.content):
            recovered = _linked_candidate_envelope(
                session, member, c.content, call_started_at, store
            )
            if recovered:
                # Contribution is the same object already held by the session;
                # append the governed envelope so provenance remains intact.
                c.content = f"{c.content.rstrip()}\n\n{recovered}"
        # A stub take (tool-call debris / announced-but-not-done work) would
        # only pollute the synthesis and later context windows — drop the seat
        # for this round AND remove its debris from the transcript (the
        # panel_seat_dropped event + unresolved note keep the audit trail). No
        # retry below when this is a required frontier implementation author.
        if dropped_contribution is None and rounds.reply_is_stub(c.content, skills_resolved=True):
            reason = "stub reply (announced or attempted the work instead of doing it)"
            dropped_contribution = c
        elif dropped_contribution is None:
            captured = _capture_panel_artifacts(
                session, member, c.content, governance, store
            )
            if requires_candidate and not captured:
                reason = (
                    "completed response did not yield one usable ARTIFACT candidate"
                )
                dropped_contribution = c
                with _SESSION_LOCK:
                    _refresh_candidate_author_metrics(session)
                    store.log_event(
                        session.session_id,
                        "candidate_response_rejected",
                        {
                            "agent": member.agent,
                            "round": session.current_round,
                            "reason": reason,
                        },
                    )
                    store.save_session(session)
            else:
                with _SESSION_LOCK:
                    session.package_call_failures.pop(member.agent, None)
                return c
    except AgentInputRequired:
        reason = "asked for user input"
    except BudgetExceeded as e:
        budget_failure = True
        reason = str(e)
    except AgentCallStopped as e:
        operator_stopped = True
        reason = str(e) or "stopped by operator"
    except AgentError as e:
        reason = str(e)
    candidate_author = bool(requires_candidate and dropped_contribution is not None)
    frontier_author = bool(
        not requires_candidate
        and session.collaboration_mode != "build_team"
        and
        session.assembly_mode != assembly.HTML_INLINE
        and
        timeout_s is not None and member.agent in _frontier_seats(session)
    )
    recovery_ledger = (
        session.candidate_author_recoveries
        if candidate_author else session.frontier_author_recoveries
    )
    recovery_limit = (
        config.BEST_OF_N_CANDIDATE_RECOVERY_ATTEMPTS
        if candidate_author else config.FRONTIER_AUTHOR_RECOVERY_ATTEMPTS
    )
    recovery_event = (
        "candidate_author_recovery_started"
        if candidate_author else "frontier_author_recovery_started"
    )
    recoveries = recovery_ledger.get(member.agent, 0)
    if ((candidate_author or frontier_author) and not budget_failure
            and not operator_stopped
            and recoveries < recovery_limit):
        with _SESSION_LOCK:
            if dropped_contribution is not None and dropped_contribution in session.contributions:
                session.contributions.remove(dropped_contribution)
            recovery_ledger[member.agent] = recoveries + 1
            store.log_event(
                session.session_id, recovery_event,
                {"agent": member.agent, "round": session.current_round,
                 "attempt": recoveries + 2, "reason": reason[:300]},
            )
            store.save_session(session)
        recovery_prompt = (
            prompt
            + "\n\nRECOVERY: your previous implementation attempt did not complete. "
              "You remain the owner. Produce the complete required ARTIFACT block(s) "
              "now; do not return a plan, status note, or judge commentary."
        )
        return _panel_one(
            session, member, recovery_prompt, call, governance, store, timeout_s)
    with _SESSION_LOCK:
        if dropped_contribution is not None and dropped_contribution in session.contributions:
            session.contributions.remove(dropped_contribution)
        disposition = "stopped by operator" if operator_stopped else "dropped"
        session.unresolved.append(
            f"panel seat '{member.agent}' {disposition} this round: {reason}"
        )
        if session.collaboration_mode == "build_team":
            session.package_call_failures[member.agent] = reason[:300]
        store.log_event(
                        session.session_id,
                        "panel_seat_stopped" if operator_stopped else "panel_seat_dropped",
                        {"agent": member.agent, "round": session.current_round,
                         "error": reason[:300]})
    return None


def _fan_out(session: Session, items: list, fn, thread_name: str,
             max_workers: Optional[int] = None) -> list:
    """Run fn(item) concurrently for every item, cancel-aware, results in
    submission order. A plain shutdown(wait=True)/f.result() blocks until the
    SLOWEST worker returns — and API seats are HTTP calls that cancel can't
    hard-kill the way it kills a CLI subprocess — so poll the cancel flag: the
    moment the human cancels, stop waiting, abandon the in-flight workers
    (their threads finish on their own timeouts) and raise. A single item skips
    the pool. Worker exceptions (incl. SessionCancelled) re-raise on collect."""
    if len(items) == 1:
        return [fn(items[0])]
    ex = ThreadPoolExecutor(max_workers=min(len(items), max_workers or _MAX_FANOUT_WORKERS),
                            thread_name_prefix=thread_name)
    try:
        futures = [ex.submit(fn, it) for it in items]
        pending = set(futures)
        while pending:
            if cancellation.is_requested(session.session_id):
                raise SessionCancelled()
            _done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
        return [f.result() for f in futures]
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _pause_for_consent(
    session: Session,
    manager: SessionManager,
    store: LogStore,
    reason: str = "",
) -> bool:
    """The automatic rotation's one checkpoint: after a block of rounds without
    DONE, ask the human whether the council should keep going."""
    n = len(session.rounds)
    block = config.ROUNDS_PER_CONSENT
    if session.approval_policy == ApprovalPolicy.god_mode:
        session.consent_extra_rounds += block
        store.log_event(
            session.session_id,
            "round_consent_auto_resolved",
            {"resolved_by": "god_mode", "round": session.current_round,
             "additional_rounds": block, "reason": reason},
        )
        store.save_session(session)
        return False
    req = InputRequest(
        session_id=session.session_id, agent="system", role=Role.coordinator,
        round=session.current_round, purpose="continue_rounds", resume_token="",
        question=(
            f"{reason + chr(10) if reason else ''}"
            f"The council has deliberated {n} rounds without declaring the task done.\n"
            f"Round summaries:\n{rounds.round_summaries(session)}\n"
            f"Continue for another {block} rounds? Reply 'yes', a number of extra "
            "rounds, or 'no' to compose the final answer from the work so far."
        ),
    )
    session.input_requests.append(req)
    session.stop_reason = "waiting for go-ahead on more rounds"
    store.log_event(session.session_id, "input_requested", req.model_dump())
    manager.transition(session, SessionStatus.awaiting_input)
    return True


def _pause_for_integration_decision(
    session: Session, manager: SessionManager, store: LogStore, proposal: IntegrationProposal,
) -> bool:
    """Let the human choose an optional, validated merge over the vote winner."""
    session.integration_proposal = proposal
    if session.approval_policy == ApprovalPolicy.god_mode:
        proposal.status = "kept_winner"
        store.log_event(
            session.session_id, "integration_decision_auto_resolved",
            {"resolved_by": "god_mode", "decision": "keep_winner"},
        )
        store.save_session(session)
        return False
    req = InputRequest(
        session_id=session.session_id, agent="system", role=Role.coordinator,
        round=session.current_round, purpose="integration_decision", resume_token="",
        question=(
            "The council found complementary strengths worth integrating after the "
            f"blind vote. The voted winner{f' — {proposal.winner_agent}' if proposal.winner_agent else ''} "
            "remains the default. Choose 'use integration' to replace it with the "
            "validated merged candidate, or 'keep winner' to deliver the vote "
            "winner unchanged.\n\n"
            f"Rationale: {proposal.rationale}\nSources: {', '.join(proposal.source_candidates) or 'council review'}"
        ),
    )
    session.input_requests.append(req)
    session.compose_now = True
    session.stop_reason = "waiting for human choice on council integration"
    store.log_event(session.session_id, "input_requested", req.model_dump())
    manager.transition(session, SessionStatus.awaiting_input)
    return True


def _revision_patch_summary(actions: list[ProposedAction]) -> str:
    """Compact, auditable diff context for the one bounded reviewer call."""
    parts: list[str] = []
    for action in actions:
        if action.kind != "edit_file":
            continue
        old = action.args.get("old", "")
        new = action.args.get("new", "")
        parts.append(
            f"EDIT: {action.filename}\n<<<<<<< OLD\n{old}\n=======\n{new}\n>>>>>>> NEW")
    return "\n\n".join(parts)[:16000]


def _run_in_place_revision(
    session: Session, manager: SessionManager, council: Council, lead: CouncilMember,
    call: AgentCall, lead_call: AgentCall, governance: Governance, store: LogStore,
) -> bool:
    """Author one grounded patch, review it once, then re-enter normal gates.

    Returns True only when a governed action paused the session.  This path is
    intentionally absent from best-of-N: editing an existing file is a change
    request, not a contest to reconstruct an entire application several times.
    """
    if not _prepare_in_place_revision(session, store):
        raise AgentError("could not prepare the in-place revision target")
    targets = _revision_targets(session)
    if not targets:
        return False
    sid = session.session_id
    owner = next(
        (m for m in council.members if m.role == Role.panelist and m.active
         and m.agent == session.work_package_owner), None)
    author = owner or lead
    if not session.rounds:
        spec = RoundSpec(
            round=0,
            goal="single-author in-place patch, then bounded review",
            agents=[Role.lead, Role.fact_validator],
            stop_condition="patch applies and verification passes",
            output_requirement="surgical EDIT blocks only",
        )
        session.rounds.append(spec)
        session.current_round = 0
        store.log_event(sid, "revision_patch_started", {"targets": targets})

    source_context = _revision_source_context(session, store)
    prompt = rounds.revision_patch_prompt(session, targets, source_context)
    authored = lead_call(author, prompt)
    authored = _resolve_skill_requests(session, author, prompt, authored, call, governance, store,
                                       recall=lead_call)
    actions = [a for a in _parse_proposals(sid, authored.content, author=authored.agent)
               if a.kind == "edit_file" and a.filename.replace("\\", "/") in targets]
    if not actions:
        raise AgentError("revision author supplied no surgical EDIT for the declared target")
    _append_proposals(session, store, actions)
    if _execute_actions(session, manager, governance, store, promotes=False):
        return True

    assertions = list(dict.fromkeys(
        item for target in targets for item in session.revision_assertions.get(target, [])))
    reviewer = next(
        (
            candidate
            for candidate in (
                council.get(Role.fact_validator),
                council.get(Role.critic),
                council.get(Role.red_team),
            )
            if candidate is not None
            and candidate.active
            and candidate.agent
            and candidate.agent != author.agent
        ),
        None,
    )
    review_failures: list[str] = []
    if reviewer:
        review_prompt = rounds.revision_review_prompt(
            session, targets, _revision_patch_summary(actions), assertions)
        try:
            review = call(reviewer, review_prompt)
            review_failures = rounds.revision_review_failures(review.content)
            store.log_event(sid, "revision_reviewed",
                            {"reviewer": reviewer.agent, "passed": not review_failures,
                             "findings": review_failures})
        except (AgentError, BudgetExceeded) as e:
            session.unresolved.append(f"revision review skipped: {e}")
            store.log_event(sid, "revision_review_skipped", {"detail": str(e)[:300]})

    if review_failures:
        session.unresolved.append("revision reviewer found: " + "; ".join(review_failures))
        repair_prompt = rounds.revision_repair_prompt(
            session, "; ".join(review_failures), _revision_source_context(session, store))
        repaired = lead_call(author, repair_prompt)
        repaired = _resolve_skill_requests(session, author, repair_prompt, repaired, call, governance,
                                           store, recall=lead_call)
        repair_actions = [a for a in _parse_proposals(sid, repaired.content,
                                                      author=repaired.agent)
                          if a.kind == "edit_file" and a.filename.replace("\\", "/") in targets]
        if not repair_actions:
            raise AgentError("revision author did not address the review finding with an EDIT")
        _append_proposals(session, store, repair_actions)
        if _execute_actions(session, manager, governance, store, promotes=False):
            return True
        store.log_event(sid, "revision_repaired", {"targets": targets, "passes": 1})
    return False


_CODE_ARTIFACT_SUFFIXES = {
    ".c", ".cc", ".cpp", ".cs", ".css", ".cxx", ".go", ".h", ".hpp",
    ".htm", ".html", ".java", ".js", ".jsx", ".kt", ".kts", ".mjs",
    ".php", ".ps1", ".py", ".rb", ".rs", ".sh", ".sql", ".svelte",
    ".swift", ".ts", ".tsx", ".vue",
}


def _package_has_code_artifacts(session: Session) -> bool:
    """Whether this output contract contains source code rather than prose."""
    return any(
        Path(filename.replace("\\", "/")).suffix.lower()
        in _CODE_ARTIFACT_SUFFIXES
        for filename in session.required_files
        if filename
    )


def _package_output_assignments(
    session: Session, council: Council,
) -> dict[str, CouncilMember]:
    """Assign every output in one package to its accountable owner.

    A work package is the unit of implementation cohesion. Splitting sibling
    HTML/CSS/JavaScript paths across unrelated authors and merely collecting the
    resulting bytes is not integration. Seven-agent parallelism belongs across
    independent packages; files inside one package stay owner-atomic.
    """
    required = list(dict.fromkeys(
        name.replace("\\", "/") for name in session.required_files if name
    ))
    if (session.materialization_plan is not None
            and session.materialization_plan.mode == MaterializationMode.build):
        # A model authors producer SOURCE.  The declared build owns the derived
        # binary; calling the PDF itself "completed" before the command runs is
        # false provenance and made failed sessions look productive.
        required = list(dict.fromkeys(
            name.replace("\\", "/")
            for name in session.materialization_plan.producing_files if name
        ))
    owner = next(
        (m for m in council.members
         if m.active and m.agent == session.work_package_owner),
        None,
    )
    if owner is None and session.work_package_owner:
        owner = CouncilMember(
            role=Role.panelist, agent=session.work_package_owner, active=True,
        )
    if owner is None:
        return {}
    # A source-code package owner performs the configured code-generator role,
    # so both the selected seat and its role-specific model pin apply to real
    # implementation. Preserve the planned role for prose and other artifacts;
    # a Markdown report is not a coding task merely because it is a file.
    author = (
        CouncilMember(role=Role.code_generator, agent=owner.agent, active=True)
        if _package_has_code_artifacts(session)
        else owner
    )
    return {filename: author for filename in required}


def _package_author_jobs(
    assignments: dict[str, CouncilMember],
) -> list[tuple[CouncilMember, list[str]]]:
    """Group exact output assignments into one concurrent call per agent."""
    jobs: list[tuple[CouncilMember, list[str]]] = []
    by_agent: dict[str, int] = {}
    for filename, member in assignments.items():
        if member.agent not in by_agent:
            by_agent[member.agent] = len(jobs)
            jobs.append((member, [filename]))
        else:
            jobs[by_agent[member.agent]][1].append(filename)
    return jobs


def _record_package_job_results(
    session: Session,
    jobs: list[tuple[CouncilMember, list[str]]],
    results: list[Optional[Contribution]],
    kind: str,
) -> None:
    """Persist per-path call provenance without relabeling another artifact."""
    for (member, filenames), contribution in zip(jobs, results, strict=True):
        status = "completed" if contribution is not None else "failed"
        reason = session.package_call_failures.get(member.agent, "")
        for filename in filenames:
            entry = {
                "attempt": session.package_output_attempts.get(filename, 0),
                "agent": member.agent,
                "kind": kind,
                "status": status,
            }
            if reason:
                entry["reason"] = reason
            session.package_output_history.setdefault(filename, []).append(entry)


def _package_failover_assignments(
    session: Session,
    missing: list[str],
    primary_assignments: dict[str, CouncilMember],
    successful_agents: set[str],
) -> dict[str, CouncilMember]:
    """Assign unresolved paths once to healthy siblings, deterministically.

    The least-loaded successful primary author wins; original assignment order
    is the stable tie-break. No content is substituted—the selected sibling
    must make a new exact-path authoring call.
    """
    members: dict[str, CouncilMember] = {}
    order: dict[str, int] = {}
    for member in primary_assignments.values():
        if member.agent not in members:
            order[member.agent] = len(order)
            members[member.agent] = member
    helpers: set[str] = set()
    for agent in session.package_helpers:
        if not agent:
            continue
        helpers.add(agent)
        if agent not in members:
            order[agent] = len(order)
            members[agent] = CouncilMember(
                role=Role.panelist, agent=agent, active=True,
            )
    # Primary authoring remains owner-atomic. If that sole author fails, the
    # untried enabled helper roster must still be reachable during the time
    # reserved for recovery under the shared package deadline.
    eligible = [
        agent for agent in members
        if agent not in session.package_call_failures
        and (agent in successful_agents or agent in helpers)
    ]
    load = {agent: 0 for agent in eligible}
    for author in session.package_output_authors.values():
        if author in load:
            load[author] += 1
    failovers: dict[str, CouncilMember] = {}
    for filename in missing:
        original = session.package_output_authors.get(filename, "")
        candidates = [agent for agent in eligible if agent != original]
        if not candidates:
            continue
        selected = min(candidates, key=lambda agent: (load[agent], order[agent]))
        failovers[filename] = members[selected]
        load[selected] += 1
    return failovers


def _package_author_timeout(session: Session, member: CouncilMember, retry: bool = False) -> int:
    requested = (
        config.PANEL_RETRY_TIMEOUT
        if retry or session.assembly_mode == assembly.HTML_INLINE else
        config.FRONTIER_AUTHOR_TIMEOUT
        if member.agent in _frontier_seats(session) else
        config.PANEL_AUTHOR_TIMEOUT
    )
    # A package-wide deadline reserves time for later recovery phases; the
    # adapter-level absolute ceiling still applies when this value is zero.
    if config.PACKAGE_AUTHOR_WAVE_TIMEOUT > 0:
        requested = (
            min(requested, config.PACKAGE_AUTHOR_WAVE_TIMEOUT)
            if requested > 0 else config.PACKAGE_AUTHOR_WAVE_TIMEOUT
        )
    return _package_call_timeout(session, member, requested)


_COLLABORATION_ROLE_LENSES = (
    (Role.knowledge_retriever, "sources"),
    (Role.researcher, "research"),
    (Role.architect, "architecture"),
    (Role.critic, "correctness"),
    (Role.api_integrator, "integration"),
    (Role.red_team, "adversarial"),
    (Role.implementer, "implementation"),
    (Role.fact_validator, "verification"),
    (Role.summarizer, "synthesis"),
)
_COLLABORATION_LENS_ROLES = {
    lens: role for role, lens in _COLLABORATION_ROLE_LENSES
}


def _full_council_package(session: Session) -> bool:
    """Whether this package receives the artifact-aware resource wave.

    Task type is deliberately irrelevant. Gang of Eight is a resource policy,
    not a code-only feature: a PDF, report, design, dataset, or program gets the
    same enabled council. ``focused`` remains an explicit operator escape hatch;
    every other Planned-build participation mode uses the whole healthy roster.
    """
    if (session.repair_mode or session.participation_mode == "focused" or session.assembly_mode
            or not session.required_files or len(session.resource_roster) < 2):
        return False
    return session.participation_mode in {"adaptive", "full_council"}


def _package_collaboration_paths(session: Session) -> set[str]:
    """Text sources peers can inspect before deterministic materialization.

    A binary output cannot exist until its producer runs. Requiring the PDF,
    image, archive, or office document in the pre-build baseline made the full
    council impossible for exactly those tasks. Review the authoritative
    producer source first; the built bytes still pass their format validators
    and independent release verification afterward.
    """
    plan = session.materialization_plan
    if (plan is not None and plan.mode == MaterializationMode.build
            and plan.producing_files):
        return {
            name.replace("\\", "/")
            for name in plan.producing_files if name
        }
    return {
        name.replace("\\", "/") for name in session.required_files if name
    }


def _package_baseline(session: Session) -> dict[str, str]:
    """Latest owner-accountable full contents for each contracted output."""
    required = _package_collaboration_paths(session)
    baseline: dict[str, str] = {}
    for action in session.proposed_actions:
        name = (action.filename or "").replace("\\", "/")
        if (action.kind == "write_file" and action.role != Role.panelist
                and name in required and (action.content or "").strip()):
            baseline[name] = action.content
    return baseline


def _collaboration_lens(
    seat: str, role_agents: Optional[dict[Role, str]], used: set[str],
) -> str:
    mapping = role_agents or config.ROLE_AGENTS
    candidates = [
        lens for role, lens in _COLLABORATION_ROLE_LENSES
        if mapping.get(role) == seat
    ]
    for lens in candidates:
        if lens not in used:
            return lens
    return candidates[0] if candidates else "independent"


def _ensure_collaboration_assignments(
    session: Session, role_agents: Optional[dict[Role, str]], store: LogStore,
) -> list[CollaborationAssignment]:
    """Create one stable, unique-lens assignment per non-owner resource."""
    if session.collaboration_assignments:
        for assignment in session.collaboration_assignments:
            if assignment.status == "running":
                assignment.status = "pending"
        return session.collaboration_assignments
    used: set[str] = set()
    for seat in session.resource_roster:
        if not seat or seat == session.work_package_owner:
            continue
        lens = _collaboration_lens(seat, role_agents, used)
        used.add(lens)
        session.collaboration_assignments.append(
            CollaborationAssignment(seat=seat, lens=lens)
        )
    if (session.collaboration_assignments
            and not any(
                item.lens == "implementation"
                for item in session.collaboration_assignments
            )):
        implementer_seat = (role_agents or config.ROLE_AGENTS).get(
            Role.implementer
        )
        standby = next(
            (
                item for item in session.collaboration_assignments
                if item.seat == implementer_seat
            ),
            session.collaboration_assignments[-1],
        )
        standby.lens = "implementation"
    store.log_event(
        session.session_id,
        "package_collaboration_scheduled",
        {
            "package": session.work_package_id,
            "owner": session.work_package_owner,
            "assignments": [
                {"seat": assignment.seat, "lens": assignment.lens}
                for assignment in session.collaboration_assignments
            ],
        },
    )
    store.save_session(session)
    return session.collaboration_assignments


def _collaboration_patch_files(
    session: Session, content: str, allowed: set[str],
) -> list[str]:
    return list(dict.fromkeys(
        action.filename.replace("\\", "/")
        for action in _parse_proposals(session.session_id, content)
        if (action.kind in {"edit_file", "write_file"}
            and action.filename.replace("\\", "/") in allowed)
    ))


def _capture_collaboration_standby(
    session: Session,
    assignment: CollaborationAssignment,
    member: CouncilMember,
    content: str,
    baseline: dict[str, str],
    store: LogStore,
) -> None:
    """Persist an implementation lens's complete alternative as one unit."""
    if assignment.lens != "implementation" or not baseline:
        return
    allowed = set(baseline)
    writes = [
        action for action in _parse_proposals(session.session_id, content,
                                              author=member.agent)
        if (action.kind == "write_file"
            and action.filename.replace("\\", "/") in allowed
            and (action.content or "").strip())
    ]
    by_path = {
        action.filename.replace("\\", "/"): action for action in writes
    }
    if set(by_path) != allowed:
        store.log_event(
            session.session_id,
            "collaboration_standby_incomplete",
            {
                "seat": member.agent,
                "expected": sorted(allowed),
                "received": sorted(by_path),
            },
        )
        return
    alternative = {
        name: _clean_artifact_body(action.content, name)
        for name, action in by_path.items()
    }
    problem = _integrated_package_problem(session, alternative)
    if problem:
        store.log_event(
            session.session_id,
            "collaboration_standby_rejected",
            {"seat": member.agent, "reason": problem[:1000]},
        )
        return
    group: list[str] = []
    for name in sorted(alternative):
        namespaced = f"{member.agent}__{name}"
        candidate = by_path[name]
        candidate.role = Role.panelist
        candidate.status = "captured"
        candidate.filename = namespaced
        candidate.content = alternative[name]
        candidate.args["filename"] = namespaced
        candidate.args["content"] = alternative[name]
        candidate.args["package_author"] = member.agent
        candidate.args["contract_filename"] = name
        _append_proposals(session, store, [candidate])
        group.append(namespaced)
    if group not in session.candidate_fallback_groups:
        session.candidate_fallback_groups.append(group)
    store.log_event(
        session.session_id,
        "collaboration_standby_ready",
        {"seat": member.agent, "files": sorted(allowed), "group": group},
    )


def _run_collaboration_assignment(
    session: Session,
    assignment: CollaborationAssignment,
    baseline: dict[str, str],
    call: AgentCall,
    store: LogStore,
    staged_context: str = "",
    governance: Optional[Governance] = None,
    recovery_seat: str = "",
) -> Optional[Contribution]:
    member = CouncilMember(
        role=_COLLABORATION_LENS_ROLES.get(assignment.lens, Role.panelist),
        agent=recovery_seat or assignment.seat,
        active=True,
    )
    with _SESSION_LOCK:
        previous_error = assignment.error
        if previous_error:
            assignment.failure_history.append({
                "recorded_at": utcnow(),
                "seat": assignment.recovered_by or assignment.seat,
                "error": previous_error,
            })
        assignment.status = "running"
        assignment.attempts += 1
        assignment.error = ""
        assignment.active_seat = member.agent
        if recovery_seat and recovery_seat != assignment.seat:
            assignment.recovered_by = recovery_seat
            assignment.fallback_from = assignment.seat
        store.log_event(
            session.session_id, "package_collaboration_started",
            {"seat": assignment.seat, "lens": assignment.lens,
             "agent": member.agent, "attempt": assignment.attempts,
             "recovery": bool(recovery_seat)},
        )
        store.save_session(session)
    try:
        prompt = rounds.package_collaboration_prompt(
            session, member, assignment.lens, baseline, staged_context,
        )
        if previous_error:
            prompt += (
                "\n\nRECOVERY FEEDBACK FROM THE PREVIOUS ATTEMPT:\n"
                + previous_error[:1200]
                + "\nThis attempt must change the failed behavior. Begin the "
                  "delivered response with `VERDICT: PASS` or `VERDICT: CHANGES` "
                  "before optional explanation, and reserve output capacity for "
                  "the complete final protocol."
            )
            if "reasoning_only_output" in previous_error:
                assignment.retry_strategy = "final_answer_only"
                prompt += (
                    "\nFINAL-ANSWER-ONLY RECOVERY: spend no output on private "
                    "reasoning. Emit the required VERDICT/FINDING/EDIT protocol "
                    "immediately."
                )
        contribution = call(member, prompt)
        if (_SKILL_REQUEST_MARKER.search(contribution.content or "")
                and governance is not None):
            # A reviewer asking to inspect a referenced staged dependency has
            # not failed. The ordinary council already knows how to authorize,
            # execute, audit, and feed back safe read/web skills; collaboration
            # accidentally skipped that resolver and mislabeled Gemini's
            # responsible context request as a protocol failure.
            with _SESSION_LOCK:
                assignment.context_turns += 1
                assignment.skill_requests.extend(
                    request for request in (
                        f"{name.lower()} {arg.strip()}".strip()
                        for name, arg in _SKILL_REQUEST_MARKER.findall(
                            contribution.content or ""
                        )
                    )
                    if request and request not in assignment.skill_requests
                )
                assignment.status = "requesting_context"
                store.log_event(
                    session.session_id,
                    "package_collaboration_context_requested",
                    {"seat": assignment.seat, "lens": assignment.lens},
                )
                store.save_session(session)
            contribution = _resolve_skill_requests(
                session, member, prompt, contribution, call, governance, store,
            )
            assignment.context_results.append({
                "recorded_at": utcnow(),
                "tools_called": list(session.tools_called),
                "completed": not bool(
                    _SKILL_REQUEST_MARKER.search(contribution.content or "")
                ),
            })
    except SessionCancelled:
        with _SESSION_LOCK:
            assignment.status = "pending"
            store.save_session(session)
        raise
    except Exception as exc:  # one unavailable peer never discards the baseline
        from .seat_health import UNAVAILABLE_STATES, classify_failure

        state = classify_failure(str(exc))
        operator_stopped = "stopped by operator" in str(exc).lower()
        with _SESSION_LOCK:
            assignment.status = (
                "stopped" if operator_stopped else
                "unavailable" if state in UNAVAILABLE_STATES else "failed"
            )
            assignment.error = str(exc)[:500]
            assignment.failure_history.append({
                "recorded_at": utcnow(), "seat": member.agent,
                "error": assignment.error,
            })
            store.log_event(
                session.session_id, "package_collaboration_failed",
                {"seat": assignment.seat, "lens": assignment.lens,
                 "status": assignment.status, "error": assignment.error},
            )
            store.save_session(session)
        return None
    with _SESSION_LOCK:
        assignment.findings = rounds.parse_collaboration_findings(contribution.content)
        assignment.patch_files = _collaboration_patch_files(
            session, contribution.content, set(baseline)
        )
        verdict = re.search(
            r"^\s*VERDICT\s*:\s*(PASS|CHANGES)\s*$",
            contribution.content or "", re.IGNORECASE | re.MULTILINE,
        )
        if verdict is None or (
                verdict.group(1).upper() == "CHANGES"
                and not assignment.findings and not assignment.patch_files):
            assignment.status = "failed"
            assignment.error = (
                "collaboration reply did not satisfy the VERDICT/FINDING/EDIT contract"
            )
            assignment.failure_history.append({
                "recorded_at": utcnow(), "seat": member.agent,
                "error": assignment.error,
                "response_tail": (contribution.content or "")[-1000:],
            })
            store.log_event(
                session.session_id, "package_collaboration_protocol_miss",
                {"seat": assignment.seat, "attempt": assignment.attempts},
            )
            store.save_session(session)
            return None
        _capture_collaboration_standby(
            session, assignment, member, contribution.content, baseline, store,
        )
        assignment.status = "contributed"
        try:
            assignment.contribution_index = session.contributions.index(contribution)
        except ValueError:
            assignment.contribution_index = None
        store.log_event(
            session.session_id, "package_collaboration_contributed",
            {"seat": assignment.seat, "lens": assignment.lens,
             "agent": member.agent, "recovered_by": assignment.recovered_by,
             "findings": len(assignment.findings),
             "patch_files": assignment.patch_files},
        )
        store.save_session(session)
    return contribution


def _integrated_package_problem(
    session: Session, integrated: dict[str, str],
) -> str:
    for filename, content in integrated.items():
        if not (content or "").strip():
            return f"integrated file is empty: {filename}"
        suffix = Path(filename).suffix.lower()
        if suffix == ".py":
            try:
                tree = ast.parse(content, filename=filename)
            except SyntaxError as exc:
                return f"integrated Python is invalid: {filename}:{exc.lineno}: {exc.msg}"
            known = {
                name.replace("\\", "/")
                for name in [
                    *integrated,
                    *session.dependency_hashes,
                    *((session.materialization_plan.authoritative_inputs)
                      if session.materialization_plan else []),
                    *((session.materialization_plan.producing_files)
                      if session.materialization_plan else []),
                    *((session.materialization_plan.build.inputs)
                      if session.materialization_plan and session.materialization_plan.build
                      else []),
                ]
                if name
            }
            known_bases = {Path(name).name.casefold() for name in known}
            referenced = {
                str(node.value).strip().replace("\\", "/")
                for node in ast.walk(tree)
                if (isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and str(node.value).strip().lower().endswith(".py")
                    and not str(node.value).strip().lower().startswith(("http://", "https://")))
            }
            missing_refs = sorted(
                ref for ref in referenced
                if Path(ref).name.casefold() not in known_bases
            )
            if missing_refs:
                return (
                    "integrated Python references undeclared local source(s): "
                    + ", ".join(missing_refs[:8])
                    + "; make the producer self-contained or declare and stage each input"
                )
        if suffix in {".html", ".htm"}:
            low = content.lower()
            if not (("<!doctype html" in low or "<html" in low)
                    and _html_doc_end(low) >= 0):
                return f"integrated HTML is incomplete: {filename}"
    # A single self-contained web artifact can be safely preflighted here. A
    # multi-file package still goes through the normal dependency-aware gate.
    if len(integrated) == 1:
        filename, content = next(iter(integrated.items()))
        if Path(filename).suffix.lower() in {".html", ".htm", ".js", ".mjs"}:
            ran, testable, detail, _dynamic = smoke.smoke_source(
                content, Path(filename).suffix.lower()
            )
            if testable and not ran:
                return f"integrated artifact failed runtime preflight: {detail}"
    return ""


def _repair_package_baseline_preflight(
    session: Session,
    council: Council,
    baseline: dict[str, str],
    problem: str,
    call: AgentCall,
    owner_call: AgentCall,
    store: LogStore,
) -> Optional[dict[str, str]]:
    """Repair an objectively invalid producer before paying for peer review."""
    failure = recovery.record_failure(
        session,
        stage="producer_preflight",
        category="dependency_closure" if "undeclared local" in problem
        else "invalid_producer",
        summary=problem,
        evidence={"files": sorted(baseline), "problem": problem},
        responsible_owner=session.work_package_owner,
        producer_paths=sorted(baseline),
    )
    owner = CouncilMember(
        role=Role.code_generator,
        agent=session.work_package_owner,
        active=True,
    )
    supervisor = council.get(Role.recovery_supervisor)
    candidates = [owner]
    if (supervisor and supervisor.agent
            and supervisor.agent != session.work_package_owner):
        candidates.append(CouncilMember(
            role=Role.recovery_supervisor,
            agent=supervisor.agent,
            active=True,
        ))
    for seat in session.package_helpers or session.resource_roster:
        if seat and all(item.agent != seat for item in candidates):
            candidates.append(CouncilMember(
                role=Role.implementer, agent=seat, active=True,
            ))
    source_bundle = "\n\n".join(
        f"FILE: {name}\n-----\n{content}\n-----"
        for name, content in baseline.items()
    )
    for index, member in enumerate(candidates):
        prompt = (
            "A deterministic producer preflight failed before council review.\n"
            f"Failure: {problem}\n\n"
            "Return complete corrected source for every changed file using only:\n"
            "ARTIFACT: <exact existing path>\n<complete bytes>\nEND_ARTIFACT\n\n"
            "Do not reference local source files that are not included in this "
            "working set. Preserve valid work and make the producer executable "
            "from its declared sandbox.\n\n" + source_bundle
        )
        try:
            reply = (owner_call if index == 0 else call)(member, prompt)
        except (AgentError, BudgetExceeded) as exc:
            store.log_event(
                session.session_id, "producer_preflight_repair_seat_failed",
                {"agent": member.agent, "reason": str(exc)[:500]},
            )
            continue
        proposals = [
            action for action in _parse_proposals(session.session_id, reply.content)
            if (action.kind in {"write_file", "edit_file"}
                and action.filename.replace("\\", "/") in baseline
                and (action.content or "").strip())
        ]
        if not proposals:
            continue
        repaired = dict(baseline)
        for action in proposals:
            repaired[action.filename.replace("\\", "/")] = action.content
        remaining = _integrated_package_problem(session, repaired)
        if remaining:
            store.log_event(
                session.session_id, "producer_preflight_repair_rejected",
                {"agent": member.agent, "reason": remaining[:1000]},
            )
            continue
        payload_hash = hashlib.sha256(
            (reply.content or "").encode("utf-8")
        ).hexdigest()[:16]
        attempt = recovery.begin_repair(
            session, failure, repair_owner=reply.agent or member.agent or "",
            strategy=f"producer_preflight:{payload_hash}",
            input_hashes={
                name: hashlib.sha256(content.encode("utf-8")).hexdigest()
                for name, content in baseline.items()
            },
        )
        if attempt is None:
            continue
        _replace_package_baseline(session, repaired, store, reply.agent)
        recovery.finish_repair(
            session, attempt, verified=True, changed_files=repaired.keys(),
        )
        profiles = getattr(store, "seat_profiles", None)
        if profiles is not None and attempt.owner:
            profiles.remember_verified_recovery(
                attempt.owner,
                fault_signature=failure.fault_signature,
                category=failure.category,
                strategy=attempt.strategy,
                changed_files=repaired.keys(),
                session_id=session.session_id,
            )
        store.log_event(
            session.session_id, "producer_preflight_recovered",
            {"agent": attempt.owner, "files": sorted(repaired)},
        )
        return repaired
    recovery.mark_exhausted(session, failure)
    return None


def _replace_package_baseline(
    session: Session, integrated: dict[str, str], store: LogStore, author: str,
) -> None:
    replaced: list[str] = []
    for filename, content in integrated.items():
        action = next(
            (candidate for candidate in reversed(session.proposed_actions)
             if (candidate.kind == "write_file"
                 and candidate.role != Role.panelist
                 and candidate.filename.replace("\\", "/") == filename)),
            None,
        )
        if action is None:
            continue
        if content != action.content:
            action.authors = [author]
        action.content = content
        action.args["content"] = content
        replaced.append(filename)
    session.collaboration_integrated_files = replaced
    store.save_session(session)


def _run_package_collaboration(
    session: Session,
    council: Council,
    call: AgentCall,
    owner_call: AgentCall,
    store: LogStore,
    role_agents: Optional[dict[Role, str]],
    staged_context: str = "",
    governance: Optional[Governance] = None,
) -> None:
    """Run the full resource council against real owner-authored bytes."""
    if not _full_council_package(session):
        return
    if session.collaboration_integration_status == "integrated":
        return
    baseline = _package_baseline(session)
    if not baseline or set(baseline) != _package_collaboration_paths(session):
        session.collaboration_integration_status = "baseline_unavailable"
        store.save_session(session)
        return
    baseline_problem = _integrated_package_problem(session, baseline)
    if baseline_problem:
        repaired = _repair_package_baseline_preflight(
            session, council, baseline, baseline_problem,
            call, owner_call, store,
        )
        if repaired is None:
            raise QualityGateFailed(
                "producer preflight remained invalid after independent recovery: "
                + baseline_problem
            )
        baseline = repaired
    # The implementation-lens resource supplies the hot standby in its normal
    # council call. A separate shadow-producer call duplicated cost without
    # adding another brain to the goal.
    if not session.collaboration_baseline:
        session.collaboration_baseline = dict(baseline)
    assignments = _ensure_collaboration_assignments(session, role_agents, store)
    pending = [
        assignment for assignment in assignments
        if assignment.status == "pending" and assignment.attempts < 1
    ]
    if pending:
        _fan_out(
            session,
            pending,
            lambda assignment: _run_collaboration_assignment(
                session, assignment, baseline, call, store,
                staged_context, governance,
            ),
            "package-collaboration",
        )
    # Reasoning-only output has one known, changed retry variable: demand the
    # protocol immediately with a final-answer-only prompt. Other failures go
    # straight to a distinct-seat takeover; repeating them is not recovery.
    reasoning_only = [
        assignment for assignment in assignments
        if assignment.status == "failed"
        and "reasoning_only_output" in assignment.error
        and assignment.attempts < 2
    ]
    if reasoning_only:
        _fan_out(
            session,
            reasoning_only,
            lambda assignment: _run_collaboration_assignment(
                session, assignment, baseline, call, store,
                staged_context, governance,
            ),
            "package-collaboration-final-answer-recovery",
        )
    # If a seat still cannot fulfill its lens, preserve that failure and assign
    # the SAME lens once to a distinct healthy peer. This is production
    # redundancy, not pretending the original seat succeeded.
    failed = [
        assignment for assignment in assignments
        if assignment.status in {"failed", "unavailable"}
    ]
    if failed:
        healthy = [
            assignment.seat for assignment in assignments
            if assignment.status == "contributed"
        ]
        healthy.extend(
            seat for seat in session.resource_roster
            if seat and seat != session.work_package_owner
        )
        healthy.append(session.work_package_owner)
        fallback_map: dict[str, str] = {}
        used: set[str] = set()
        for assignment in failed:
            replacement = next(
                (seat for seat in dict.fromkeys(healthy)
                 if seat and seat != assignment.seat and seat not in used),
                "",
            )
            if replacement:
                fallback_map[assignment.assignment_id] = replacement
                used.add(replacement)
        if fallback_map:
            store.log_event(
                session.session_id, "package_collaboration_recovery_scheduled",
                {"assignments": [
                    {"seat": item.seat, "lens": item.lens,
                     "recovery_seat": fallback_map[item.assignment_id]}
                    for item in failed if item.assignment_id in fallback_map
                ]},
            )
            _fan_out(
                session,
                [item for item in failed if item.assignment_id in fallback_map],
                lambda assignment: _run_collaboration_assignment(
                    session, assignment, baseline, call, store,
                    staged_context, governance,
                    recovery_seat=fallback_map[assignment.assignment_id],
                ),
                "package-collaboration-recovery",
            )
    if all(
            assignment.status not in {"pending", "running", "requesting_context"}
            for assignment in assignments):
        session.phase = "participation_complete"
        store.log_event(
            session.session_id, "package_participation_complete",
            {"seats": len(assignments),
             "contributed": sum(
                 1 for item in assignments if item.status == "contributed"
             )},
        )
        store.save_session(session)
    contributions: list[tuple[str, str]] = []
    for assignment in assignments:
        index = assignment.contribution_index
        if (assignment.status == "contributed" and index is not None
                and 0 <= index < len(session.contributions)):
            contributions.append(
                (assignment.seat, session.contributions[index].content)
            )
    if not contributions:
        session.collaboration_integration_status = "baseline_preserved_no_contributors"
        store.save_session(session)
        return
    owner = CouncilMember(
        role=Role.code_generator,
        agent=session.work_package_owner,
        active=True,
    )
    session.collaboration_integration_status = "integrating"
    store.save_session(session)
    try:
        integrated_reply = owner_call(
            owner,
            rounds.package_collaboration_integration_prompt(
                session, baseline, contributions, staged_context,
            ),
        )
    except (AgentError, AgentInputRequired, BudgetExceeded):
        session.collaboration_integration_status = "baseline_preserved_owner_unavailable"
        store.save_session(session)
        return
    dispositions = rounds.parse_collaboration_dispositions(integrated_reply.content)
    dispositions_by_seat = {
        seat.lower(): disposition for seat, disposition in dispositions.items()
    }
    missing_dispositions = [
        assignment.seat for assignment in assignments
        if (assignment.status == "contributed"
            and assignment.seat.lower() not in dispositions_by_seat)
    ]
    for assignment in assignments:
        assignment.disposition = dispositions_by_seat.get(
            assignment.seat.lower(), ""
        )
    if missing_dispositions:
        session.collaboration_integration_status = (
            "baseline_preserved_missing_dispositions"
        )
        store.log_event(
            session.session_id, "package_collaboration_integration_rejected",
            {"reason": "missing_dispositions", "seats": missing_dispositions},
        )
        store.save_session(session)
        return
    writes = {
        action.filename.replace("\\", "/"): _clean_artifact_body(
            action.content, action.filename
        )
        for action in _parse_proposals(
            session.session_id, integrated_reply.content, role=Role.implementer,
        )
        if (action.kind == "write_file"
            and action.filename.replace("\\", "/") in baseline)
    }
    if set(writes) != set(baseline):
        session.collaboration_integration_status = "baseline_preserved_incomplete_owner_reply"
        store.save_session(session)
        return
    problem = _integrated_package_problem(session, writes)
    if problem:
        session.collaboration_integration_status = "baseline_preserved_failed_preflight"
        store.log_event(
            session.session_id, "package_collaboration_integration_rejected",
            {"reason": problem},
        )
        store.save_session(session)
        return
    _replace_package_baseline(session, writes, store, integrated_reply.agent)
    session.collaboration_integration_status = "integrated"
    session.phase = "integrated"
    store.log_event(
        session.session_id, "package_collaboration_integrated",
        {"owner": session.work_package_owner, "files": sorted(writes),
         "contributors": [seat for seat, _ in contributions]},
    )
    store.save_session(session)


def _adopt_owned_package_artifacts(
    session: Session, owner: str, store: LogStore,
) -> tuple[list[str], list[str]]:
    """Turn assigned authors' namespaced drafts into the real package outputs.

    No lead re-authoring and no promote action is involved: these implementer
    writes are verified in the session sandbox, then the goal service copies
    the accepted bytes into shared staging.
    """
    required = [name.replace("\\", "/") for name in session.required_files]
    producing = [name.replace("\\", "/") for name in
                 (session.materialization_plan.producing_files
                  if session.materialization_plan else [])]
    adoptable = list(dict.fromkeys([*required, *producing]))
    existing = {
        a.filename.replace("\\", "/") for a in session.proposed_actions
        if a.kind == "write_file" and a.role != Role.panelist
    }
    adopted: list[str] = []
    proposals: list[ProposedAction] = []
    for draft in session.proposed_actions:
        if (draft.kind != "write_file" or draft.role != Role.panelist
                or not (draft.content or "").strip()):
            continue
        filename_agent, separator, base = draft.filename.partition("__")
        if not separator:
            continue
        draft_agent = str(draft.args.get("package_author") or filename_agent)
        contract_filename = str(draft.args.get("contract_filename") or "").replace("\\", "/")
        matches = [name for name in adoptable if _basename(name) == _basename(base)]
        if contract_filename in adoptable:
            filename = contract_filename
        elif len(matches) == 1:
            filename = matches[0]
        elif not adoptable:
            filename = _basename(base)
        elif len(adoptable) == 1 and Path(adoptable[0]).suffix.lower() == Path(base).suffix.lower():
            filename = adoptable[0]
        else:
            continue
        expected_author = session.package_output_authors.get(filename, owner)
        if draft_agent != expected_author:
            store.log_event(
                session.session_id,
                "package_artifact_author_rejected",
                {"file": filename, "expected": expected_author, "actual": draft_agent},
            )
            continue
        if filename in existing or filename in adopted:
            continue
        content = _clean_artifact_body(draft.content, filename)
        if not content.strip():
            continue
        if session.assembly_mode == assembly.HTML_INLINE:
            try:
                result = assembly.materialize_html_inline(
                    content,
                    Path(session.workspace_root or ""),
                    _assembly_sources(session),
                    session.dependency_hashes,
                )
            except (assembly.AssemblyError, executor.ExecutionError, OSError) as exc:
                issue = f"deterministic assembly template rejected: {exc}"
                if issue not in session.unresolved:
                    session.unresolved.append(issue)
                store.log_event(
                    session.session_id, "assembly_template_rejected",
                    {
                        "owner": owner, "file": filename, "reason": str(exc),
                        "fault_scope": getattr(exc, "fault_scope", ""),
                        "fault_path": getattr(exc, "fault_path", ""),
                    },
                )
                continue
            content = result.content
            session.assembly_result = {
                "mode": assembly.HTML_INLINE,
                "template": assembly.OWNER_TEMPLATE,
                "sources": list(result.sources),
                "source_hashes": result.source_hashes,
                "model_calls": 1,
            }
            store.log_event(
                session.session_id, "assembly_materialized",
                {"file": filename, "template": assembly.OWNER_TEMPLATE,
                 "sources": list(result.sources), "model_calls": 1},
            )
        proposals.append(ProposedAction(
            session_id=session.session_id, kind="write_file", role=Role.implementer,
            filename=filename, content=content, authors=[draft_agent],
            args={"filename": filename, "content": content},
        ))
        adopted.append(filename)
    if proposals:
        contract_order = {filename: index for index, filename in enumerate(adoptable)}
        proposals.sort(key=lambda proposal: contract_order.get(
            proposal.filename.replace("\\", "/"), len(contract_order)
        ))
        adopted = [proposal.filename.replace("\\", "/") for proposal in proposals]
        _append_proposals(session, store, proposals)
        # The owner's reply declares BUILD beside its producer source, so the
        # parsed build action was captured before the namespaced source was
        # adopted into its real path. Execute source writes first, then INSTALL,
        # then BUILD; otherwise a valid recipe fails because its script has not
        # yet been materialized.
        deferred = [
            action for action in session.proposed_actions
            if (action.kind in {"install_deps", "build_artifact"}
                and action.status == "proposed"
                and action.args.get("package_author"))
        ]
        if deferred:
            session.proposed_actions = [
                action for action in session.proposed_actions
                if action not in deferred
            ] + sorted(
                deferred,
                key=lambda action: 0 if action.kind == "install_deps" else 1,
            )
            store.save_session(session)
        store.log_event(session.session_id, "work_package_outputs_adopted",
                        {"owner": owner, "files": adopted})
    present = existing | set(adopted)
    declared_build_outputs = {
        item.strip().replace("\\", "/")
        for action in session.proposed_actions
        if action.kind == "build_artifact" and action.status in {
            "proposed", "awaiting_approval", "approved", "executed"
        }
        for item in str(action.args.get("produces") or "").split(",")
        if item.strip()
    }
    missing = [
        name for name in required
        if name not in present and name not in declared_build_outputs
    ]
    if declared_build_outputs and any(name not in present for name in producing):
        missing.extend(name for name in producing if name not in present)
    return adopted, list(dict.fromkeys(missing))


def _assembly_sources(session: Session) -> list[str]:
    return [
        name.replace("\\", "/") for name in session.runtime_dependencies
        if name.replace("\\", "/") != session.assembly_template.replace("\\", "/")
    ]


def _prepare_deterministic_assembly(session: Session, store: LogStore) -> bool:
    """Materialize an accepted upstream template without invoking any model."""
    if (session.assembly_mode != assembly.HTML_INLINE
            or not session.assembly_template
            or session.assembly_template == assembly.OWNER_TEMPLATE):
        return False
    if not session.workspace_root:
        raise assembly.AssemblyError("deterministic assembly has no staging workspace")
    template, template_hash = assembly.load_accepted_text(
        Path(session.workspace_root), session.assembly_template,
        session.dependency_hashes,
    )
    result = assembly.materialize_html_inline(
        template, Path(session.workspace_root), _assembly_sources(session),
        session.dependency_hashes,
    )
    if len(session.required_files) != 1:
        raise assembly.AssemblyError("deterministic assembly must own one output")
    filename = session.required_files[0].replace("\\", "/")
    action = ProposedAction(
        session_id=session.session_id, kind="write_file", role=Role.implementer,
        filename=filename, content=result.content,
        args={"filename": filename, "content": result.content},
    )
    _append_proposals(session, store, [action])
    session.assembly_result = {
        "mode": assembly.HTML_INLINE,
        "template": session.assembly_template,
        "template_hash": template_hash,
        "sources": list(result.sources),
        "source_hashes": result.source_hashes,
        "model_calls": 0,
    }
    store.log_event(
        session.session_id, "assembly_materialized",
        {"file": filename, "template": session.assembly_template,
         "sources": list(result.sources), "model_calls": 0},
    )
    store.save_session(session)
    return True


def _synthesis_escalation_seat(
    session: Session, council: Council, registry: Optional[AgentRegistry],
    stubbed: str,
) -> Optional[CouncilMember]:
    """A DIFFERENT enabled seat to hand a stubbed lead synthesis to.

    ARCHITECTURE-REVIEW.md §4 P5 — "escalate, don't repeat": a failed attempt
    never goes back to the same seat with the same brief. Live session
    s_20260821_5502ddcc is exactly that failure: the lead seat (gemini on the
    CLI adapter) returned a synthesis that only ANNOUNCED the work, was re-asked
    with a strongly worded nudge, announced it again, and the run degraded to
    composing from the panel views with "lead synthesis was a stub twice" in
    unresolved. Re-wording the prompt is not a second attempt — it is the same
    model, with the same context, failing the same way. This is the same family
    of defect as the role redistribution that could seat the lead and the
    authoring talent on one model, so "delegation" looped back to the seat that
    was already stuck: one model failing twice is not a second opinion.

    Ordering reuses ``_review_seats`` — the existing "an enabled seat that did
    not author this" idiom — so the roles the user already mapped for checking
    come first, then the rest of the council in roster order, then any other
    registered seat. Seats that ``seat_health`` has marked hard-unavailable
    (quota_exhausted / auth_expired / offline) are skipped: another attempt
    against them is guaranteed wasted, which is the whole point of escalating.

    Returns None on a single-seat installation (or when no other seat can
    answer), and the caller then keeps today's nudge-the-same-seat behaviour
    followed by the composer rescue. This path must never fail harder than it
    already does.
    """
    if registry is None or not callable(getattr(registry, "names", None)):
        return None
    health = getattr(registry, "health", None)
    for candidate in _review_seats(session, council, registry, [stubbed]):
        if not candidate.agent or candidate.agent == stubbed:
            continue
        if health is not None and health.is_unavailable(candidate.agent):
            continue
        # It is taking over the LEAD's job for this round, so it is called with
        # the lead's role (and the lead's longer authoring timeout), not as a
        # reviewer.
        return CouncilMember(role=Role.lead, agent=candidate.agent, active=True)
    return None


def _run_panel_rounds(
    session: Session,
    manager: SessionManager,
    council: Council,
    lead: CouncilMember,
    call: AgentCall,
    lead_call: AgentCall,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]],
    established_overview: str,
    start: float,
    codifier_call: Optional[AgentCall] = None,
    registry: Optional[AgentRegistry] = None,
) -> bool:
    """Drive panel rounds until the lead declares DONE, the human declines more
    rounds, or budget/wall-time headroom runs out. Returns True when the session
    paused for round consent (the caller returns immediately). Round count and
    all carried context derive from persisted state (session.rounds /
    contributions), so a resumed session continues exactly where it paused."""
    sid = session.session_id
    panel = [m for m in council.members if m.role == Role.panelist and m.active]
    while not session.compose_now:
        r = len(session.rounds)
        if r > 0 and r >= config.ROUNDS_PER_CONSENT + session.consent_extra_rounds:
            if _pause_for_consent(session, manager, store):
                return True
            continue
        remaining = (session.budgets.max_agent_calls - session.agent_calls
                     - config.COMPOSER_RESERVED_CALLS)
        if r > 0 and remaining < 2:
            session.unresolved.append("rounds stopped: agent-call budget headroom exhausted")
            break
        if r > 0 and time.monotonic() - start > session.budgets.max_wall_seconds:
            elapsed = max(1, int((time.monotonic() - start) // 60))
            reason = (
                f"This run has been active for about {elapsed} minute"
                f"{'' if elapsed == 1 else 's'} and reached its wall-time budget."
            )
            if session.approval_policy == ApprovalPolicy.god_mode:
                session.unresolved.append(
                    reason + " God mode does not silently expand finite budgets."
                )
                session.stop_reason = (
                    "manual intervention required: wall-time budget exhausted"
                )
                break
            if _pause_for_consent(session, manager, store, reason=reason):
                return True
        session.current_round = r
        build_package = bool(
            session.collaboration_mode == "build_team" and session.work_package_owner
        )
        assembly_package = bool(build_package and session.assembly_mode)
        package_assignments: dict[str, CouncilMember] = {}
        package_jobs: list[tuple[CouncilMember, list[str]]] = []
        if build_package:
            remaining_deadline = _ensure_package_deadline(session, store)
            if remaining_deadline is not None and remaining_deadline <= 0:
                raise QualityGateFailed(
                    f"package {session.work_package_id or r + 1} exhausted its shared "
                    "authoring deadline"
                )
            if _full_council_package(session):
                # Schedule every peer before authoring begins so status and
                # cancellation surfaces show the real team immediately. Calls
                # begin after the owner's concrete baseline exists, enabling
                # evidence-based review instead of six speculative plans.
                _ensure_collaboration_assignments(session, role_agents, store)
            package_assignments = _package_output_assignments(session, council)
            if session.required_files and not package_assignments:
                raise QualityGateFailed("package has required outputs but no accountable author")
            resumable_baseline = bool(
                session.phase in {
                    "baseline_ready", "participation_complete", "integrated",
                    "built", "objective_validated",
                }
                and _package_baseline(session)
            )
            package_jobs = (
                [] if resumable_baseline
                else _package_author_jobs(package_assignments)
            )
            session.package_output_authors = {
                filename: member.agent
                for filename, member in package_assignments.items()
            }
            for filename in package_assignments:
                session.package_output_attempts.setdefault(filename, 0)
            store.log_event(
                sid,
                "package_author_fanout_started",
                {
                    "package": session.work_package_id,
                    "owner": session.work_package_owner,
                    "assignments": session.package_output_authors,
                    "authors": len(package_jobs),
                    "deadline_at": session.package_deadline_at,
                    "seconds_remaining": remaining_deadline,
                    "wave_timeout_s": config.PACKAGE_AUTHOR_WAVE_TIMEOUT,
                    "authorship_policy": "owner_atomic",
                    "resumed_baseline": resumable_baseline,
                    "failover_policy": (
                        "owner-atomic primary; exact missing paths fan out to untried helpers"
                    ),
                },
            )
        spec = RoundSpec(
            round=r,
            goal=(
                f"build package {session.work_package_id or r + 1}: accountable owner "
                f"{session.work_package_owner} authors one cohesive output set"
                if build_package else
                f"panel round {r + 1}: every seat contributes; lead synthesizes"
            ),
            agents=([Role.panelist] if build_package else
                    ([Role.panelist, Role.lead] if panel else [Role.lead])),
            stop_condition=(
                "every assigned author produces its exact contracted artifacts"
                if build_package else "lead declares ROUND: DONE"
            ),
            output_requirement=(
                "assigned, owner-accountable staged package artifacts"
                if build_package else
                "synthesis (and ARTIFACT/PROMOTE files when ready)"
            ),
            timeout_s=(
                _package_author_timeout(session, package_jobs[0][0])
                if build_package and package_jobs else
                0 if build_package else config.AGENT_TIMEOUT_DEFAULT
            ),
        )
        session.rounds.append(spec)
        store.log_event(sid, "round_start", spec.model_dump())
        with _SESSION_LOCK:
            store.save_session(session)  # banner shows the round goal + awaited seat live
        readable = _readable_files(session, store.data_dir)
        # the big up-front context is only worth its tokens once — round 1
        ov = established_overview if r == 0 and not assembly_package else ""
        cwd_capable = bool(
            build_package and package_jobs and registry
            and all(
                getattr(registry.get(member.agent), "supports_cwd", False)
                for member, _files in package_jobs
            )
        )
        dependency_context = (
            (_accepted_dependency_manifest(session) if cwd_capable
             else _accepted_dependency_context(session, store.data_dir))
            if build_package and not assembly_package else ""
        )
        author_context = "\n\n".join(
            item for item in (dependency_context, ov) if item
        )

        def wave_calls(
            jobs: list[tuple[CouncilMember, list[str]]], wave: str,
        ) -> dict[str, AgentCall]:
            bound: dict[str, AgentCall] = {}
            for member, _files in jobs:
                adapter = registry.get(member.agent) if registry else None
                cwd = (
                    _prepare_package_working_set(session, store, member, wave)
                    if getattr(adapter, "supports_cwd", False) else None
                )

                def invoke(
                    called_member: CouncilMember, prompt: str,
                    timeout_s: Optional[int] = None, *, _cwd: Optional[str] = cwd,
                ) -> Contribution:
                    return call(
                        called_member, prompt, timeout_s,
                        **({"cwd": _cwd} if _cwd else {}),
                    )

                bound[member.agent] = invoke
            return bound

        # (a) FAN-OUT — every panel seat answers in parallel (bounded by the
        # per-kind semaphores inside _agent_call); a failing seat is dropped.
        results: list[Contribution] = []
        if build_package and package_jobs:
            primary_calls = wave_calls(package_jobs, "primary")
            for _member, filenames in package_jobs:
                for filename in filenames:
                    session.package_output_attempts[filename] += 1
            primary_results = _fan_out(
                session,
                package_jobs,
                lambda job: _panel_one(
                    session,
                    job[0],
                    rounds.package_output_prompt(
                        session, job[0], r, job[1], session.package_output_authors,
                        staged_context=author_context,
                    ),
                    primary_calls[job[0].agent],
                    governance,
                    store,
                    _package_author_timeout(session, job[0]),
                ),
                "package-author",
            )
            _record_package_job_results(
                session, package_jobs, primary_results, "primary"
            )
            results = [c for c in primary_results if c]
        elif panel:
            # On a build, seats author whole candidate files — give them
            # production-grade time so a thorough seat (claude/opus) isn't
            # killed mid-authoring by the quick per-agent timeout.
            _produces = bool(session.classification and session.classification.produces_output)
            results = _fan_out(
                session, panel,
                lambda m: _panel_one(session, m,
                                     rounds.panel_prompt(session, m, r, ov, readable),
                                     call, governance, store,
                                     ((config.PANEL_RETRY_TIMEOUT
                                       if assembly_package else
                                       config.FRONTIER_AUTHOR_TIMEOUT
                                       if m.agent in _frontier_seats(session)
                                       else config.PANEL_AUTHOR_TIMEOUT)
                                      if _produces else None)),
                "panel")
            results = [c for c in results if c]

        # BUILD TEAM — the assigned owner authors this package once.  Adopt that
        # owner's concrete files directly; the lead does not rewrite them and
        # there is no duplicate best-of-N generation.  One focused retry recovers
        # a protocol/filename miss without silently transferring ownership.
        if session.collaboration_mode == "build_team" and session.work_package_owner:
            adopted, missing = _adopt_owned_package_artifacts(
                session, session.work_package_owner, store)
            # A completed response that merely missed the envelope/path gets one
            # focused correction within the original deadline.  A timeout/error
            # never triggers the old identical full-call recovery.
            successful_agents = {contribution.agent for contribution in results}
            retry_assignments = {
                filename: package_assignments[filename]
                for filename in missing
                if (filename in package_assignments
                    and package_assignments[filename].agent in successful_agents)
            }
            retry_jobs = _package_author_jobs(retry_assignments)
            if retry_jobs and _package_time_available(session):
                correction_calls = wave_calls(retry_jobs, "correction")
                for _member, filenames in retry_jobs:
                    for filename in filenames:
                        session.package_output_attempts[filename] += 1
                correction_results = _fan_out(
                    session,
                    retry_jobs,
                    lambda job: _panel_one(
                        session,
                        job[0],
                        rounds.package_output_prompt(
                            session,
                            job[0],
                            r,
                            job[1],
                            session.package_output_authors,
                            staged_context=author_context,
                            feedback=(
                                "Your completed response did not yield these exact files: "
                                + ", ".join(job[1])
                                + ". Correct only the artifact envelope, exact path, or "
                                  "contract issue and emit the complete files now. "
                                + next((item for item in reversed(session.unresolved)
                                        if "assembly template rejected" in item), "")
                            ),
                        ),
                        correction_calls[job[0].agent],
                        governance,
                        store,
                        _package_author_timeout(session, job[0], retry=True),
                    ),
                    "package-correction",
                )
                _record_package_job_results(
                    session, retry_jobs, correction_results, "correction"
                )
                results.extend(
                    contribution for contribution in correction_results if contribution
                )
                more, missing = _adopt_owned_package_artifacts(
                    session, session.work_package_owner, store)
                adopted.extend(more)
                successful_agents.update(
                    contribution.agent
                    for contribution in correction_results if contribution
                )

            # Transport/model failures and repeated protocol misses are not
            # retried against the same backend. Reassign only the still-missing
            # exact paths to healthy siblings, once, under the same deadline.
            failover_assignments = _package_failover_assignments(
                session, missing, package_assignments, successful_agents
            )
            failover_jobs = _package_author_jobs(failover_assignments)
            if failover_jobs and _package_time_available(session):
                failover_calls = wave_calls(failover_jobs, "failover")
                for filename, member in failover_assignments.items():
                    previous = session.package_output_authors.get(
                        filename, session.work_package_owner
                    )
                    session.package_output_authors[filename] = member.agent
                    session.package_output_attempts[filename] += 1
                    store.log_event(
                        sid,
                        "package_output_reassigned",
                        {
                            "file": filename,
                            "from": previous,
                            "to": member.agent,
                            "reason": session.package_call_failures.get(
                                previous, "required artifact still missing"
                            )[:300],
                            "deadline_at": session.package_deadline_at,
                            "seconds_remaining": _package_seconds_remaining(session),
                        },
                    )
                failover_results = _fan_out(
                    session,
                    failover_jobs,
                    lambda job: _panel_one(
                        session,
                        job[0],
                        rounds.package_output_prompt(
                            session,
                            job[0],
                            r,
                            job[1],
                            session.package_output_authors,
                            staged_context=author_context,
                            feedback=(
                                "A different assigned author failed to deliver these "
                                "exact files. This is a bounded failover, not a request "
                                "to reuse or relabel sibling work. Author the complete "
                                "files now: " + ", ".join(job[1])
                            ),
                        ),
                        failover_calls[job[0].agent],
                        governance,
                        store,
                        _package_author_timeout(session, job[0], retry=True),
                    ),
                    "package-failover",
                )
                _record_package_job_results(
                    session, failover_jobs, failover_results, "failover"
                )
                results.extend(
                    contribution for contribution in failover_results if contribution
                )
                more, missing = _adopt_owned_package_artifacts(
                    session, session.work_package_owner, store)
                adopted.extend(more)

                # If the failover answered but only missed the exact artifact
                # envelope, use the third and final wave for a path correction.
                failover_successful = {
                    contribution.agent
                    for contribution in failover_results if contribution
                }
                final_assignments = {
                    filename: failover_assignments[filename]
                    for filename in missing
                    if (
                        filename in failover_assignments
                        and failover_assignments[filename].agent in failover_successful
                        and session.package_output_attempts.get(filename, 0) < 3
                    )
                }
                final_jobs = _package_author_jobs(final_assignments)
                if final_jobs and _package_time_available(session):
                    final_calls = wave_calls(final_jobs, "failover_correction")
                    for _member, filenames in final_jobs:
                        for filename in filenames:
                            session.package_output_attempts[filename] += 1
                    final_results = _fan_out(
                        session,
                        final_jobs,
                        lambda job: _panel_one(
                            session,
                            job[0],
                            rounds.package_output_prompt(
                                session,
                                job[0],
                                r,
                                job[1],
                                session.package_output_authors,
                                staged_context=author_context,
                                feedback=(
                                    "Your failover response completed but did not yield "
                                    "these exact artifact paths: " + ", ".join(job[1])
                                    + ". Correct the envelope/path only and emit the "
                                      "complete files now."
                                ),
                            ),
                            final_calls[job[0].agent],
                            governance,
                            store,
                            _package_author_timeout(session, job[0], retry=True),
                        ),
                        "package-failover-correction",
                    )
                    _record_package_job_results(
                        session, final_jobs, final_results, "failover_correction"
                    )
                    results.extend(
                        contribution for contribution in final_results if contribution
                    )
                    more, missing = _adopt_owned_package_artifacts(
                        session, session.work_package_owner, store)
                    adopted.extend(more)
            if missing:
                assigned_missing = {
                    filename: session.package_output_authors.get(
                        filename, session.work_package_owner)
                    for filename in missing
                }
                failure = (
                    f"package {session.work_package_id or r + 1} did not produce: "
                    + ", ".join(
                        f"{filename} (assigned {assigned_missing[filename]})"
                        for filename in missing
                    ))
                store.log_event(
                    sid, "package_attempt_failed",
                    {
                        "package": session.work_package_id,
                        "owner": session.work_package_owner,
                        "reason": "missing_required_artifacts",
                        "missing": missing,
                        "assigned_authors": assigned_missing,
                        "author_failures": dict(session.package_call_failures),
                        "output_attempts": dict(session.package_output_attempts),
                        "assembly_mode": session.assembly_mode,
                        "deadline_at": session.package_deadline_at,
                        "seconds_remaining": _package_seconds_remaining(session),
                    },
                )
                raise QualityGateFailed(failure)

            # The owner has now produced a complete baseline. On substantial
            # builds, let every enabled resource challenge those ACTUAL bytes
            # in parallel, then require the same owner to reconcile the
            # findings into one cohesive final output set. This is distinct
            # from package ownership: peers propose code; they never silently
            # replace the accountable author's files.
            if session.phase not in {
                    "participation_complete", "integrated", "built",
                    "objective_validated"}:
                session.phase = "baseline_ready"
            store.save_session(session)
            _run_package_collaboration(
                session, council, call, lead_call, store, role_agents,
                author_context, governance=governance,
            )
            summary = (
                f"Package {session.work_package_id or r + 1} was authored and staged by "
                f"accountable owner {session.work_package_owner}. Exact output authors: "
                + ", ".join(
                    f"{filename}={agent}"
                    for filename, agent in session.package_output_authors.items()
                )
                + ". Staged outputs: "
                f"{', '.join(adopted) if adopted else 'analysis/handoff only'}.\nROUND: DONE"
            )
            with _SESSION_LOCK:
                session.contributions.append(Contribution(
                    round=r, role=Role.lead, agent=lead.agent, content=summary))
                store.save_session(session)
            break

        # (b) BEST-OF-N — on a file build, the panel authored complete candidate
        # implementations; judges score them blindly and the winning FILE ships
        # (a real model's code, not a lead re-author). Falls through to the free
        # synthesis below only when there aren't enough candidates to select
        # among, or scoring collapsed.
        governance.check(session, "generate_text")
        produces = bool(session.classification and session.classification.produces_output)
        if produces:
            bon = _run_best_of_n(
                session, council, panel, call, codifier_call or lead_call, store,
                governance=governance,
            )
            if bon is not None:
                if bon.get("integration"):
                    if _pause_for_integration_decision(
                            session, manager, store, bon["integration"]):
                        return True
                chair = bon.get("chair", "")
                authored = bon.get("authored", bon["candidates"])
                runnable_count = bon.get("runnable", bon["candidates"])
                if bon["judges"]:
                    how = (f"the highest-scoring of {runnable_count} runnable candidate "
                           f"implementations (blind vote by {bon['judges']} judges, "
                           f"score {bon['score']}, {bon['votes']} first-place; {chair})")
                elif chair.startswith("chair recovered"):
                    how = (f"every one of {authored} authored candidates crashed on "
                           "load, so the chair repaired the most complete attempt")
                else:
                    how = (f"the only one of {authored} authored candidates that "
                           "actually runs (the others crashed on load)")
                summary = (
                    f"Candidate funnel: {authored} authored, {runnable_count} runnable. "
                    "The summarizer shipped "
                    f"{bon['agent']}'s {bon['file']} — {how}"
                    + (f"; {bon['fixes']} surgical fix pass applied (re-verified to run)."
                       if bon['fixes'] else ", shipped unchanged. Every candidate was "
                       "executed headless before judging; crashers were disqualified.")
                )
                with _SESSION_LOCK:
                    session.contributions.append(Contribution(
                        round=r, role=Role.lead, agent=lead.agent,
                        content=summary + "\nROUND: DONE"))
                    store.save_session(session)
                break

        # (b') SYNTHESIS fallback — the lead does the real work; CONSULT/DELEGATE
        # and SKILL requests remain available inside every round.
        # panel seats may have saved namespaced draft files during the fan-out —
        # refresh so the synthesis prompt lists them as readable
        readable = _readable_files(session, store.data_dir)
        p = rounds.synthesis_prompt(session, council, role_agents, r, results, ov, readable)
        c = lead_call(lead, p)
        c = _resolve_skill_requests(session, lead, p, c, call, governance, store,
                                    recall=lead_call)
        c = _resolve_delegations(session, council, lead, p, c, call, governance,
                                 store, recall=lead_call)
        # A synthesis that only ANNOUNCES or ATTEMPTS the work ("I'll read the
        # files, then deliver..." / blocked tool-call debris / a dangling
        # SKILL: request the chain never satisfied) must not be accepted as
        # DONE — one more attempt has to actually deliver the result.
        #
        # That second attempt goes to a DIFFERENT enabled seat wherever one
        # exists. Re-calling the seat that just stubbed, with nothing changed
        # but the wording of the prompt, is not a second attempt (§4 P5,
        # "escalate, don't repeat"); live session s_20260821_5502ddcc proved it
        # by watching the same lead announce the work twice in a row and end up
        # in the composer rescue anyway. Same family as the lead/talent
        # collision fixed in role redistribution: asking the model that already
        # failed is not a second opinion.
        #
        # A single-seat installation, or one where every other seat is
        # hard-unavailable, still gets exactly today's behaviour: nudge the same
        # seat, then note the double stub and let the composer synthesize from
        # the panel views (the proven rescue path). Either way only ONE extra
        # call is spent — no runaway re-calling.
        if rounds.reply_is_stub(c.content, skills_resolved=True):
            stub_head = c.content.strip()[:300]
            store.log_event(sid, "synthesis_stub_retry",
                            {"round": r, "stub": stub_head[:200]})
            nudge = (
                f"{p}\n\nIMPORTANT: your previous reply only ANNOUNCED or "
                f"ATTEMPTED what you were going to do — it began: "
                f"\"{stub_head}\". You cannot go off and do "
                "anything outside this reply, and any tool-call syntax you emit "
                "is ignored — you have NO native tools here. Deliver the "
                "complete result NOW, in this reply, as plain text. If you need "
                "file contents first, emit 'SKILL: read_file <path>' lines and "
                "the results will be handed back to you."
            )
            escalation = _synthesis_escalation_seat(session, council, registry, lead.agent)
            retried = None
            if escalation is not None:
                handoff = (
                    f"{p}\n\nIMPORTANT: the lead seat ({lead.agent}) was asked "
                    "for this synthesis and did not deliver it — its reply only "
                    f"ANNOUNCED or ATTEMPTED the work, beginning: \"{stub_head}\". "
                    "You are taking the synthesis over. You cannot go off and do "
                    "anything outside this reply, and any tool-call syntax you "
                    "emit is ignored — you have NO native tools here. Deliver the "
                    "complete result NOW, in this reply, as plain text. If you "
                    "need file contents first, emit 'SKILL: read_file <path>' "
                    "lines and the results will be handed back to you."
                )
                store.log_event(sid, "synthesis_stub_escalated",
                                {"round": r, "from": lead.agent, "to": escalation.agent,
                                 "stub": stub_head[:200]})
                try:
                    retried = lead_call(escalation, handoff)
                    retried = _resolve_skill_requests(
                        session, escalation, handoff, retried, call, governance, store,
                        recall=lead_call)
                    retried = _resolve_delegations(
                        session, council, escalation, handoff, retried, call, governance,
                        store, recall=lead_call)
                except AgentError as exc:
                    # The escalation target was reachable in principle but the
                    # call failed. Fall back to the old same-seat nudge rather
                    # than losing the second attempt entirely — escalating must
                    # never make this path worse than it was.
                    store.log_event(sid, "synthesis_stub_escalation_failed",
                                    {"round": r, "seat": escalation.agent,
                                     "error": str(exc)[:200]})
                    escalation = None
            if retried is None:
                retried = lead_call(lead, nudge)
                retried = _resolve_skill_requests(
                    session, lead, nudge, retried, call, governance, store,
                    recall=lead_call)
                retried = _resolve_delegations(
                    session, council, lead, nudge, retried, call, governance,
                    store, recall=lead_call)
            c = retried
            if rounds.reply_is_stub(c.content, skills_resolved=True):
                session.unresolved.append(
                    (f"lead synthesis was a stub, and the escalation to "
                     f"{escalation.agent} stubbed too; final answer composed "
                     "from the panel views instead")
                    if escalation is not None else
                    "lead synthesis was a stub twice; final answer composed from "
                    "the panel views instead")
        decision, why = rounds.parse_round_decision(c.content)
        store.log_event(sid, "round_synthesized",
                        {"round": r, "decision": decision, "why": why[:200]})
        if decision == "DONE":
            break
    if not session.stop_reason:
        session.stop_reason = "council produced a result"
    return False


def resume_deliberation(
    session: Session,
    manager: SessionManager,
    registry: AgentRegistry,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]] = None,
) -> Session:
    """Re-enter deliberation after a system InputRequest (round consent /
    promote target) was answered. _deliberate is re-entrant: completed rounds,
    contributions, and executed actions are all persisted state it skips."""
    session.stop_reason = None
    store.log_event(session.session_id, "session_resumed", {"from": "input"})
    return _deliberate(session, manager, registry, governance, store, role_agents)


def run_session(
    session: Session,
    manager: SessionManager,
    registry: AgentRegistry,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]] = None,
) -> Session:
    sid = session.session_id

    # 2. Classify. Classification still reports risk/greenfield (informational,
    # shown in the UI) but no longer gates the run: work happens freely in the
    # sandbox/workspace, and the ONE hard gate is the promote approval at
    # delivery time (where a missing target is also asked for — see
    # _execute_actions). No pre-run pauses.
    # Conversation follow-ups are new directives, not merely context. Classify
    # the latest human turn while the prompt layer still carries the complete
    # original request, conversation, and amended Outcome Contract.
    latest_turn = next(
        (
            str(turn.get("text") or "")
            for turn in reversed(session.turns)
            if turn.get("role") == "user" and turn.get("text")
        ),
        "",
    )
    classification_text = (
        latest_turn.split("\n\nAttachments provided by the user:", 1)[0].strip()
        if latest_turn
        else session.task.text
    )
    cls = classify(classification_text, role_agents)
    if session.revision_targets:
        cls = cls.model_copy(update={
            "task_type": TaskType.code,
            "complexity": (
                Complexity.standard
                if cls.complexity == Complexity.trivial
                else cls.complexity
            ),
            "tools_allowed": True,
            "needs_facts": False,
            "needs_design": False,
            "produces_output": True,
            "quality_matters": True,
            "greenfield": False,
            "match_source": True,
            "skills_needed": ["implementation", "critique"],
            "rationale": (
                f"{cls.rationale}; exact recorded artifact revision preserves "
                "the parent code/output context"
            ),
        })
    # 2b. INTENT PASS — a model reads the request before anything expensive
    # happens. The rule-based pass above cannot tell "compile a pdf" from
    # "compile the parser"; this can, and it costs one cheap call to find out
    # rather than twelve calls and thirty minutes to be wrong.
    cls = _refine_classification(
        session, registry, store, cls, classification_text, role_agents)
    session.classification = cls
    _ensure_session_materialization_plan(session)
    if not session.budgets_locked:
        session.budgets = config.budgets_for(cls.complexity)
    store.log_event(sid, "classified", cls.model_dump())
    manager.transition(session, SessionStatus.classified)

    # 2c. AMBIGUITY GATE — the one place the coordinator is allowed to ask what
    # the user meant, and the only cheap moment to do it: nothing has been
    # authored, nothing has been spent beyond the intent call.
    if _maybe_ask_intent(session, manager, store):
        store.save_session(session)
        return session

    return _deliberate(session, manager, registry, governance, store, role_agents)


def resume_session(
    session: Session,
    manager: SessionManager,
    registry: AgentRegistry,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]] = None,
) -> Session:
    """Continue a session paused in awaiting_approval once its gate is approved.
    Rounds already completed before the pause are not re-run (the plan is
    deterministic, so resumption skips the first len(session.rounds) entries)."""
    if session.status != SessionStatus.awaiting_approval:
        raise ValueError(f"cannot resume a session in status '{session.status.value}'")
    if session.has_pending_approval:
        raise ValueError("pending approvals remain; resolve them before resuming")
    if session.classification is None:
        raise ValueError("session has no classification; cannot resume")
    session.stop_reason = None
    session.risk_exceeds_boundary = False  # the human explicitly accepted the risk
    store.log_event(session.session_id, "session_resumed", {})
    return _deliberate(session, manager, registry, governance, store, role_agents)


def _select_panel_seats(session: Session, store: LogStore) -> list[str]:
    """Convene the complete configured roster, in the user's declared order.

    The panel is product intent, not a throughput knob.  Failed seats are
    recorded honestly for the round, but neither task classification nor a
    historical health counter can silently remove a configured council member.
    """
    return list(dict.fromkeys(seat for seat in session.panel if seat))


def _deliberate(
    session: Session,
    manager: SessionManager,
    registry: AgentRegistry,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]] = None,
) -> Session:
    sid = session.session_id
    cls = session.classification

    # 3. Select agents (kept from the pre-pause run when resuming)
    if session.council.members:
        council = session.council
    else:
        council = build_council(cls, role_agents, panel=_select_panel_seats(session, store))
        session.council = council
        store.log_event(sid, "council_formed", council.model_dump())

    manager.transition(session, SessionStatus.deliberating)

    if (session.assembly_mode == assembly.HTML_INLINE
            and session.assembly_template != assembly.OWNER_TEMPLATE):
        try:
            _prepare_deterministic_assembly(session, store)
        except (assembly.AssemblyError, executor.ExecutionError, OSError) as exc:
            detail = f"deterministic assembly contract failed: {exc}"
            session.unresolved.append(detail)
            session.quality_gate = {
                "verdict": "FAIL", "stage": "deterministic_assembly",
                "detail": str(exc),
                "fault_scope": getattr(exc, "fault_scope", ""),
                "fault_path": getattr(exc, "fault_path", ""),
            }
            session.outcome = "failed_verification"
            session.stop_reason = detail
            store.log_event(sid, "assembly_failed", {"reason": str(exc)})
            manager.transition(session, SessionStatus.composing)
            session.final = FinalAnswer(
                answer="The deterministic assembly contract was invalid, so no output was delivered.",
                confidence="low", assumptions=[], risks_unresolved=list(session.unresolved),
                next_action="Correct the declared template or dependency manifest and resume the goal.",
            )
            manager.transition(session, SessionStatus.failed)
            store.log_event(sid, "final_composed", session.final.model_dump())
            store.save_session(session)
            return session

    start = time.monotonic()
    # image attachments are shown to vision-capable agents on every call
    images = image_inputs(store.data_dir, session.attachments)
    # Up-front context the LEAD starts with, so it never depends on a flaky seat
    # or remembering to request a skill: prior conversation turns, the established
    # folder's real source, and/or live web research for fact-needing questions.
    # The web-research step is a single blocking SDK call that can't be torn down
    # mid-flight, so run the whole build in a helper thread and wait cancel-aware:
    # a cancel abandons the in-flight search (it finishes on its own) and
    # finalizes now instead of blocking on it for seconds.
    if cancellation.is_requested(sid):
        raise SessionCancelled()
    established_overview = ""
    overview_session = session
    if session.delivery_mode == "final_batch" and session.workspace_root:
        # Later package owners must see the integrated staging overlay, including
        # earlier owners' real bytes, rather than a stale snapshot of the target.
        overview_session = session.model_copy(
            update={"established_root": session.workspace_root, "delivery_root": None})
    if not session.assembly_mode:
        _ov_ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="overview")
        try:
            _ov_fut = _ov_ex.submit(lambda: "\n\n".join(p for p in (
                _conversation_overview(session),
                _established_overview(overview_session, store.data_dir),
                _web_overview(session, store.data_dir),
            ) if p))
            while True:
                if cancellation.is_requested(sid):
                    raise SessionCancelled()
                _ov_done, _ = wait([_ov_fut], timeout=0.5)
                if _ov_done:
                    established_overview = _ov_fut.result()
                    break
        finally:
            _ov_ex.shutdown(wait=False, cancel_futures=True)
    if established_overview:
        store.log_event(sid, "context_overview", {"chars": len(established_overview)})

    def call(member: CouncilMember, prompt: str, timeout_s: Optional[int] = None,
             cwd: Optional[str] = None) -> Contribution:
        return _agent_call(session, registry, store, member, prompt,
                           timeout_s=timeout_s, reserve=config.COMPOSER_RESERVED_CALLS,
                           images=images, cwd=cwd)

    def compose_call(member: CouncilMember, prompt: str) -> Contribution:
        return _agent_call(session, registry, store, member, prompt, images=images)

    def lead_call(member: CouncilMember, prompt: str) -> Contribution:
        # The lead authors whole files in one shot — give it extra headroom.
        return _agent_call(session, registry, store, member, prompt,
                           timeout_s=config.LEAD_TIMEOUT,
                           reserve=config.COMPOSER_RESERVED_CALLS, images=images)

    def codifier_call(member: CouncilMember, prompt: str) -> Contribution:
        # Stage 3 — the strong CODIFIER (summarizer seat, else the lead) examines
        # and finishes the panel's output: best-of-N selection/review/fix/recover,
        # authoring described files, finishing cut-offs, fixing tests. Heavy work,
        # so it gets the longer timeout. `member` is the codifier the caller
        # resolved via _codifier(); the lead's fast path stays on lead_call.
        adapter = registry.get(member.agent)
        cwd = (
            _prepare_package_working_set(session, store, member, "codifier_repair")
            if (session.work_package_id and getattr(adapter, "supports_cwd", False))
            else None
        )
        return _agent_call(session, registry, store, member, prompt,
                           timeout_s=config.CODIFIER_TIMEOUT,
                           reserve=config.COMPOSER_RESERVED_CALLS, images=images,
                           cwd=cwd)

    def owner_repair_call(member: CouncilMember, prompt: str) -> Contribution:
        """A package owner repairs its own bytes under authoring policy.

        In particular, a frontier owner keeps its explicit authoring policy
        instead of being accidentally re-called through the summarizer/codifier
        wrapper.
        """
        # Repairs are executable implementation work. Reusing the owner's
        # existing council member accidentally called Codex as `lead`, whose
        # CLI policy is read-only; use the implementer role explicitly.
        repair_member = CouncilMember(
            role=Role.implementer, agent=member.agent, active=True,
        )
        requested = (config.FRONTIER_AUTHOR_TIMEOUT
                     if member.agent in _frontier_seats(session)
                     else config.PANEL_AUTHOR_TIMEOUT)
        timeout = config.RECOVERY_CALL_TIMEOUT if requested <= 0 else min(
            requested, config.RECOVERY_CALL_TIMEOUT
        )
        adapter = registry.get(repair_member.agent)
        cwd = (
            _prepare_package_working_set(session, store, repair_member, "owner_repair")
            if (session.work_package_id and getattr(adapter, "supports_cwd", False))
            else None
        )
        return _agent_call(session, registry, store, repair_member, prompt,
                           timeout_s=timeout,
                           reserve=0, images=images,
                           cwd=cwd)

    def supervised_repair_call(member: CouncilMember, prompt: str) -> Contribution:
        """Use an independent AI supervisor, then reseat a failed repair.

        The supervisor is event-driven: it runs only for a concrete recoverable
        failure. It may return the complete repair itself. If it returns only a
        diagnosis/delegation or its call fails, another healthy seat receives
        that evidence and the exact repair contract. No unchanged same-seat
        repair is repeated.
        """
        primary = (member.agent or "").strip()
        configured = council.get(Role.recovery_supervisor)
        ordered: list[str] = []
        if configured and configured.agent:
            ordered.append(configured.agent)
        ordered.append(primary)
        ordered.extend(session.resource_roster or [])
        ordered.extend(registry.names())
        candidates = [
            name for name in dict.fromkeys(ordered)
            if name and name != "system" and registry.get(name) is not None
        ]
        causal = next(
            (item for item in reversed(session.failure_records)
             if item.category in {
                 "build_command_failed", "test_command_failed",
                 "dependency_install_failed", "deterministic_validation",
             }),
            session.failure_records[-1] if session.failure_records else None,
        )
        evidence = (
            f"Failure ID: {causal.failure_id}\n"
            f"Category: {causal.category}\n"
            f"Summary:\n{causal.summary[:6000]}\n"
            if causal else "Failure: deterministic delivery verification failed.\n"
        )
        failures: list[str] = []
        diagnosis = ""
        requested_delegate = ""

        def has_payload(reply: Contribution) -> bool:
            actions = _parse_proposals(session.session_id, reply.content or "")
            if "BUILD:" in prompt:
                return any(action.kind == "build_artifact" for action in actions)
            return any(action.kind in {"write_file", "edit_file"} for action in actions)

        for index, agent in enumerate(candidates):
            if requested_delegate and agent != requested_delegate:
                continue
            is_supervisor = index == 0
            repair_prompt = prompt
            if is_supervisor:
                repair_prompt = (
                    "You are the run's Recovery Supervisor. Observe the fresh "
                    "machine evidence below, identify the first causal fault, and "
                    "perform a complete repair now if you can. Preserve valid work. "
                    "Your response must satisfy the exact repair contract after the "
                    "evidence. If another enabled seat should execute it, respond "
                    "`DELEGATE: <seat> - <precise changed repair instructions>`.\n\n"
                    + evidence + "\nEXACT REPAIR CONTRACT\n" + prompt
                )
            elif diagnosis:
                repair_prompt = (
                    f"Independent recovery diagnosis:\n{diagnosis[:5000]}\n\n"
                    "The prior seat did not deliver an executable repair. Produce "
                    "the exact repair payload now.\n\n" + prompt
                )
            role = Role.recovery_supervisor if is_supervisor else Role.implementer
            call_member = CouncilMember(role=role, agent=agent, active=True)
            try:
                # Supervisor and delegates need the same complete isolated
                # working set. Calls are finite and individually observable.
                adapter = registry.get(agent)
                cwd = (
                    _prepare_package_working_set(
                        session, store, call_member,
                        "recovery_supervisor" if is_supervisor else "recovery_delegate",
                    )
                    if (session.work_package_id
                        and getattr(adapter, "supports_cwd", False)) else None
                )
                reply = _agent_call(
                    session, registry, store, call_member, repair_prompt,
                    timeout_s=config.RECOVERY_CALL_TIMEOUT, reserve=0,
                    images=images, cwd=cwd,
                )
                if (_SKILL_REQUEST_MARKER.search(reply.content or "")
                        and not has_payload(reply)):
                    reply = _resolve_skill_requests(
                        session, call_member, repair_prompt, reply, call,
                        governance, store,
                    )
                diagnosis = reply.content or ""
                delegate_match = re.search(
                    r"^\s*DELEGATE\s*:\s*([A-Za-z0-9_.-]+)\s*(?:-|—|:)\s*(.+)$",
                    diagnosis, re.IGNORECASE | re.MULTILINE,
                )
                if delegate_match:
                    named = delegate_match.group(1).strip()
                    requested_delegate = named if named in candidates else ""
                    diagnosis = delegate_match.group(2).strip() + "\n\n" + diagnosis
                # A supervisor that DELEGATEs and changes no source has not
                # repaired anything, even if it echoed a BUILD line. Returning
                # here re-ran the unchanged producer and dropped a precise live
                # delegation; hand it to the named seat instead.
                delegating = bool(requested_delegate) and not any(
                    action.kind in {"write_file", "edit_file"}
                    for action in _parse_proposals(
                        session.session_id, reply.content or "")
                )
                if has_payload(reply) and not delegating:
                    event = {
                        "recorded_at": utcnow(),
                        "failure_id": causal.failure_id if causal else "",
                        "supervisor": candidates[0] if candidates else "",
                        "repair_agent": reply.agent,
                        "status": "repair_proposed",
                        "diagnosis": diagnosis[:2000],
                    }
                    session.recovery_supervisor_events.append(event)
                    store.log_event(session.session_id, "recovery_supervisor_action", event)
                    store.save_session(session)
                    return reply
            except (AgentError, BudgetExceeded) as exc:
                failures.append(f"{agent}: {exc}")
                store.log_event(
                    session.session_id, "recovery_supervisor_seat_failed",
                    {"agent": agent, "reason": str(exc)[:500]},
                )
                requested_delegate = ""
                continue
            if delegating and agent != requested_delegate:
                # Keep the named seat until its own turn; clearing it here made
                # a delegation work only when that seat happened to be next.
                store.log_event(
                    session.session_id, "recovery_supervisor_delegated",
                    {"from": agent, "to": requested_delegate},
                )
            else:
                requested_delegate = ""
        event = {
            "recorded_at": utcnow(),
            "failure_id": causal.failure_id if causal else "",
            "supervisor": candidates[0] if candidates else "",
            "status": "exhausted",
            "diagnosis": diagnosis[:2000],
            "seat_failures": failures,
        }
        session.recovery_supervisor_events.append(event)
        store.log_event(session.session_id, "recovery_supervisor_exhausted", event)
        store.save_session(session)
        raise AgentError(
            "recovery supervisor exhausted healthy repair seats"
            + (": " + "; ".join(failures) if failures else "")
        )

    lead = council.get(Role.lead)
    lead_failed = False  # a timed-out/errored lead can't be usefully re-called
    try:
        if (_requires_retrieved_research(session)
                and not _has_usable_retrieved_research(session)):
            reason = _WEB_FAILURES.get(
                session.session_id, "no retrievable web evidence was recorded")
            transient_research_failure = any(
                marker in reason.lower() for marker in (
                    "connection", "timed out", "timeout", "getaddrinfo",
                    "temporarily unavailable", "dns", "10053", "10054",
                    "provider failed",
                )
            )
            recovery.record_failure(
                session,
                stage="research",
                category="capability_gap",
                summary="required retrieved research was unavailable",
                evidence={"reason": reason},
                recoverable=transient_research_failure,
            )
            raise ResearchUnavailable(
                "the contract requires sourced research, but retrieval did not "
                f"succeed ({reason}); model recall is not accepted as research"
            )
        if not _has_proposals(session) and lead and lead.active and not session.compose_now:
            if (
                _is_in_place_revision(session)
                and session.execution_profile != "best_of_n"
                and (session.routing_decision or {}).get("selected_route")
                != "best_of_n"
            ):
                # An existing-file change needs one author grounded in the exact
                # source plus one patch review, not a panel of whole-file
                # reconstructions that compete mostly on token budget.
                if _run_in_place_revision(session, manager, council, lead, call, lead_call,
                                          governance, store):
                    return session
            else:
                # 5. Greenfield / independent-output work: panel authors can
                # meaningfully compete, then the lead synthesizes or best-of-N
                # selects a runnable implementation.
                if _run_panel_rounds(session, manager, council, lead, call, lead_call,
                                     governance, store, role_agents, established_overview,
                                     start, codifier_call=codifier_call,
                                     registry=registry):
                    return session  # paused for round consent

            # 7. Mid-flight approval gate (only trips if governance flagged something).
            if session.has_pending_approval:
                session.stop_reason = "human approval needed"
                manager.transition(session, SessionStatus.awaiting_approval)
                return session

    except AgentInputRequired as e:
        return _pause_for_input(session, manager, store, e, purpose="deliberation")
    except QualityGateFailed as e:
        assembly_failure = session.assembly_mode == assembly.HTML_INLINE
        package_failure = bool(
            session.collaboration_mode == "build_team" and session.work_package_owner
        )
        candidate_failure = bool(
            session.execution_profile == "best_of_n"
            or (session.routing_decision or {}).get("selected_route") == "best_of_n"
        )
        # A research stop happens before anyone authors anything; reporting it
        # as a failed implementation hid the real reason from the user.
        research_failure = isinstance(e, ResearchUnavailable)
        stage = (
            "research" if research_failure else
            "deterministic_assembly" if assembly_failure else
            "package_implementation" if package_failure else
            "candidate_comparison" if candidate_failure else
            "frontier_implementation"
        )
        session.outcome = "failed_verification"
        session.stop_reason = f"{stage.replace('_', ' ')} failed: {e}"
        session.unresolved.append(session.stop_reason)
        session.quality_gate = {
            "verdict": "FAIL", "stage": stage,
            "detail": str(e),
        }
        event = (
            "research_gate_failed" if research_failure else
            "assembly_failed" if assembly_failure else
            "package_implementation_gate_failed" if package_failure else
            "candidate_comparison_failed" if candidate_failure else
            "frontier_implementation_gate_failed"
        )
        store.log_event(sid, event, {"detail": str(e)})
        manager.transition(session, SessionStatus.composing)
        session.final = FinalAnswer(
            answer=(
                "The run was stopped before any model wrote the deliverable: the "
                f"task asks for sourced research and none could be retrieved ({e}). "
                "Answers from model memory are not passed off as research. No file "
                "was delivered."
                if research_failure else
                "The run was stopped because the compact assembly template did not "
                "satisfy its explicit manifest contract. No file was delivered."
                if assembly_failure else
                "The run was stopped because one or more exact package outputs did not "
                "complete after primary authoring and bounded distinct-author recovery. "
                "Successful sibling work "
                "was not relabeled or substituted for the missing output, and no file "
                "was delivered."
                if package_failure else
                "The best-of-all run could not produce at least two comparable "
                "complete candidates and finish a blind selection. It did not "
                "silently fall back to a single lead-authored result, and no file "
                "was delivered."
                if candidate_failure else
                f"The run was stopped before delivery: {e}. It was not silently "
                "replaced by a weaker candidate or counted later as a judge. No "
                "file was delivered."
            ),
            confidence="low",
            assumptions=[],
            risks_unresolved=list(session.unresolved),
            next_action=(
                "Check that web search is enabled and reachable and rerun, "
                "or reword the task if it does not need outside sources."
                if research_failure else
                "Resume or rerun so the owner can emit one compact manifest template."
                if assembly_failure else
                "Retry the failed package; missing outputs will be assigned independently "
                "to enabled authors under one accountable owner, without a default "
                "wall-clock cutoff."
                if package_failure else
                "Retry Best-of-all after checking the missing candidate authors, or "
                "choose Focused/Planned build if one product cannot be represented "
                "as a single comparable artifact."
                if candidate_failure else
                "Resume or rerun so the named frontier owner can finish the code."
            ),
        )
        manager.transition(session, SessionStatus.failed)
        store.log_event(sid, "final_composed", session.final.model_dump())
        store.save_session(session)
        return session
    except BudgetExceeded as e:
        lead_failed = True
        session.stop_reason = f"budget exhausted: {e}"
        session.unresolved.append(session.stop_reason)
        store.log_event(sid, "budget_exhausted", {"detail": str(e)})
    except AgentError as e:
        lead_failed = True
        session.stop_reason = f"agent error: {e}"
        session.unresolved.append(session.stop_reason)
        store.log_event(sid, "agent_error", {"detail": str(e)})
    except ApprovalRequired as e:
        session.stop_reason = "human approval needed"
        store.log_event(sid, "paused_for_approval", e.approval.model_dump())
        manager.transition(session, SessionStatus.awaiting_approval)
        return session

    # 7b. Governed action execution: collect the lead's artifact proposals, gate
    # every action on a human approval, execute approved ones. If the task should
    # produce files but the lead only described them, materialize each file with a
    # focused single-file call.
    _collect_proposals(session, store)
    if not _has_proposals(session) and cls.produces_output:
        # A healthy lead authors the files it described — WHOLE files, so it
        # needs the lead's long timeout, not the composer's 120s. But if the lead
        # already timed out/errored, re-calling it just burns another timeout, so
        # skip straight to salvage.
        if lead and lead.active and not lead_failed:
            _materialize_artifacts(session, lead_call, store)
        # Still nothing? Recover a complete file a panelist wrote inline, so a
        # lead failure delivers that work instead of shipping nothing.
        if not _has_proposals(session):
            _salvage_from_panel(session, store)
    # Free council-space actions first (writes/edits/tests — never pause), so
    # the goal loop can repair failing tests BEFORE anything is delivered.
    if _execute_actions(session, manager, governance, store, promotes=False):
        return session

    # A large single-file artifact can exceed one model response and be cut off.
    # Finish it from where it stopped (append) instead of re-drafting — the old
    # failure mode that produced empty/partial HTML over and over.
    package_owner = next(
        (m for m in council.members if m.role == Role.panelist and m.active
         and m.agent == session.work_package_owner), None)
    artifact_author = package_owner or lead
    artifact_call = owner_repair_call if package_owner else lead_call
    if artifact_author and artifact_author.active:
        _complete_truncated_artifacts(session, artifact_call, artifact_author, store)
        # Package failures return to the package owner; ordinary sessions retain
        # the lead repair path.
        if _run_test_fix_loop(session, manager, governance, store, artifact_author,
                              call, artifact_call):
            return session

    # Safety net: a follow-up that revised an already-delivered file but omitted
    # its PROMOTE line would otherwise strand the update in the sandbox (the
    # user's file keeps the old version). Fill in the missing promote — still
    # gated by the same approval — so 'modify this' follow-ups actually land.
    _ensure_redelivery_promotes(session, store)
    _suppress_package_promotes(session, store)

    # DELIVERY GATE — verify BEFORE anything is promoted. Files are on disk in
    # the sandbox by now; this checks each one exists, is complete, AND actually
    # RUNS (a web file is executed headless). A file that fails is caught HERE:
    # its promote is stripped so it can NEVER reach the user's folder, and the
    # run reports honest failure instead of a false success. The old order
    # verified AFTER the promote already shipped — which let a black-screen file
    # be delivered and reported high-confidence. Never again.
    _needs_file = _requires_file_output(session)
    _has_file_actions = any(a.kind in _FILE_OUTPUT_KINDS for a in session.proposed_actions)
    verified = True
    if _needs_file or _has_file_actions:
        verified = _verify_artifact_outputs(session, store, require_file=_needs_file)
        orchestrator_failure = next(
            (
                action for action in reversed(session.proposed_actions)
                if action.status == "failed"
                and action.failure_layer == "orchestrator"
            ),
            None,
        )
        # Coordinator-discovered failures get their own repair state machine.
        # Do not send an author into a futile repair loop when the failure is an
        # external immutable-input conflict; changing the artifact cannot repair
        # a dependency that disappeared or was changed by somebody else.
        external_conflict = any(
            marker in issue.lower() for issue in session.unresolved
            for marker in ("accepted dependency changed", "accepted dependency disappeared",
                           "runtime dependency changed since acceptance")
        )
        if not verified and external_conflict:
            session.unresolved.append(
                "artifact repair skipped: verification failure is an external dependency conflict")
            store.log_event(sid, "artifact_repair_skipped", {"reason": "external_dependency_conflict"})
        if not verified and orchestrator_failure is not None:
            store.log_event(
                sid,
                "artifact_repair_skipped",
                {
                    "reason": "orchestrator_capability_contract",
                    "action_id": orchestrator_failure.action_id,
                    "action_kind": orchestrator_failure.kind,
                    "error": orchestrator_failure.error,
                },
            )
        # A missing BINARY deliverable is not an authoring defect — the bytes on
        # disk may be perfect. What is missing is the governed step that RUNS
        # them, so ask for that BEFORE the generic repair path, which can only
        # return one replacement ARTIFACT and would rewrite the generator forever
        # without ever producing the file. Terminates because every pass must add
        # a build_artifact proposal, and the helper refuses past the attempt cap.
        while (not verified and not external_conflict
               and orchestrator_failure is None
               and _missing_deliverable_formats(session)):
            builds_before = sum(
                1 for a in session.proposed_actions if a.kind == "build_artifact")
            # A build that ran and produced nothing has tested THIS candidate,
            # not the task. Spend the free retry (another seat's generator,
            # already written and already paid for) before spending a model
            # call repairing the one that just failed.
            if (any(a.kind == "build_artifact" and a.status == "failed"
                    for a in session.proposed_actions)
                    and _try_next_candidate(session, store)):
                if _execute_actions(
                        session, manager, governance, store, promotes=False):
                    return session
                verified = _verify_artifact_outputs(
                    session, store, require_file=_needs_file)
                if verified:
                    break
            if _repair_missing_deliverable(
                session, manager, governance, store, supervised_repair_call):
                return session  # paused for the build approval; resume re-enters here
            if sum(1 for a in session.proposed_actions
                   if a.kind == "build_artifact") == builds_before:
                break  # nothing was even proposed — fail honestly rather than spin
            verified = _verify_artifact_outputs(session, store, require_file=_needs_file)
        # Rewriting the generator cannot conjure a deliverable that was never
        # built, so the generic author repair stays out of that case.
        while (not verified and not external_conflict
               and orchestrator_failure is None
               and not _missing_deliverable_formats(session)
               and session.artifact_repair_attempts
               < config.MAX_ARTIFACT_REPAIR_ATTEMPTS):
            if not _repair_artifact_failure(
                session, manager, governance, store, supervised_repair_call):
                break
            verified = _verify_artifact_outputs(session, store, require_file=_needs_file)
    if not verified:
        session.proposed_actions = [a for a in session.proposed_actions if a.kind != "promote"]
        session.outcome = "failed_verification"
        missing_output = bool(
            _needs_file
            and not _has_executed_file_mutation(session)
            and not session.files_changed
        )
        # Distinct from both cases below: files were written and they are fine,
        # but none of them is the deliverable the user named. Saying "no file was
        # written" here would be false and would send the user chasing the wrong
        # problem.
        missing_formats = _missing_deliverable_formats(session)
        if orchestrator_failure is not None:
            detail = (
                f"orchestrator capability contract failed for "
                f"{orchestrator_failure.kind}: {orchestrator_failure.error}"
            )
            if detail not in session.unresolved:
                session.unresolved.append(detail)
            session.quality_gate = {
                "verdict": "FAIL",
                "stage": "orchestrator_capability_contract",
                "detail": detail,
                "action_id": orchestrator_failure.action_id,
            }
            session.stop_reason = detail
            store.log_event(
                sid,
                "orchestrator_contract_gate_failed",
                {"action_id": orchestrator_failure.action_id,
                 "action_kind": orchestrator_failure.kind,
                 "detail": orchestrator_failure.error},
            )
        elif missing_formats and not missing_output:
            wanted = ", ".join(f".{fmt}" for fmt in missing_formats)
            detail = (
                f"the task asked for a {wanted} deliverable and no {wanted} file was "
                "produced; only the source that would generate it exists"
            )
            if detail not in session.unresolved:
                session.unresolved.append(detail)
            session.quality_gate = {
                "verdict": "FAIL",
                "stage": "deliverable_format",
                "detail": detail,
            }
            session.stop_reason = f"deliverable missing: no {wanted} file was produced"
            store.log_event(sid, "deliverable_format_gate_failed",
                            {"formats": missing_formats})
        elif missing_output:
            detail = (
                "required output task completed without an executed write_file, "
                "edit_file, or promote action"
            )
            if detail not in session.unresolved:
                session.unresolved.append(detail)
            session.quality_gate = {
                "verdict": "FAIL",
                "stage": "required_output",
                "detail": detail,
            }
            session.stop_reason = "required output missing; no file was written or delivered"
            store.log_event(sid, "required_output_gate_failed", {"detail": detail})
        else:
            session.stop_reason = "artifact verification failed; no file was delivered"
        manager.transition(session, SessionStatus.composing)
        if orchestrator_failure is not None:
            failure_answer = (
                "The run stopped because the coordinator and its capability "
                "catalogue disagreed. The artifact author was not retried because "
                "rewriting user output cannot repair an orchestration contract."
            )
            failure_next = (
                "Repair the named coordinator capability contract, then replay "
                "the preserved build from the accepted inputs."
            )
        elif missing_formats and not missing_output:
            wanted = ", ".join(f".{fmt}" for fmt in missing_formats)
            failure_answer = (
                f"The run failed artifact verification: this task's deliverable is a "
                f"{wanted} file and none was produced. Source that would generate it "
                "may exist, but a generator is not the deliverable — nothing ran it, "
                "so there is no file to deliver and this is not reported as a success."
            )
            failure_next = (
                f"Rerun and require an approved BUILD that actually produces the "
                f"{wanted} file (the council can only type text, so a build is the "
                "only way it lands)."
            )
        elif missing_output:
            failure_answer = (
                "The run failed artifact verification because it did not produce "
                "or modify the requested file. No write or edit action completed, "
                "so no deliverable exists and this is not reported as a success."
            )
            failure_next = (
                "Retry with an available implementation author and require an "
                "executed file write or edit before accepting the result."
            )
        else:
            failure_answer = (
                "The run failed artifact verification: the produced file is "
                "missing, incomplete, or does NOT RUN (it threw on load), so it "
                "was NOT delivered and this is NOT reported as a success. See the "
                "unresolved risks below."
            )
            failure_next = "Fix the file so it runs, then rerun the task."
        session.final = FinalAnswer(
            answer=failure_answer,
            confidence="low",
            assumptions=[],
            risks_unresolved=list(session.unresolved),
            next_action=failure_next,
        )
        if not session.turns:
            session.turns.append({"role": "user", "text": session.task.text})
        session.turns.append({"role": "council", "text": session.final.answer})
        # ``done`` means a successful, usable result everywhere else in the UI
        # and API.  A verified failure is terminal, but it is not done.
        manager.transition(session, SessionStatus.failed)
        store.log_event(sid, "final_composed", session.final.model_dump())
        store.save_session(session)
        return session

    # The file runs, but its own tests do not pass. That is a known failure, not
    # an unresolved risk to mention beside a success.
    failed_runs = [a for a in _failing_tests(session) if a.status == "executed"]
    if failed_runs:
        commands = ", ".join(dict.fromkeys(f"`{a.filename}`" for a in failed_runs))
        store.log_event(sid, "failing_tests_blocked_delivery",
                        {"commands": [a.filename for a in failed_runs]})
        session.stop_reason = "tests failed; no file was delivered"
        return _finish_undelivered(
            session, manager, store,
            f"The tests for this work still fail ({commands}), so it was NOT "
            "delivered and this is not reported as a success. The files are still "
            "in the session sandbox.\n\n"
            + (_tests_failed(failed_runs[-1]) or "")[-1500:],
            "Reply with how to proceed, or rerun the task.",
        )

    # Deterministic gates have passed. Before ANY of it crosses into the user's
    # folder, one model that did not write it reads it — the "one to do, one to
    # check" floor, on every route. Runs before the promote so its verdict is
    # part of what the human sees when they approve.
    _review_deliverable(
        session, council, registry, store,
        [a for a in session.proposed_actions
         if a.kind in _FILE_OUTPUT_KINDS and a.status == "executed"
         and a.result_path and a.role != Role.panelist],
    )

    # A FAIL that two independent seats agree on stops the file here. It used to
    # only cap the reported confidence while the deliverable shipped regardless,
    # which is how a run that produced the wrong KIND of artifact still reached
    # the user's folder. Nothing is deleted — the work stays in the sandbox for
    # a follow-up — it simply is not promoted and is not called a success.
    review = session.review or {}
    if (config.REVIEW_BLOCKS_DELIVERY and review.get("verdict") == "fail"
            and review.get("confirmed")):
        reviewer = review.get("reviewer", "an independent seat")
        confirmer = review.get("confirmer")
        who = f"{reviewer} and {confirmer}" if confirmer else reviewer
        store.log_event(sid, "review_blocked_delivery",
                        {"reviewer": reviewer, "confirmer": confirmer,
                         "findings": review.get("findings", [])})
        return _finish_undelivered(
            session, manager, store,
            (f"Two independent reviewers ({who}) rejected" if confirmer else
             f"The independent reviewer ({who}) rejected")
            + " this deliverable, so "
            "it was NOT delivered and this is not reported as a success. The "
            "work is still in the session sandbox; see the unresolved risks "
            "below for what was found.",
            "Address the review findings and rerun, or reply in this session "
            "to have the council revise the file in place.",
        )

    # Verified — NOW deliver (the one approval gate) and, if the destination is
    # unknown, ask the delivery-target question.
    _ensure_deliverable_promotes(session, store)
    if _execute_actions(session, manager, governance, store):
        return session  # paused in awaiting_approval / awaiting_input

    # 10. Final response
    # Before anything is summarised: if this task asked for research and no
    # lookup happened, the result is recall, and the run has to say so.
    _research_provenance_note(session, store)
    manager.transition(session, SessionStatus.composing)
    # A task that produced verified file artifacts gets a FAST, deterministic
    # summary built from the lead's own rationale + a real file manifest — no
    # second model call. This both halves latency for builds AND removes a whole
    # class of bugs (a summarizer fed a 12KB file would echo/continue it). The LLM
    # summarizer is reserved for pure-answer tasks (questions/research) where
    # synthesis genuinely adds value.
    delivered = [a for a in session.proposed_actions
                 if a.kind in _FILE_OUTPUT_KINDS and a.status == "executed" and a.result_path]
    # Deterministic manifest ONLY for genuine output/build tasks. A question or
    # research task that incidentally saved a file still gets real LLM synthesis
    # (its analysis would otherwise be lost — it lives in the deliberation, not in
    # a file manifest).
    if delivered and cls.produces_output:
        session.final = _build_summary_final(session, delivered)
        store.log_event(sid, "build_summary", {"files": [a.filename for a in delivered]})
    else:
        # For a pure-answer task, a substantial lead DONE-synthesis IS the
        # answer — deterministic, one call saved, nothing lost in
        # re-compression. Thin/CONTINUE/absent syntheses get real composition.
        session.final = _synthesis_final(session) if not cls.produces_output else None
        if session.final is not None:
            store.log_event(sid, "synthesis_final", {"chars": len(session.final.answer)})
        else:
            try:
                session.final = compose(session, council, compose_call)
            except AgentInputRequired as e:
                return _pause_for_input(session, manager, store, e, purpose="compose")
    return _finish_composed(session, manager, council, registry, store)


def _finish_composed(
    session: Session, manager: SessionManager, council: Council,
    registry: AgentRegistry, store: LogStore,
) -> Session:
    """Check the composed answer, then record what the run really achieved."""
    sid = session.session_id
    nothing_usable = session.final.partial and not session.final.authors
    # An answer-only run has no file to check before delivery, so its check runs
    # HERE, on the composed answer. Skipping it left every question and research
    # task with exactly one model and nothing verifying it — the precise gap the
    # "one does, one checks" floor was meant to close.
    if not nothing_usable and not session.review:
        _review_deliverable(session, council, registry, store, [],
                            answer=session.final.answer or "")

    # Record this turn in the conversation: the human's message (the original task
    # on turn one; on a follow-up it was appended by continue_session) and the
    # council's conclusion. The human can now respond and keep the thread going.
    # An independent FAIL cannot be reported as an unqualified success. A
    # rejected ANSWER is still shown — withholding the analysis helps nobody and
    # no file is crossing into the user's folder — but it is surfaced, capped,
    # and not recorded as a success.
    rejected = False
    if session.final and (session.review or {}).get("verdict") == "fail":
        session.final.confidence = "low"
        reviewer = session.review.get("reviewer", "an independent seat")
        rejected = bool(session.review.get("confirmed"))
        confirmer = session.review.get("confirmer")
        who = f"{reviewer} and {confirmer}" if rejected and confirmer else reviewer
        verb = "did NOT pass" if rejected else "raised unresolved concerns about"
        note = (f"\n\nIndependent review by {who} {verb} this "
                "result — see the unresolved risks below.")
        if note.strip() not in (session.final.answer or ""):
            session.final.answer = (session.final.answer or "") + note
        session.final.risks_unresolved = list(session.unresolved)
        store.log_event(sid, "review_failed_confidence_capped",
                        {"reviewer": reviewer, "confirmed": rejected,
                         "findings": session.review.get("findings", [])})
    _disclose_unchecked(session)
    if not session.turns:
        session.turns.append({"role": "user", "text": session.task.text})
    session.turns.append({"role": "council", "text": session.final.answer})
    session.outcome = (
        "failed_verification" if rejected else
        "failed" if nothing_usable else
        "partial" if session.final.partial else
        "succeeded"
    )
    manager.transition(
        session, SessionStatus.failed if nothing_usable else SessionStatus.done)
    store.log_event(sid, "final_composed", session.final.model_dump())
    store.save_session(session)
    return session


def _finish_undelivered(
    session: Session, manager: SessionManager, store: LogStore,
    answer: str, next_action: str,
) -> Session:
    """End a run whose files exist but failed a check: nothing is promoted."""
    session.final = FinalAnswer(
        answer=answer, confidence="low", assumptions=[],
        risks_unresolved=list(session.unresolved), next_action=next_action,
    )
    if not session.turns:
        session.turns.append({"role": "user", "text": session.task.text})
    session.turns.append({"role": "council", "text": answer})
    session.outcome = "failed_verification"
    manager.transition(session, SessionStatus.failed)
    store.log_event(session.session_id, "final_composed", session.final.model_dump())
    store.save_session(session)
    return session


def _disclose_unchecked(session: Session) -> None:
    """A check that did not happen is stated, and the result is not 'high'."""
    notes = []
    if (session.review or {}).get("verdict") == "skipped":
        notes.append(f"no other model checked this result: {session.review.get('reason')}")
    notes.extend(
        f"tests were not run ({a.filename}): {a.error or 'not approved'}"
        for a in session.proposed_actions
        if a.kind == "run_tests" and a.status in ("failed", "denied")
        and not a.args.get("superseded")
    )
    read = {a.filename for a in session.proposed_actions
            if a.kind == "read_file" and a.status == "executed"}
    for attachment in session.attachments:
        parts = attachment.get("parts") or []
        unread = [p for p in parts if p not in read]
        if unread:
            notes.append(
                f"{attachment['name']} is long ({attachment['chars']:,} characters) and "
                f"{len(unread)} of its {len(parts) + 1} parts were not read")
    for note in notes:
        if note not in session.unresolved:
            session.unresolved.append(note)
        if note not in session.final.risks_unresolved:
            session.final.risks_unresolved.append(note)
    if notes and session.final.confidence == "high":
        session.final.confidence = "medium"


def _parse_proposals(sid: str, text: str, role: Role = Role.implementer,
                     author: Optional[str] = None) -> list[ProposedAction]:
    actions = _parse_proposals_impl(sid, text, role)
    if author:
        for action in actions:
            action.authors = [author]
    return actions


def _append_proposals(session: Session, store: LogStore, actions: list[ProposedAction]) -> None:
    for action in actions:
        session.proposed_actions.append(action)
        store.log_event(
            session.session_id, "action_proposed",
            {"action_id": action.action_id, "kind": action.kind, "filename": action.filename},
        )


def _collect_proposals(session: Session, store: LogStore) -> None:
    """Turn the lead's final draft into ProposedActions (loop step 7b).
    Idempotent: not re-collected on resume — guarded on LEAD/implementer-
    authored proposals already existing. Proposals captured from DELEGATED
    talents (stamped with the talent's role) deliberately don't trip the
    guard: the lead's own draft still needs collecting, or its PROMOTE lines
    would be dropped exactly when a talent authored the files."""
    if any(a.role in (Role.lead, Role.implementer) for a in session.proposed_actions
           if a.kind in ("write_file", "edit_file", "run_tests", "build_artifact", "promote")):
        return
    draft = next(
        (c for c in reversed(session.contributions) if c.role in (Role.lead, Role.implementer)),
        None,
    )
    if draft is None:
        return
    _append_proposals(session, store, _parse_proposals(
        session.session_id, draft.content, author=draft.agent))


def _ensure_redelivery_promotes(session: Session, store: LogStore) -> None:
    """Safety net: when a DESTINATION IS DECLARED (established_root set — it
    only ever comes from the user naming a path in the task or answering the
    where-should-this-go question), every authored deliverable gets a promote
    proposal even if the lead omitted its PROMOTE line. Live failure this
    guards against: a greenfield build wrote a verified centipede.html to the
    sandbox, reported success — and the user's explicitly named folder stayed
    EMPTY, because the old rule only auto-promoted files that already existed
    there (impossible on a first delivery). Still human-gated: this proposes
    the promote; nothing lands without the approval click. Panel-seat drafts
    (advisory, namespaced) are never promoted. Idempotent — files already
    PROMOTED (or auto-filled on a prior resume) are skipped."""
    if session.delivery_mode == "final_batch":
        return
    if not (session.established_root or session.delivery_root):
        return
    authored = [a.filename for a in session.proposed_actions
                if a.kind in ("write_file", "edit_file") and a.filename
                and a.role != Role.panelist]
    if not authored:
        return
    already = {a.filename for a in session.proposed_actions
               if a.kind == "promote" and a.filename}
    missing: list[ProposedAction] = []
    seen: set[str] = set()
    for fn in authored:
        if fn in already or fn in seen:
            continue
        seen.add(fn)
        missing.append(ProposedAction(
            session_id=session.session_id, kind="promote",
            role=Role.implementer, filename=fn, args={"filename": fn}))
    if missing:
        _append_proposals(session, store, missing)
        store.log_event(session.session_id, "promote_autofilled",
                        {"files": [a.filename for a in missing]})


# Filenames mentioned anywhere (main.py, requirements.txt) — used to recover the
# intended file set when the implementer described files instead of emitting them.
_FILENAME_RE = re.compile(
    r"\b([\w\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb|php|c|cpp|h|hpp|cs|md|txt|"
    r"json|ya?ml|toml|ini|cfg|csv|html|css|scss|sh|bat|ps1|sql))\b",
    re.IGNORECASE,
)


def materialize_prompt(session: Session, filename: str) -> str:
    return (
        f"Task: {_execution_task(session)}\n"
        f"{_GOVERNANCE_CONTEXT}"
        f"Output the COMPLETE contents of the file '{filename}' and NOTHING else: no "
        "explanation, no commentary, no markdown code fences — just the raw file body, "
        "ready to save verbatim, consistent with the agreed design below.\n"
        f"Agreed design / context:\n{_recent_context(session, limit=6)}"
    )



def _intended_filenames(session: Session) -> list[str]:
    """The files this task means to produce: explicit ARTIFACT names first, then
    any filename-like tokens in the lead's draft and the task text. Fallback for
    revision follow-ups: a task like 'slow the ghosts down' names no file and a
    flubbed lead draft may name none either — but the file being revised sits in
    the established folder and the panel discussed it by name all round.
    Established files mentioned in at least two contributions are the intended
    targets (the two-mention bar keeps a stray one-off reference — e.g. a seat
    recalling an earlier run's mistaken artifact — out)."""
    draft = next(
        (c for c in reversed(session.contributions) if c.role in (Role.lead, Role.implementer)),
        None,
    )
    text = "\n".join([
        draft.content if draft else "", _requested_names_text(session),
        *(a["name"] for a in session.attachments if a.get("kind") == "text"),
    ])
    # the coordinator's own copies of a long attachment are never outputs
    seen: set[str] = {p.lower() for a in session.attachments for p in a.get("parts") or []}
    out: list[str] = []
    for m in list(_ARTIFACT_MARKER.finditer(text)) + list(_FILENAME_RE.finditer(text)):
        name = m.group(1).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    if out or not session.established_root:
        return out[: config.MAX_ARTIFACT_FILES]
    try:
        delivered = [p.name for p in Path(session.established_root).iterdir() if p.is_file()]
    except (OSError, ValueError):
        return []
    bodies = [(c.content or "").lower() for c in session.contributions]
    mentioned = [(sum(1 for b in bodies if name.lower() in b), name) for name in delivered]
    return [name for n, name in sorted(mentioned, reverse=True)
            if n >= 2][: config.MAX_ARTIFACT_FILES]


# A panelist pastes the whole file inside a ```fence (they're told NOT to emit
# ARTIFACT blocks — only the lead materializes). This recovers that body.
_FENCE_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)\n?```", re.S)



def _salvage_filename(session: Session, block: str, full_text: str) -> str:
    """Pick a filename for a salvaged panel artifact: an intended name of the
    right type, else a filename the panelist named in prose ('save as X'), else a
    type default."""
    head = block.lstrip()[:400].lower()
    is_html = "<!doctype" in head or "<html" in head
    for n in _intended_filenames(session):
        if not is_html or n.lower().endswith((".html", ".htm")):
            return _basename(n)
    pat = (r"\b([\w.\-/\\]+\.html?)\b" if is_html
           else r"\b([\w.\-/\\]+\.(?:js|mjs|css|py|json|svg|txt|md))\b")
    m = re.search(pat, full_text, re.IGNORECASE)
    if m:
        return _basename(m.group(1))
    return "index.html" if is_html else "output.txt"


def _target_is_html(session: Session) -> bool:
    """Does this task deliver an HTML file? True if an intended name ends in
    .html, the established folder already holds one (a revision), or the task
    explicitly says so. Used to reject non-file snippets during salvage."""
    if any(n.lower().endswith((".html", ".htm")) for n in _intended_filenames(session)):
        return True
    root = session.established_root
    if root:
        try:
            if any(p.suffix.lower() in (".html", ".htm") for p in Path(root).glob("*.htm*")):
                return True
        except OSError:
            pass
    return ".html" in _execution_task(session).lower()


def _is_complete_file(raw: str, want_html: bool) -> bool:
    """A salvageable block must be a WHOLE file, not a patch/snippet. Panelists
    giving revision advice paste fragments ('add this function') — those must
    never be shipped. For an HTML target, require a full document; otherwise
    require a complete-looking HTML doc or a substantial standalone block."""
    low = raw.strip().lower()
    complete_html = ("<!doctype html" in low or "<html" in low) and "</html>" in low
    if want_html:
        return complete_html
    return complete_html or len(raw.strip()) >= 1500


def _best_panel_artifact(session: Session):
    """The largest COMPLETE file any panelist pasted in a code fence, cleaned.
    Snippets/patches are rejected so a lead failure never ships a fragment.
    Returns (agent, filename, body) or None."""
    want_html = _target_is_html(session)
    best = None
    for c in session.contributions:
        if c.role != Role.panelist or not c.content:
            continue
        for m in _FENCE_BLOCK_RE.finditer(c.content):
            raw = m.group(1)
            if not _is_complete_file(raw, want_html):
                continue
            fn = _salvage_filename(session, raw, c.content)
            body = _clean_artifact_body(raw, fn)
            if len(body.strip()) < 800:  # a real single-file deliverable, not a stub
                continue
            if best is None or len(body) > len(best[2]):
                best = (c.agent, fn, body)
    return best


def _salvage_from_panel(session: Session, store: LogStore) -> None:
    """Last-resort recovery when the lead failed to produce a file (timed out or
    errored). Panelists routinely paste the entire, working file inline; extract
    the best one and propose writing + promoting it, so a lead failure delivers
    that work instead of shipping nothing."""
    art = _best_panel_artifact(session)
    if not art:
        return
    agent_name, filename, body = art
    sid = session.session_id
    _append_proposals(session, store, [
        ProposedAction(session_id=sid, kind="write_file", role=Role.implementer,
                       filename=filename, content=body, authors=[agent_name],
                       args={"filename": filename, "content": body}),
        ProposedAction(session_id=sid, kind="promote", role=Role.implementer,
                       filename=filename, args={"filename": filename}),
    ])
    session.unresolved.append(
        f"lead produced no file; salvaged a complete artifact from panel seat "
        f"'{agent_name}' ({filename}, {len(body)} chars)")
    store.log_event(sid, "panel_artifact_salvaged",
                    {"agent": agent_name, "filename": filename, "chars": len(body)})


# ---------------------------------------------------------------------------
# Best-of-N: every panel seat authors a complete candidate; independent judges
# score them blindly; the highest-scoring FILE ships (a real model's code, not
# a lead re-author). Owner directive 2026-07-05.
# ---------------------------------------------------------------------------
def _collect_candidates(session: Session) -> list[dict]:
    """The complete candidate files panel seats authored (captured namespaced
    as '<agent>__<base>'). One entry per namespaced file: {agent, base,
    namespaced, content}. The agent comes from the filename prefix — the
    capture stamps role=panelist, not the origin model."""
    seen: dict[str, dict] = {}
    for a in session.proposed_actions:
        if a.kind != "write_file" or a.role != Role.panelist:
            continue
        fn = a.filename or ""
        if "__" not in fn or not (a.content or "").strip():
            continue
        agent, base = fn.split("__", 1)
        seen[fn] = {"agent": agent, "base": base, "namespaced": fn, "content": a.content}
    return list(seen.values())


def _norm_base(name: str) -> str:
    """Grouping key that collapses COSMETIC filename differences so candidates for
    the same single-file deliverable compete together even when models disagree on
    separators or case — spaceinvaders.html, space-invaders.html and
    space_invaders.html are one deliverable, not three. The extension is kept so
    genuinely different outputs (game.html vs styles.css) still separate. (Live:
    six Space Invaders candidates fractured 2/2/2 by these three spellings and
    only ONE group of 2 was ever judged — the other four were silently dropped.)"""
    b = _basename(name).lower()
    stem, dot, ext = b.rpartition(".")
    if not dot:
        stem, ext = b, ""
    stem = re.sub(r"[^a-z0-9]", "", stem) or stem
    return f"{stem}.{ext}" if ext else stem


def _dominant_base_group(session: Session, candidates: list[dict]) -> list[dict]:
    """Candidates for ONE deliverable. Seats disagree on the filename (live:
    index.html vs centipede.html vs centipede_clone.html for the same game), so
    group by NORMALIZED base name and take the most-agreed group — preferring a
    base that matches a file already in the established folder (a revision's name)."""
    groups: dict[str, list[dict]] = {}
    for c in candidates:
        groups.setdefault(_norm_base(c["base"]), []).append(c)
    established = set()
    if session.established_root:
        try:
            established = {p.name.lower() for p in Path(session.established_root).iterdir()
                          if p.is_file()}
        except OSError:
            pass
    return max(groups.values(), key=lambda g: (
        any(_basename(c["base"]).lower() in established for c in g),  # revision target wins
        len(g),                                                       # most candidates
        sum(len(c["content"]) for c in g),                           # most total content
    ))


def _candidate_pool(session: Session, candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    """(judged, dropped). Best-of-N gives each seat ONE complete candidate for
    the SAME single deliverable, and seats routinely NAME it differently — a
    task may even invite an author-chosen title ("name it to fit the series").
    Differently-named SINGLE files are alternative takes on the one deliverable,
    not different deliverables, so JUDGE THEM ALL and let the blind vote pick
    (the winner ships under its own name). Dropping the minority filename group
    here is what silently discarded 3 of 5 legitimate story candidates — one of
    the dropped names was the eventual winner's rival, and better drafts than the
    judged pair sat in the dropped group.

    Only when a seat produced MULTIPLE files (a genuine multi-file project, where
    a filename is a meaningful identity — game.html vs styles.css) do we fall
    back to the dominant-base group, which keeps one coherent deliverable set."""
    from collections import Counter
    per_agent = Counter(c["agent"] for c in candidates)
    if per_agent and max(per_agent.values()) == 1:
        return candidates, []  # single file per seat → every seat's take competes
    group = _dominant_base_group(session, candidates)
    return group, [c for c in candidates if c not in group]


def _judge_one(judge: CouncilMember, prompt: str, call: AgentCall, n: int) -> tuple:
    """One judge's blind read, fan-out-safe: (judge, scores, winner, defects,
    error). Only agent/budget failures are folded into the tuple; cancellation
    propagates."""
    try:
        # judges read every candidate in full — reading headroom, not the quick
        # per-seat default
        ans = call(judge, prompt, config.JUDGE_TIMEOUT)
    except (AgentError, BudgetExceeded) as e:
        return judge, {}, None, [], str(e)
    scores, winner, defs = rounds.parse_candidate_scores(ans.content, n)
    return judge, scores, winner, defs, None


def _score_candidates(session: Session, judges: list[CouncilMember], group: list[dict],
                      call: AgentCall, store: LogStore, source: str = ""):
    """Blind scoring: each judge sees every candidate's full body labeled
    'Candidate N' (author hidden), scores 0-JUDGE_SCORE_MAX on the criteria and
    names a winner. `source` (when the task named one) is the reference the output
    must match — injected so judges can weigh structural fidelity instead of
    scoring prose in a vacuum. Returns (ordered, agg_score, first_place_votes,
    defects, judge_count). Deterministic candidate order (by namespaced name) →
    blind but resume-stable, no RNG.

    Judges run in PARALLEL waves (each call reads the entire candidate corpus,
    so serial judging was the pipeline's single largest wall-clock block). A
    unanimous first wave with at least JUDGE_EARLY_STOP_MIN_VOTES real votes
    decides outright; only a split vote convenes the remaining judges."""
    ordered = sorted(group, key=lambda c: c["namespaced"])
    n = len(ordered)
    labeled = [(f"Candidate {i + 1}", c["content"], c.get("_runtime") or "") for i, c in enumerate(ordered)]
    # Each judge reads the candidates from a different starting point, so no
    # seat is always read first. The numbers stay the same for everyone.
    prompts = {
        judge.agent: rounds.score_candidates_prompt(
            session, labeled[k % n:] + labeled[:k % n], source)
        for k, judge in enumerate(judges)
    }
    # An author does not score or vote for its own file. With only two
    # candidates that would leave each scored by its rival alone, so both
    # judges' comparisons count in full there.
    own = {c["agent"]: i + 1 for i, c in enumerate(ordered)} if n > 2 else {}
    own_scores_dropped = {i + 1: 0 for i in range(n)}
    sid = session.session_id
    agg = {i + 1: 0 for i in range(n)}
    votes = {i + 1: 0 for i in range(n)}
    defects: dict[int, list[str]] = {i + 1: [] for i in range(n)}
    judged = 0

    def tally(results: list[tuple]) -> None:
        # runs on the coordinating thread after each wave — no locking needed
        nonlocal judged
        for judge, scores, winner, defs, error in results:
            if error is not None:
                store.log_event(sid, "judge_dropped", {"agent": judge.agent, "error": error[:120]})
                session.unresolved.append(f"judge '{judge.agent}' dropped during best-of-N scoring: {error}")
                continue
            if not scores and winner is None:
                continue
            judged += 1
            mine = own.get(judge.agent)
            if mine:
                own_scores_dropped[mine] += 1
                scores = {idx: s for idx, s in scores.items() if idx != mine}
                if winner == mine:
                    winner, defs = max(scores, key=scores.get, default=None), []
            for idx, s in scores.items():
                agg[idx] += s
            if winner:
                votes[winner] += 1
                defects[winner].extend(defs)
            store.log_event(sid, "candidate_scored",
                            {"judge": judge.agent, "scores": scores, "winner": winner})

    first, rest = judges[:config.JUDGE_FIRST_WAVE], judges[config.JUDGE_FIRST_WAVE:]
    if first:
        tally(_fan_out(session, first, lambda j: _judge_one(j, prompts[j.agent], call, n), "judge"))
    named = [i for i, v in votes.items() if v > 0]
    unanimous = (len(named) == 1 and votes[named[0]] == judged
                 and judged >= config.JUDGE_EARLY_STOP_MIN_VOTES)
    if rest and unanimous:
        store.log_event(sid, "judge_vote_early_stop",
                        {"winner": named[0], "votes": judged, "skipped": len(rest)})
    elif rest:
        tally(_fan_out(session, rest, lambda j: _judge_one(j, prompts[j.agent], call, n), "judge"))
    for idx, dropped in own_scores_dropped.items():
        if dropped and judged > dropped:  # same scale as candidates every judge scored
            agg[idx] = round(agg[idx] * judged / (judged - dropped))
    return ordered, agg, votes, defects, judged


def _candidate_rank(ordered: list[dict], agg: dict, votes: dict, i: int) -> tuple:
    """Score, then votes. A dead heat is settled by a content hash: file length
    rewarded padding, and list order always favoured the same seat."""
    return (agg[i + 1], votes[i + 1],
            hashlib.sha256(ordered[i]["content"].encode("utf-8")).hexdigest())


def _apply_reply_edits(content: str, reply: str, sid: str) -> tuple[str, int]:
    """Apply a reply's surgical EDIT blocks to `content` in-memory (unique-OLD →
    NEW), never a rewrite. Returns (content, edits_applied)."""
    applied = 0
    for a in _parse_proposals(sid, reply):
        if a.kind != "edit_file":
            continue
        old = (a.args.get("old") or "").replace("\r\n", "\n").replace("\r", "\n")
        new = (a.args.get("new") or "").replace("\r\n", "\n").replace("\r", "\n")
        norm = content.replace("\r\n", "\n")
        if old and norm.count(old) == 1:
            content = norm.replace(old, new, 1)
            applied += 1
    return content, applied


def _try_next_candidate(session: Session, store: LogStore) -> bool:
    """Replace a winner whose BUILD failed with the next-ranked candidate.

    Judges score a candidate by READING it. For a binary deliverable the only
    property that finally decides the run is whether it RUNS, and nothing knows
    that until the approved build executes. So a failed build is not
    automatically an authoring defect to repair -- it is often just this
    candidate, while four others sit unexecuted in the sandbox.

    A live run ended exactly there: five generators authored, the winner
    crashed on an import, the repair asked the same seat to fix the same file
    twice, and the run died having executed one candidate out of five.

    This costs no model call and needs no new approval. The winner ships to a
    fixed filename, so swapping the bytes lets the command the human already
    approved run again unchanged. Each candidate is offered at most once.
    """
    if not session.candidate_fallbacks and not session.candidate_fallback_groups:
        return False
    pool = {c.get("namespaced"): c for c in _collect_candidates(session)}
    while session.candidate_fallback_groups:
        group = session.candidate_fallback_groups.pop(0)
        candidates = [pool.get(name) for name in group]
        if not candidates or any(
                candidate is None
                or not (candidate.get("content") or "").strip()
                for candidate in candidates):
            continue
        agents = sorted({candidate.get("agent") for candidate in candidates})
        store.log_event(
            session.session_id,
            "candidate_fallback_group_shipped",
            {
                "agents": agents,
                "files": [candidate["base"] for candidate in candidates],
                "remaining_groups": len(session.candidate_fallback_groups),
                "reason": "the primary producer build failed",
            },
        )
        session.unresolved.append(
            "primary build failed; activated the council's atomic hot standby"
        )
        # Re-arm as 'proposed', never 'captured': _execute_actions only drives
        # proposed/approved actions, so a captured source or BUILD is silently
        # skipped and the standby never runs. A prior approval still matches
        # by action_id, so no new human decision is created.
        for action in session.proposed_actions:
            if action.kind == "build_artifact" and action.status == "failed":
                action.status = "proposed"
                action.error = ""
                action.failure_layer = ""
                action.args["candidate_failover"] = ",".join(agents)
        for candidate in candidates:
            _ship_winner(
                session, store, candidate["base"], candidate["content"],
                [candidate["agent"]],
            )
        store.save_session(session)
        return True
    while session.candidate_fallbacks:
        nxt = session.candidate_fallbacks.pop(0)
        cand = pool.get(nxt)
        if not cand or not (cand.get("content") or "").strip():
            continue
        base = _basename(cand["base"])
        store.log_event(session.session_id, "candidate_fallback_shipped",
                        {"agent": cand.get("agent"), "file": base,
                         "from": nxt, "remaining": len(session.candidate_fallbacks),
                         "reason": "the previous candidate's build did not produce the deliverable"})
        session.unresolved.append(
            f"build failed for the voted winner; shipped {cand.get('agent')}'s "
            f"candidate instead")
        # The previous rejection described a file that is no longer there.
        # Leaving it 'failed' would feed _repair_missing_deliverable a stale
        # error and send the next round chasing a defect this candidate may
        # not have -- the exact trap that made a repair round re-propose an
        # install for a wrong-import crash.
        for a in session.proposed_actions:
            if a.kind == "build_artifact" and a.status == "failed":
                a.status = "proposed"
                a.error = ""
                a.failure_layer = ""
                a.args["candidate_failover"] = cand.get("agent")
        _ship_winner(session, store, base, cand["content"], [cand["agent"]])
        store.save_session(session)
        return True
    return False


def _ship_winner(session: Session, store: LogStore, base: str, content: str,
                 authors: list[str]) -> None:
    """Propose write+promote of the chosen file (delivery still gated by the
    human approval and the runtime verification).

    Panel candidates deliberately use basename-only scratch names so competing
    seats cannot create arbitrary directory trees.  A goal's accepted contract
    is different: its one required output may be ``src/app.js``.  Restore that
    exact, already-validated relative path for the final write/promote; otherwise
    a candidate could visibly succeed while delivery silently landed at
    ``app.js`` and the next milestone read the wrong file.
    """
    sid = session.session_id
    filename = base
    if (session.materialization_plan
            and session.materialization_plan.mode == MaterializationMode.build
            and len(session.materialization_plan.producing_files) == 1):
        producer = session.materialization_plan.producing_files[0]
        if Path(producer).suffix.lower() == Path(base).suffix.lower():
            filename = producer
    if len(session.required_files) == 1:
        required = session.required_files[0]
        if Path(required).suffix.lower() == Path(base).suffix.lower():
            filename = required
    content = _clean_artifact_body(content, filename)
    existing = next(
        (action for action in reversed(session.proposed_actions)
         if (action.kind == "write_file" and action.role != Role.panelist
             and action.filename.replace("\\", "/") == filename.replace("\\", "/"))),
        None,
    )
    if existing is not None:
        # Replace the already ordered source action in place so it executes
        # before the reset BUILD action. Appending a new write after BUILD made
        # the supposed fallback rerun the broken producer first.
        existing.content = content
        existing.args["content"] = content
        existing.authors = list(authors)
        existing.status = "proposed"
        existing.error = ""
        existing.failure_layer = ""
        if not any(
            action.kind == "promote" and action.filename == filename
            for action in session.proposed_actions
        ):
            _append_proposals(session, store, [
                ProposedAction(
                    session_id=sid, kind="promote", role=Role.implementer,
                    filename=filename, args={"filename": filename},
                )
            ])
        return
    _append_proposals(session, store, [
        ProposedAction(session_id=sid, kind="write_file", role=Role.implementer,
                       filename=filename, content=content, authors=list(authors),
                       args={"filename": filename, "content": content}),
        ProposedAction(session_id=sid, kind="promote", role=Role.implementer,
                       filename=filename, args={"filename": filename}),
    ])


def _chair_finish(session: Session, ordered: list[dict], agg: dict, votes: dict,
                  defects: dict, wi: int, call: AgentCall, store: LogStore,
                  source: str = "", governance: Optional[Governance] = None,
                  ) -> tuple[int, str, int, str, Optional[IntegrationProposal]]:
    """The strong CODIFIER's SINGLE finishing pass, replacing the old chair
    review → fix pass → integration review chain (three serial calls, each
    re-reading the same candidate bodies): in one reply it RATIFIES the vote's
    winner or OVERRIDES to the runner-up, fixes the chosen file with surgical
    EDIT blocks, and — when integration review is on — decides whether a
    cross-candidate merge is worth offering. Returns (final_index, content,
    edits_applied, action, integration). Degrades to the raw vote result if the
    codifier is absent or errs — the vote is never lost."""
    fallback = (wi, ordered[wi]["content"], 0, "vote (no chair)", None)
    who = _codifier(session)
    if not (who and who.active) or len(ordered) < 2:
        return fallback
    sid = session.session_id
    order = sorted(range(len(ordered)),
                   key=lambda i: _candidate_rank(ordered, agg, votes, i), reverse=True)
    win_i, run_i = order[0], order[1]
    # A goal milestone never pauses mid-goal for a human merge decision — the
    # chosen winner ships and the run keeps moving (unattended goals used to
    # stall up to once per milestone waiting on this choice).
    offer_integration = bool(session.integration_review_enabled
                             and len(ordered) >= 2
                             and session.task.source != "goal")
    if session.integration_review_enabled and not offer_integration:
        store.log_event(sid, "integration_skipped_goal", {})
    deliverable = _basename(ordered[win_i]["base"])

    def block(i: int, role: str) -> dict:
        judge_defs = list(dict.fromkeys(defects[i + 1]))[:20] if role != "alternative" else []
        return {"label": i + 1, "role": role, "score": agg[i + 1], "votes": votes[i + 1],
                "content": ordered[i]["content"], "judge_defects": judge_defs}

    cands = [block(win_i, "VOTE WINNER"), block(run_i, "runner-up")]
    if offer_integration:
        cands += [block(i, "alternative") for i in range(len(ordered)) if i not in (win_i, run_i)]
    prompt = rounds.chair_finish_prompt(session, cands, deliverable, offer_integration, source)
    try:
        ans = call(who, prompt)
    except (AgentError, BudgetExceeded):
        return fallback
    if governance is not None:
        # a chair that answers with a SKILL request (live: it asked to read the
        # source instead of deciding) gets the read resolved and is re-called
        ans = _resolve_skill_requests(session, who, prompt, ans, call, governance,
                                      store, recall=call)
    chosen, overrode, chair_defects = rounds.parse_chair_decision(ans.content, win_i + 1, run_i + 1)
    final_i = run_i if (overrode and chosen == run_i + 1) else win_i
    if final_i != win_i:
        store.log_event(sid, "chair_overrode",
                        {"from": win_i + 1, "to": run_i + 1, "reason": ans.content.strip()[:160]})
        action = f"chair overrode the vote to Candidate {run_i + 1}"
    else:
        store.log_event(sid, "chair_ratified", {"winner": win_i + 1})
        action = "chair ratified the vote"
    final_base = _basename(ordered[final_i]["base"])
    content, applied = _apply_reply_edits(ordered[final_i]["content"], ans.content, sid)
    cleaned = _clean_artifact_body(content, final_base)
    if cleaned != content:
        content = cleaned
        store.log_event(sid, "winner_protocol_header_stripped", {"file": final_base})
    registered = list(dict.fromkeys(defects[final_i + 1]))[:20]
    resolutions = rounds.parse_defect_resolutions(ans.content)
    missing_resolutions = [
        f"D{i}" for i in range(1, len(registered) + 1)
        if f"D{i}" not in resolutions
    ]
    all_defects = list(dict.fromkeys([*registered, *chair_defects]))[:20]
    session.quality_gate.update({
        "judge_defects": all_defects,
        "chair_resolutions": resolutions,
        "chair_missing_resolutions": missing_resolutions,
    })
    if missing_resolutions:
        store.log_event(
            sid, "chair_defect_closure_incomplete",
            {"file": final_base, "missing": missing_resolutions},
        )
    flagged = list(dict.fromkeys(chair_defects or registered))[:20]
    if applied:
        store.log_event(sid, "winner_fixes_applied", {"file": final_base, "applied": applied})
    elif flagged:
        # The chair returned no usable edits for the flagged defects. Ship the
        # winner, but SURFACE the unaddressed defects rather than shipping
        # them silently.
        store.log_event(sid, "winner_fixes_none", {"file": final_base, "defects": len(flagged)})
        session.unresolved.append(
            f"{final_base} has {len(flagged)} flagged defect(s) the chair did not apply; "
            "they are pending the independent frontier release gate: "
            + "; ".join(d[:90] for d in flagged[:3]))
    integration = None
    if offer_integration:
        integration = _parse_integration_offer(
            session, deliverable, content, final_i, ordered, agg, votes, ans.content, store)
    return final_i, content, applied, action, integration


def _chair_recover(session: Session, crashers: list[dict], call: AgentCall,
                   store: LogStore) -> Optional[dict]:
    """Every candidate crashed — the strong codifier repairs the most complete
    attempt to RUN, rather than discarding the panel's work and starting from
    nothing. Returns {agent, base, content} (re-verified to run) or None."""
    who = _codifier(session)
    if not (who and who.active) or not crashers:
        return None
    target = max(crashers, key=lambda c: len(c["content"]))
    base = _basename(target["base"])
    sid = session.session_id
    try:
        ans = call(who, rounds.chair_recover_prompt(
            session, base, target["content"], target.get("_error", "unknown")))
    except (AgentError, BudgetExceeded):
        return None
    content, applied = _apply_reply_edits(target["content"], ans.content, sid)
    if not applied:
        return None
    ran, testable, detail, _dyn = smoke.smoke_source(
        content, Path(base).suffix or ".html", prelude=_runtime_prelude(session, base))
    if not ran:
        store.log_event(sid, "chair_recover_failed", {"file": base, "detail": detail})
        return None
    store.log_event(sid, "chair_recovered", {"agent": target["agent"], "file": base, "edits": applied})
    return {"agent": target["agent"] + " (chair-repaired)", "base": base, "content": content,
            "authors": [target["agent"], ans.agent]}


def _parse_integration_offer(
    session: Session, filename: str, winner_content: str, winner_index: int,
    ordered: list[dict], agg: dict[int, int], votes: dict[int, int],
    reply: str, store: LogStore,
) -> Optional[IntegrationProposal]:
    """Validate a merge the chair offered inside its finishing reply (SYNERGY:
    YES + a complete ARTIFACT). A separately validated proposal for the human,
    never an automatic rewrite; the chosen winner stays the default."""
    offered, rationale, sources = rounds.parse_integration_decision(reply)
    if not offered:
        store.log_event(session.session_id, "integration_not_offered", {})
        return None
    writes = [a for a in _parse_proposals(session.session_id, reply)
              if a.kind == "write_file" and _basename(a.filename) == filename and a.content.strip()]
    if len(writes) != 1 or writes[0].content == winner_content:
        store.log_event(session.session_id, "integration_rejected", {"reason": "missing or unchanged artifact"})
        return None
    content = writes[0].content
    ran, testable, detail, _dynamic = smoke.smoke_source(
        content, Path(filename).suffix or ".html", prelude=_runtime_prelude(session, filename))
    if testable and not ran:
        store.log_event(session.session_id, "integration_rejected", {"reason": "runtime failure", "detail": detail})
        return None
    codifier = _codifier(session)
    proposal = IntegrationProposal(
        filename=filename,
        content=content,
        author=codifier.agent if codifier else "",
        rationale=rationale or "The codifier identified complementary implementation details.",
        source_candidates=sources,
        winner_agent=ordered[winner_index].get("agent", ""),
        winner_score=agg.get(winner_index + 1),
        winner_votes=votes.get(winner_index + 1),
        runtime_checked=bool(testable),
    )
    store.log_event(
        session.session_id, "integration_offered",
        {"file": filename, "sources": sources, "chars": len(content), "runtime_checked": testable},
    )
    return proposal


def _independent_frontier_release_gate(
    session: Session, council: Council, winner_agent: str, filename: str,
    content: str, call: AgentCall, store: LogStore,
) -> tuple[str, int, str]:
    """Require read-only semantic acceptance by an independent frontier seat."""
    if not session.required_frontier_authors:
        return content, 0, "not required"
    chair = _codifier(session)
    excluded = {winner_agent}
    if chair:
        excluded.add(chair.agent)
    unique: dict[str, CouncilMember] = {}
    for member in council.members:
        if (member.active and member.agent in _frontier_seats(session)
                and member.agent not in unique):
            unique[member.agent] = member
    verifier = next(
        (unique[agent] for agent in _frontier_seats(session)
         if agent in unique and agent not in excluded),
        None,
    )
    if verifier is None:
        # With two frontier seats, one wins and the other chairs, so nobody
        # frontier is left: a live Council run with six finished reports
        # failed here while Gemini, which had just judged them, sat idle.
        # Any other seat that worked in THIS run is still independent of the
        # winner and the chair (a dropped seat's contribution is removed).
        worked = {c.agent for c in session.contributions if c.agent}
        verifier = next(
            (member for member in council.members
             if member.active and member.agent in worked
             and member.agent not in excluded and member.agent != "system"),
            None,
        )
        if verifier is not None:
            store.log_event(
                session.session_id, "release_verifier_fallback",
                {"agent": verifier.agent,
                 "reason": "no independent frontier seat remained after "
                           f"excluding winner {winner_agent!r} and chair "
                           f"{chair.agent if chair else 'none'!r}"},
            )
    if verifier is None:
        raise QualityGateFailed(
            "no independent frontier release engineer remained after excluding "
            f"winner {winner_agent!r} and chair {chair.agent if chair else 'none'!r}"
        )
    sid = session.session_id
    defects = list(session.quality_gate.get("judge_defects") or [])
    resolutions = dict(session.quality_gate.get("chair_resolutions") or {})
    criteria = rounds.canonical_acceptance_criteria(session)
    for attempt in range(max(1, config.FRONTIER_VERIFY_ATTEMPTS)):
        prompt = rounds.frontier_release_prompt(
            session, [(filename, content)], defects, resolutions,
            repair_attempt=attempt,
        )
        try:
            answer = call(verifier, prompt, config.FRONTIER_VERIFY_TIMEOUT)
        except (AgentError, BudgetExceeded) as e:
            raise QualityGateFailed(
                f"independent verifier {verifier.agent} did not complete: {e}"
            ) from e
        report = rounds.parse_frontier_review(
            answer.content, criteria, reviewer=verifier.agent,
            checkpoint_id=session.candidate_checkpoint_id,
        )
        session.review_attempts.append(report)
        checks = [
            {
                "id": item.criterion_id,
                "status": item.status.upper(),
                "detail": item.detail,
            }
            for item in report.criteria
        ]
        expected = {item.criterion_id for item in criteria}
        checked = {item.criterion_id for item in report.criteria}
        missing_checks = sorted(expected - checked)
        remaining = [
            str(item.get("description") or "")
            for item in report.defects if item.get("description")
        ]
        remaining.extend(
            f"{item.criterion_id}: {item.detail}"
            for item in report.criteria if item.status == "fail"
        )
        verdict = (
            "PASS" if report.status in {
                ReviewStatus.passed, ReviewStatus.nonblocking
            } else "UNAVAILABLE" if report.status == ReviewStatus.protocol_invalid
            else "FAIL"
        )
        session.quality_gate.update({
            "verifier": verifier.agent,
            "verdict": verdict,
            "review_status": report.status.value,
            "checks": checks,
            "remaining_defects": remaining,
            "missing_checks": missing_checks,
            "attempt": attempt + 1,
        })
        store.log_event(
            sid, "frontier_release_verdict",
            {"agent": verifier.agent, "verdict": verdict,
             "checks": len(checks), "defects": len(remaining),
             "attempt": attempt + 1},
        )
        if verdict == "PASS":
            return content, 0, verifier.agent
        if report.status == ReviewStatus.protocol_invalid:
            if attempt + 1 < config.FRONTIER_VERIFY_ATTEMPTS:
                continue
            raise QualityGateFailed(
                f"independent verifier {verifier.agent} did not complete the "
                f"review protocol: {report.protocol_detail}"
            )
        else:
            break
    raise QualityGateFailed(
        f"independent verifier {verifier.agent} rejected {filename}: "
        + "; ".join(item[:120] for item in session.quality_gate.get("remaining_defects", [])[:3])
    )


def _run_best_of_n(session: Session, council: Council, panel: list[CouncilMember],
                   call: AgentCall, codifier_call: AgentCall, store: LogStore,
                   governance: Optional[Governance] = None) -> Optional[dict]:
    """The full best-of-N pipeline: gate candidates on whether they RUN, panel
    judges score the survivors blindly (`call`), then the strong CODIFIER
    (`codifier_call` — the summarizer seat) ratifies or overrides the vote,
    finishes the winner, and — if nothing ran — recovers the best attempt.
    Returns a summary dict, or None to fall back to the author path (too few
    candidates or the vote collapsed). The lead only orchestrated getting here;
    the codify + examine stage is the strong model's job."""
    candidates = _collect_candidates(session)
    strict_best_of_n = _is_strict_best_of_n(session)
    expected_agents = list(dict.fromkeys(
        member.agent for member in panel
        if member.active and member.agent and member.agent != "system"
    ))
    authored_by_agent = Counter(candidate["agent"] for candidate in candidates)
    missing_expected = [
        agent for agent in expected_agents if not authored_by_agent.get(agent)
    ]
    if strict_best_of_n and missing_expected:
        session.unresolved.append(
            f"{len(missing_expected)} enabled model(s) did not produce a complete "
            "candidate: " + ", ".join(missing_expected)
        )
        store.log_event(
            session.session_id,
            "candidate_authors_missing",
            {
                "expected": expected_agents,
                "missing": missing_expected,
                "authored": sorted(authored_by_agent),
            },
        )
    if strict_best_of_n and any(
        authored_by_agent[agent] != 1 for agent in authored_by_agent
    ):
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates),
            "accepted_agents": sorted(authored_by_agent),
            "runnable": None,
            "runtime_evaluated": False,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "best-of-all requires exactly one complete comparable artifact per "
            "model; use Planned build for a multi-file product"
        )
    if strict_best_of_n and len(candidates) < config.BEST_OF_N_MIN_CANDIDATES:
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates),
            "accepted_agents": sorted(authored_by_agent),
            "runnable": None,
            "runtime_evaluated": False,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "best-of-all needs at least two complete candidates for comparison"
        )
    required_frontier = (
        list(dict.fromkeys(session.required_frontier_authors))
        if session.classification and session.classification.produces_output else []
    )
    authored_agents = {c["agent"] for c in candidates}
    missing_authored = [agent for agent in required_frontier if agent not in authored_agents]
    if missing_authored:
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates), "runnable": None,
            "runtime_evaluated": False,
            "accepted_agents": sorted(authored_by_agent),
            "required_frontier": required_frontier,
            "missing_frontier_authors": missing_authored,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "required frontier author(s) produced no candidate: "
            + ", ".join(missing_authored)
        )
    if len(candidates) < config.BEST_OF_N_MIN_CANDIDATES:
        return None
    sid = session.session_id
    # The reference the output must match (if the task named one) — the blind
    # judges, the chair, and the finisher all get it, so 'matched-set' fidelity is
    # actually judged instead of assumed. Computed once; empty for greenfield.
    source = _source_digest(session)
    group, dropped = _candidate_pool(session, candidates)
    if dropped:
        # genuinely differently-named deliverables from a MULTI-file build remain
        # in the minority — say so instead of dropping them silently.
        dnames = [c["agent"] for c in dropped]
        store.log_event(sid, "candidates_ungrouped",
                        {"judged_base": _basename(group[0]["base"]), "dropped": dnames})
        session.unresolved.append(
            f"{len(dnames)} candidate(s) used a different filename "
            f"({', '.join(dnames)}) and were not in the judged group")
    # RUNTIME GATE before judging — a candidate that doesn't RUN, or that renders a
    # frozen/static screen, can't win when a live one exists.
    runnable: list[dict] = []
    crashers: list[dict] = []
    frozen: list[dict] = []
    def probe_candidate(c: dict) -> tuple[dict, bool, bool, str, Optional[bool]]:
        candidate_name = _basename(c["base"])
        suffix = Path(candidate_name).suffix or ".html"
        prelude = _runtime_prelude(session, candidate_name)
        ran, testable, detail, dynamic = smoke.smoke_source(
            c["content"], suffix, prelude=prelude)
        if (testable and not ran
                and not browser_acceptance.confirms_runtime_failure(
                    c["content"], suffix, prelude=prelude)):
            # The emulating harness rejected code the REAL browser runs
            # clean: a stub gap, not a defect. Harness verdicts are advisory.
            store.log_event(sid, "smoke_false_rejection_overridden",
                            {"agent": c["agent"], "file": candidate_name,
                             "detail": detail[:300]})
            ran, detail, dynamic = True, "runs in the real browser (harness emulation gap overridden)", None
        return c, ran, testable, detail, dynamic

    probes = _fan_out(session, group, probe_candidate, "smoke", config.MAX_PARALLEL_SMOKE) if len(group) > 1 else [
        probe_candidate(group[0])
    ]
    for c, ran, testable, detail, dynamic in probes:
        c["_dynamic"] = dynamic
        if not testable:
            # Not an executable web artifact (a prose .txt/.md, an unknown type,
            # or no Node): there is NO runtime signal. Judge it on content alone —
            # do NOT stamp a "little/no on-screen rendering" note, which is
            # meaningless for a story and once made a judge penalise one for not
            # "animating under play".
            runnable.append(c)
            continue
        if ran and dynamic is False:
            c["_error"] = detail
            c["_runtime"] = "runs, but renders a STATIC/frozen screen — no motion under simulated play"
            frozen.append(c)
            store.log_event(sid, "candidate_frozen",
                            {"agent": c["agent"], "file": _basename(c["base"]), "detail": detail})
        elif ran:
            c["_runtime"] = ("runs and ANIMATES under simulated play (keys/mouse/touch)" if dynamic
                             else "runs, but showed little/no on-screen rendering under simulated play")
            runnable.append(c)
        else:
            c["_error"] = detail
            crashers.append(c)
            store.log_event(sid, "candidate_rejected_runtime",
                            {"agent": c["agent"], "file": _basename(c["base"]), "detail": detail})
            session.unresolved.append(
                f"candidate {c['agent']}/{_basename(c['base'])} rejected — does not run: {detail}")

    # A required frontier implementation that fails runtime returns to its own
    # author for coding repair before any judge is convened. It is never dropped
    # and later counted as valuable merely because it supplied a vote.
    for agent in required_frontier:
        if any(c["agent"] == agent for c in runnable):
            continue
        target = next(
            (c for c in [*crashers, *frozen] if c["agent"] == agent), None)
        member = next((m for m in panel if m.agent == agent and m.active), None)
        if target is None or member is None:
            continue
        try:
            repair = call(
                member,
                rounds.frontier_runtime_repair_prompt(
                    session, _basename(target["base"]), target["content"],
                    target.get("_error", "runtime acceptance failed"),
                ),
                config.FRONTIER_AUTHOR_TIMEOUT,
            )
        except (AgentError, BudgetExceeded) as e:
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": str(e)[:300]},
            )
            continue
        patched, applied = _apply_reply_edits(target["content"], repair.content, sid)
        if not applied:
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": "no usable EDIT block"},
            )
            continue
        candidate_name = _basename(target["base"])
        ran, testable, detail, dynamic = smoke.smoke_source(
            patched, Path(candidate_name).suffix or ".html",
            prelude=_runtime_prelude(session, candidate_name),
        )
        if testable and (not ran or dynamic is False):
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": detail[:300]},
            )
            continue
        target["content"] = patched
        target["_dynamic"] = dynamic
        target["_runtime"] = "frontier author repaired and passed runtime"
        if target in crashers:
            crashers.remove(target)
        if target in frozen:
            frozen.remove(target)
        runnable.append(target)
        session.frontier_author_recoveries[agent] = (
            session.frontier_author_recoveries.get(agent, 0) + 1
        )
        store.log_event(
            sid, "frontier_runtime_repaired",
            {"agent": agent, "file": candidate_name, "edits": applied},
        )

    # A frozen/static candidate loses to a live one; but if EVERY candidate is
    # static, judge them anyway (best effort) rather than discard the panel's work.
    if runnable and frozen:
        store.log_event(sid, "candidates_frozen_dropped",
                        {"dropped": [c["agent"] for c in frozen]})
        session.unresolved.append(
            f"{len(frozen)} candidate(s) rendered a static screen and lost to live ones: "
            f"{', '.join(c['agent'] for c in frozen)}")
    elif not runnable and frozen:
        session.unresolved.append(
            "no candidate showed motion under simulated input; the shipped file runs "
            "but may be static — verify it is actually interactive/playable")
        runnable, frozen = frozen, []

    session.candidate_metrics = {
        "expected": len(expected_agents),
        "authored": len(group),
        "runnable": len(runnable),
        "runtime_evaluated": True,
        "runtime_rejected": len(crashers),
        "static_rejected": len(frozen),
        "filename_rejected": len(dropped),
        "required_frontier": required_frontier,
        "accepted_agents": [c["agent"] for c in group],
        "runnable_agents": [c["agent"] for c in runnable],
        "missing_authors": missing_expected,
    }
    missing_runnable = [
        agent for agent in required_frontier
        if not any(c["agent"] == agent for c in runnable)
    ]
    if missing_runnable:
        session.candidate_metrics["missing_frontier_runnable"] = missing_runnable
        raise QualityGateFailed(
            "required frontier candidate(s) failed the runtime gate: "
            + ", ".join(missing_runnable)
        )

    if not runnable:
        if strict_best_of_n:
            raise QualityGateFailed(
                "best-of-all produced no runnable candidate to compare"
            )
        # CHAIR RECOVERY: the codifier repairs the most complete failed attempt
        # instead of throwing all the panel's work away.
        rec = _chair_recover(session, crashers, codifier_call, store)
        if rec is None:
            store.log_event(sid, "best_of_n_all_failed_runtime", {"n": len(group)})
            return None
        _ship_winner(session, store, rec["base"], rec["content"], rec["authors"])
        return {"agent": rec["agent"], "file": rec["base"], "score": None, "votes": 0,
                "judges": 0, "candidates": len(group), "authored": len(group),
                "runnable": 1, "fixes": 1, "chair": "chair recovered a failed candidate"}

    if strict_best_of_n and len(runnable) < config.BEST_OF_N_MIN_CANDIDATES:
        raise QualityGateFailed(
            "best-of-all needs at least two runnable candidates for a blind comparison"
        )

    store.log_event(sid, "candidates_collected",
                    {"n": len(runnable), "rejected": len(crashers),
                     "agents": [c["agent"] for c in runnable],
                     "base": _basename(runnable[0]["base"])})

    if len(runnable) == 1:
        winner, base = runnable[0], _basename(runnable[0]["base"])
        sole_content, frontier_edits, verifier_agent = _independent_frontier_release_gate(
            session, council, winner["agent"], base, winner["content"], call, store)
        store.log_event(sid, "winner_selected",
                        {"agent": winner["agent"], "file": base, "score": None,
                         "votes": 0, "judges": 0, "candidates": len(group), "reason": "sole runner"})
        _ship_winner(session, store, base, sole_content, [winner["agent"]])
        return {"agent": winner["agent"], "file": base, "score": None, "votes": 0,
                "judges": 0, "candidates": len(group), "authored": len(group),
                "runnable": 1, "fixes": frontier_edits,
                "chair": ("sole runner" if verifier_agent == "not required" else
                          f"sole runner; independently release-verified by {verifier_agent}")}

    judges = panel[: config.MAX_JUDGES]
    ordered, agg, votes, defects, judged = _score_candidates(session, judges, runnable, call, store, source)
    if judged == 0:
        if strict_best_of_n:
            raise QualityGateFailed(
                "best-of-all candidates completed, but no blind comparison "
                "could be completed"
            )
        return None  # scoring collapsed → author path (with its own nets) instead
    wi = max(range(len(ordered)), key=lambda i: _candidate_rank(ordered, agg, votes, i))
    # CHAIR — ONE codifier pass ratifies/overrides the vote, applies surgical
    # fixes, and (when enabled) makes the integration offer.
    wi, content, applied, chair_action, integration = _chair_finish(
        session, ordered, agg, votes, defects, wi, codifier_call, store,
        source=source, governance=governance)
    winner, label = ordered[wi], wi + 1
    base = _basename(winner["base"])
    fixes = 0
    if applied and content != winner["content"]:
        # the fix pass must not break the winner — re-verify; keep the
        # (already-passing) original if the "fixed" version no longer runs.
        ran, testable, detail, _dyn = smoke.smoke_source(
            content, Path(base).suffix or ".html", prelude=_runtime_prelude(session, base))
        if ran:
            fixes = 1
        else:
            store.log_event(sid, "winner_fixes_reverted", {"file": base, "detail": detail})
            session.unresolved.append(
                f"winner fix pass broke {base} ({detail}); shipped the unmodified winner")
            content = winner["content"]
    else:
        content = winner["content"]
    content, frontier_edits, verifier_agent = _independent_frontier_release_gate(
        session, council, winner["agent"], base, content, call, store)
    if frontier_edits:
        fixes += frontier_edits
        integration = None  # any pre-repair merge offer is now stale
    if verifier_agent != "not required":
        chair_action += f"; independently release-verified by {verifier_agent}"
    store.log_event(sid, "winner_selected",
                    {"agent": winner["agent"], "file": base, "score": agg[label],
                     "votes": votes[label], "judges": judged, "candidates": len(group),
                     "chair": chair_action})
    if integration is not None:
        # vote context only known here — the human's decision card names the
        # winner and its credentials instead of an anonymous "voted winner"
        integration.judges = judged
        integration.chair = chair_action
    # Keep the runner-ups in rank order. Judges score a candidate by reading it;
    # for a binary deliverable the only thing that finally matters is whether it
    # RUNS, and that is not known until the approved build executes. When the
    # winner's build fails, the next candidate is a free retry — no model call,
    # no new approval, the same command against different bytes. A run once
    # ended holding five generators having executed exactly one of them.
    session.candidate_fallbacks = [
        c["namespaced"] for i, c in enumerate(ordered)
        if i != wi and c.get("namespaced")
    ]
    codifier = _codifier(session)
    _ship_winner(session, store, base, content, [
        winner["agent"],
        *([codifier.agent] if codifier and content != winner["content"] else []),
    ])
    return {"agent": winner["agent"], "file": base, "score": agg[label],
            "votes": votes[label], "judges": judged, "candidates": len(group),
            "authored": len(group), "runnable": len(runnable),
            "fixes": fixes, "chair": chair_action, "integration": integration}


def _materialize_artifacts(session: Session, call: AgentCall, store: LogStore) -> None:
    """Recover multi-file output that a draft only described: fetch each
    intended file with its own focused single-file call, one write_file
    ProposedAction per file. Idempotent (skips if proposals already exist);
    degrades gracefully on budget/agent errors."""
    if _has_proposals(session):
        return
    lead = session.council.get(Role.lead)
    if not (lead and lead.active):
        return
    filenames = _intended_filenames(session)
    if not filenames:
        return
    sid = session.session_id
    store.log_event(sid, "materialize_start", {"files": filenames})
    for fn in filenames:
        try:
            result = call(lead, materialize_prompt(session, fn))
        except (BudgetExceeded, AgentError) as e:
            session.unresolved.append(f"could not materialize '{fn}': {e}")
            store.log_event(sid, "materialize_skipped", {"file": fn, "error": str(e)})
            continue
        except AgentInputRequired:
            session.unresolved.append(f"materialization of '{fn}' needed input; skipped")
            store.log_event(sid, "materialize_skipped", {"file": fn, "reason": "input_required"})
            continue
        content = _clean_artifact_body(result.content, fn)
        if not content:
            session.unresolved.append(f"materialized '{fn}' was empty; skipped")
            continue
        action = ProposedAction(
            session_id=sid, kind="write_file", role=Role.implementer,
            filename=fn, content=content, authors=[result.agent],
            args={"filename": fn, "content": content},
        )
        session.proposed_actions.append(action)
        store.log_event(
            sid, "action_proposed",
            {"action_id": action.action_id, "kind": action.kind,
             "filename": fn, "chars": len(content)},
        )


def _looks_truncated(path: Path) -> bool:
    """Heuristic: was this written file cut off mid-generation? HTML must close
    its </html>; any other sizeable file that ends abruptly (no trailing newline)
    is treated as likely-cut. Conservative so complete files aren't touched."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not text.strip():
        return False
    low = text.lower()
    suf = path.suffix.lower()
    # Only flag a file that OPENED a full HTML/SVG document but never closed it —
    # a reliable truncation signal. Do NOT guess for code/data files (js/css/json/
    # py): the old '>2KB without a trailing newline' heuristic false-fired on
    # essentially every correct such file and appended junk via a bogus
    # continuation. A fragment/partial HTML (no <html> opening) is intentional.
    if suf in (".html", ".htm"):
        return ("<!doctype" in low or "<html" in low) and "</html>" not in low
    if suf == ".svg":
        return "<svg" in low and "</svg>" not in low
    return False


def continuation_prompt(session: Session, filename: str, tail: str) -> str:
    return (
        f"Task: {_execution_task(session)}\n"
        f"You were writing the file '{filename}' but your output was CUT OFF before "
        "the file was complete. Here are the LAST characters you produced:\n"
        f"-----\n{tail}\n-----\n"
        "Output ONLY the remaining bytes of the file, continuing from EXACTLY where "
        "that left off to the true end of the file. Do not repeat any of the text "
        "above, do not add explanation or commentary, do not wrap it in code "
        "fences — just the raw continuation, ready to append verbatim."
    )


def _complete_truncated_artifacts(
    session: Session, call: AgentCall, lead: CouncilMember, store: LogStore
) -> None:
    """Finish any cut-off file by asking the lead to CONTINUE from where it
    stopped (appending), instead of re-drafting it from scratch. Bounded by
    MAX_ARTIFACT_CONTINUATIONS; degrades gracefully on budget/agent errors."""
    sid = session.session_id
    for action in session.proposed_actions:
        if action.kind not in ("write_file", "promote") or action.status != "executed":
            continue
        if not action.result_path:
            continue
        path = Path(action.result_path)
        for attempt in range(config.MAX_ARTIFACT_CONTINUATIONS):
            if not _looks_truncated(path):
                break
            try:
                tail = path.read_text(encoding="utf-8", errors="replace")[
                    -config.ARTIFACT_CONTINUATION_TAIL_CHARS:
                ]
            except OSError:
                break
            store.log_event(sid, "artifact_continuation",
                            {"file": action.filename, "attempt": attempt + 1})
            try:
                result = call(lead, continuation_prompt(session, action.filename, tail))
            except (BudgetExceeded, AgentError, AgentInputRequired) as e:
                session.unresolved.append(f"could not finish '{action.filename}': {e}")
                store.log_event(sid, "artifact_continuation_failed",
                                {"file": action.filename, "error": str(e)})
                break
            addition = _strip_code_fence(result.content)
            # If the continuation closed the document and then rambled, keep only
            # up to </html> so commentary never lands in the file.
            low_add = addition.lower()
            if "</html>" in low_add:
                addition = addition[:low_add.rfind("</html>") + len("</html>")] + "\n"
            if not addition.strip():
                break
            try:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(addition)
            except OSError as e:
                session.unresolved.append(f"could not append to '{action.filename}': {e}")
                break
            action.authors.append(result.agent)
            store.log_event(sid, "artifact_continued",
                            {"file": action.filename, "added": len(addition)})


def _suppress_package_promotes(session: Session, store: LogStore) -> list[str]:
    """Enforce the final-batch boundary across every proposal code path."""
    if not (session.delivery_mode == "final_batch" and session.work_package_id):
        return []
    suppressed: list[str] = []
    for action in session.proposed_actions:
        if action.kind != "promote" or action.status in ("denied", "executed"):
            continue
        suppressed.append(action.filename)
        action.status = "denied"
        action.error = "package output stays in goal staging; goal releases one aggregate batch"
        if action.approval_id:
            approval = next(
                (item for item in session.approvals
                 if item.approval_id == action.approval_id), None)
            if approval is not None and approval.status == "pending":
                approval.status = "denied"
                approval.resolved_at = utcnow()
                approval.resolved_by = "system"
    if suppressed:
        store.log_event(
            session.session_id,
            "package_promotes_suppressed",
            {"files": suppressed, "reason": "goal releases one final batch"},
        )
        store.save_session(session)
    return suppressed


def _suppress_satisfied_installs(session: Session, store: LogStore) -> list[str]:
    """Retire INSTALL actions whose packages the build can already import.

    INSTALL is the one action that reaches the network and runs third-party
    code, so it is always human-approved. That approval is only meaningful if
    it is asked for a real decision — and a seat proposing `INSTALL: reportlab`
    is not reporting a missing package, it is reporting that its script says
    `import reportlab`. It cannot see the machine; it is guessing, and it has to.

    The coordinator does not have to guess. Checking before the card is raised
    turns a needless high-risk prompt into no prompt at all: a real run asked
    the human to approve fetching reportlab into a session whose interpreter
    already had reportlab 5.0.0, and `pip install --target` — which never
    consults site-packages — then re-downloaded it along with pillow and
    charset-normalizer.

    Only a request that is ENTIRELY satisfied is retired. If any package is
    genuinely missing the card stands unchanged, because the human should see
    the whole request they are approving, not a silently rewritten one.
    """
    retired: list[str] = []
    for action in session.proposed_actions:
        if action.kind != "install_deps" or action.status in ("denied", "executed"):
            continue
        raw = (action.args or {}).get("packages") or action.filename or ""
        try:
            specs = validation.approved_package_specs(raw)
        except validation.ValidationCommandError:
            # Not a request this pass may reason about; let the normal
            # validation path refuse it with its own message.
            continue
        have = skills.already_available(specs, session, store.data_dir)
        if len(have) != len(specs):
            continue
        summary = ", ".join(sorted(have.values()))
        action.status = "executed"
        action.args["already_available"] = summary
        retired.append(summary)
        if action.approval_id:
            approval = next(
                (item for item in session.approvals
                 if item.approval_id == action.approval_id), None)
            if approval is not None and approval.status == "pending":
                approval.status = "denied"
                approval.resolved_at = utcnow()
                approval.resolved_by = "system"
    if retired:
        store.log_event(
            session.session_id,
            "installs_already_satisfied",
            {"packages": retired, "reason": "already available to the build interpreter"},
        )
        store.save_session(session)
    return retired


def _default_delivery_root(session: Session) -> Optional[str]:
    """The active user workspace, when it already answers "where should these go?".

    A workspace the user activated in Settings IS a stated destination. Asking
    again is a question the machine can answer: the session captured that root
    at submit time (``service`` sets ``workspace_root`` from the active
    workspace), so the prompt was interrupting a run to re-ask something already
    on file. Nothing is loosened by answering it here — every promote still
    carries its own diff and its own approval, so the human still sees each file
    and the folder it is going to before anything lands.

    Goal spaces are deliberately excluded. For a goal milestone or a work
    package, ``workspace_root`` is the goal's STAGING root — the council's own
    assembly area, released later as one ``promote_batch``. Defaulting there
    would "deliver" files into scratch, so a goal keeps asking.
    """
    root = session.workspace_root
    if not root:
        return None
    if session.goal_id or session.work_package_id or session.delivery_mode != "immediate":
        return None
    try:
        if not Path(root).is_dir():
            return None
    except OSError:
        return None
    return root


_ACTION_PHASE = {
    "write_file": 10,
    "edit_file": 10,
    "stage": 20,
    "install_deps": 30,
    "build_artifact": 40,
    "run_tests": 50,
    "promote": 60,
    "promote_batch": 60,
}


def _ordered_actions(actions: list[ProposedAction]) -> list[ProposedAction]:
    """Return a stable executable DAG order, independent of model prose order.

    A model may describe BUILD before ARTIFACT even though the build consumes
    that source.  The coordinator owns execution semantics: source mutations
    and staging precede installs/builds, validators follow builds, and release
    is always last.  Stable ordering within a phase preserves explicit intent.
    """
    indexed = list(enumerate(actions))
    indexed.sort(key=lambda item: (
        _ACTION_PHASE.get(item[1].kind, 35), item[0]
    ))
    return [action for _index, action in indexed]


def _execute_actions(
    session: Session, manager: SessionManager, governance: Governance, store: LogStore,
    promotes: bool = True,
) -> bool:
    """Drive every proposed action through its approval lifecycle; execute the
    approved ones. Returns True when the session must pause for the human.
    Deterministic and resume-safe — re-entered after each approval decision.
    With promotes=False, only the FREE council-space actions run (writes/edits/
    tests) — the pass the goal loop repairs against before anything is
    delivered; promotes (and the delivery-target question) wait for the final
    pass."""
    # Final-batch package work is physically incapable of crossing the user
    # boundary, even if a parser, salvage path, or repair path synthesizes a
    # normal PROMOTE after the earlier suppression pass.
    _suppress_package_promotes(session, store)
    # Ask nothing of the human that the machine can already answer.
    _suppress_satisfied_installs(session, store)
    sid = session.session_id
    # A promote with no delivery target: ask the human WHERE at delivery time
    # (never up front — there may have been nothing to deliver). One question,
    # once; if the human already answered 'workspace', the promotes are skipped.
    needs_target = [a for a in session.proposed_actions
                    if a.kind == "promote" and a.status == "proposed"]
    if not promotes:
        needs_target = []
    if needs_target and not (session.established_root or session.delivery_root):
        workspace = _default_delivery_root(session)
        if workspace:
            session.delivery_root = workspace
            store.log_event(sid, "delivery_target_defaulted",
                            {"root": workspace, "reason": "active workspace"})
            store.save_session(session)
        elif session.established_asked:
            for a in needs_target:
                a.status = "denied"
                a.error = "no delivery target (files kept in the council workspace)"
                session.unresolved.append(
                    f"'{a.filename}' not delivered: kept in the council workspace")
        else:
            # Name the REAL folder each option means. "the council's
            # workspace/sandbox" blurs two different places together, and with
            # no workspace active the files are sitting in the per-session
            # sandbox — so that option leaves a finished deliverable buried in
            # an OS scratch directory the user never navigates to.
            here = executor.artifacts_dir(store.data_dir, sid)
            req = InputRequest(
                session_id=sid, agent="system", role=Role.coordinator,
                round=session.current_round, purpose="promote_target", resume_token="",
                question=(
                    "The council wants to deliver: "
                    + ", ".join(a.filename for a in needs_target)
                    + ". Where should these files go? Reply with a folder path "
                      "(you'll approve each file with a diff), or 'workspace' to "
                      f"leave them where they are, in this session's sandbox ({here})."
                ),
            )
            session.input_requests.append(req)
            session.stop_reason = "needs a delivery target"
            store.log_event(sid, "input_requested", req.model_dump())
            manager.transition(session, SessionStatus.awaiting_input)
            return True
    pending = False
    ordered_actions = _ordered_actions(session.proposed_actions)
    if [item.action_id for item in ordered_actions] != [
            item.action_id for item in session.proposed_actions]:
        store.log_event(
            sid,
            "action_dependency_order_applied",
            {"order": [
                {"action_id": item.action_id, "kind": item.kind,
                 "filename": item.filename}
                for item in ordered_actions
            ]},
        )
    for action in ordered_actions:
        if action.kind == "promote" and not promotes:
            continue
        if action.status == "awaiting_approval":
            approval = next(
                (a for a in session.approvals if a.approval_id == action.approval_id), None)
            if (approval is not None and approval.status == "approved"
                    and governance.approval_is_stale(session, action, approval)):
                action.status = "proposed"
        if action.status == "proposed":
            # Permission kernel: skill metadata drives the decision. It may
            # deny the action (unknown skill / role not allowed → status set
            # to 'denied' with an error), require approval (returns a pending
            # ApprovalRequest), or clear it to run straight through (None).
            approval = governance.authorize_action(session, action)
            if action.status == "denied":
                session.unresolved.append(
                    f"action '{action.kind}' denied: {action.error}"
                )
                continue
            if approval is not None:
                action.approval_id = approval.approval_id
                action.status = (
                    "approved" if approval.status == "approved"
                    else "awaiting_approval"
                )
            else:
                action.status = "approved"
        if action.status == "awaiting_approval":
            approval = next(
                (a for a in session.approvals if a.approval_id == action.approval_id), None
            )
            if approval is not None and approval.status == "approved":
                action.status = "approved"
            elif approval is not None and approval.status == "denied":
                action.status = "denied"
                session.unresolved.append(
                    f"'{action.filename}' not delivered ({action.kind}): approval denied"
                )
                store.log_event(sid, "action_denied", {"action_id": action.action_id})
                continue
            else:
                pending = True
                continue
        if action.status == "approved":
            try:
                if (session.worker_lease
                        and not store.lease_is_current(session.session_id, session.worker_lease)):
                    raise SessionCancelled()
                store.log_event(
                    sid,
                    "action_execution_started",
                    {"action_id": action.action_id, "kind": action.kind,
                     "filename": action.filename},
                )
                result = executor.execute(session, action, store.data_dir)
                action.status = "executed"
                action.result_path = result  # path for writes/edits/promote; output for run_tests
                if action.kind in ("write_file", "edit_file", "promote", "stage"):
                    session.files_changed.append(result)
                elif action.kind == "build_artifact":
                    # A build's OUTPUTS are the deliverable, not its console log.
                    # Register each produced path so verification, promote, and
                    # the artifact workbench treat them like any authored file.
                    session.files_changed.extend(_build_outputs(action))
                    session.unresolved.append(f"build '{action.filename}':\n{result}")
                else:  # run_tests (or other non-file actions) — keep the output visible
                    session.unresolved.append(f"{action.kind} '{action.filename}':\n{result}")
                session.tools_called.append(action.kind)
                store.log_event(
                    sid, "action_executed",
                    {"action_id": action.action_id, "kind": action.kind, "result": result[:500]},
                )
            except ExecutionError as e:
                _record_action_execution_failure(session, action, e)
                session.unresolved.append(f"artifact '{action.filename}' failed: {e}")
                store.log_event(
                    sid, "action_failed",
                    {"action_id": action.action_id, "error": str(e),
                     "failure_layer": action.failure_layer},
                )
    if pending:
        session.stop_reason = "human approval needed"
        manager.transition(session, SessionStatus.awaiting_approval)
    return pending


_FILE_OUTPUT_KINDS = {"write_file", "edit_file", "promote", "stage"}


def _tests_failed(action: ProposedAction) -> Optional[str]:
    """The failure text of a run_tests action, or None when it passed. The
    handler tags line 2 of its output '[passed]' or '[exit N]'; timeouts and
    unrunnable commands surface as a failed action with an error."""
    if action.kind != "run_tests":
        return None
    if action.status == "failed":
        return f"test command could not run: {action.error}"
    if action.status == "executed" and action.result_path and "[passed]" not in action.result_path:
        return action.result_path
    return None


def _failing_tests(session: Session) -> list[ProposedAction]:
    """Test runs whose latest result is a failure. A repair supersedes the runs
    it answers, so a corrected command does not leave the wrong one failing."""
    return [a for a in session.proposed_actions
            if _tests_failed(a) is not None and not a.args.get("superseded")]


def _run_test_fix_loop(
    session: Session, manager: SessionManager, governance: Governance, store: LogStore,
    lead: CouncilMember, call: AgentCall, lead_call: AgentCall,
) -> bool:
    """The goal loop: while the latest test run fails, show the lead the real
    failure output and apply its EDIT/ARTIFACT repairs, re-running the tests
    after each attempt — bounded by MAX_TEST_FIX_ATTEMPTS (persisted on the
    session) and the agent-call budget, and all BEFORE anything is promoted.
    A build either ships passing its own tests or says exactly why not."""
    sid = session.session_id
    while session.test_fix_attempts < config.MAX_TEST_FIX_ATTEMPTS:
        failing = _failing_tests(session)
        if not failing:
            return False
        failure = "\n\n".join(_tests_failed(a) or "" for a in failing)
        remaining = (session.budgets.max_agent_calls - session.agent_calls
                     - config.COMPOSER_RESERVED_CALLS)
        if remaining < 1:
            session.unresolved.append("test-fix loop stopped: agent-call budget exhausted")
            return False
        session.test_fix_attempts += 1
        attempt = session.test_fix_attempts
        store.log_event(sid, "test_fix_attempt",
                        {"attempt": attempt, "failure": failure[:300]})
        files = sorted({a.filename for a in session.proposed_actions
                        if a.kind in ("write_file", "edit_file") and a.filename})
        p = rounds.test_fix_prompt(session, failure, files, attempt,
                                   config.MAX_TEST_FIX_ATTEMPTS,
                                   _readable_files(session, store.data_dir))
        try:
            c = lead_call(lead, p)
            c = _resolve_skill_requests(session, lead, p, c, call, governance, store,
                                        recall=lead_call)
        except (AgentError, BudgetExceeded) as e:
            session.unresolved.append(f"test-fix attempt {attempt} failed: {e}")
            return False
        new_actions = _parse_proposals(sid, c.content, author=c.agent)
        fixes = [a for a in new_actions if a.kind in ("write_file", "edit_file", "install_deps")]
        reruns = [a for a in new_actions if a.kind == "run_tests"]
        if not fixes and not reruns:
            session.unresolved.append(
                f"tests still failing; the lead offered no fix on attempt {attempt}: "
                + " ".join(c.content.split())[:300])
            return False
        # the same command re-runs unless the lead explicitly changed it
        if not reruns:
            reruns = [ProposedAction(session_id=sid, kind="run_tests",
                                     role=Role.implementer, filename=a.filename,
                                     args=dict(a.args)) for a in failing]
        for a in failing:
            a.args["superseded"] = "1"
        _append_proposals(session, store, fixes + reruns)
        if _execute_actions(session, manager, governance, store, promotes=False):
            return True
    if _failing_tests(session):
        note = f"tests still failing after {config.MAX_TEST_FIX_ATTEMPTS} fix attempts"
        if note not in session.unresolved:
            session.unresolved.append(note)
    return False


# 'pip install foo bar', 'python -m pip install foo', 'Install it with: foo'
_INSTALL_ADVICE = re.compile(
    r"(?:pip\s+install|install\s+it\s+with|requires?|please\s+install)\s*:?\s*"
    r"(?P<names>[A-Za-z0-9][A-Za-z0-9._\- ]{0,80})",
    re.IGNORECASE,
)


def _false_install_claim(session: Session, failure_text: str, store: LogStore) -> str:
    """Correct a build failure that blames a package which is actually installed.

    A crashing script explains its own crash, and it is guessing. One run died
    on a reportlab API that had moved between major versions; its except-handler
    printed "ReportLab is required. Install it with: pip install reportlab
    pypdf". reportlab WAS installed. The repair round read that sentence,
    proposed the install, had it correctly suppressed as already-present, and
    re-ran the identical broken build -- then gave up.

    The coordinator can settle this: it can read installed metadata and the
    script cannot lie to it. When the script's advice contradicts the machine,
    say so plainly, because the alternative is a repair round spending its one
    call on a package that was never missing.
    """
    text = str(failure_text or "")
    if not text:
        return ""
    names: list[str] = []
    for m in _INSTALL_ADVICE.finditer(text):
        for tok in re.split(r"[\s,]+", m.group("names")):
            tok = tok.strip().strip(".,:;'\"")
            # keep plausible distribution names only
            if tok and re.fullmatch(r"[A-Za-z][A-Za-z0-9._\-]{1,40}", tok):
                if tok.lower() not in ("it", "with", "the", "and", "python", "pip", "install"):
                    names.append(tok)
    if not names:
        return ""
    try:
        from . import skills
        have = skills.already_available(list(dict.fromkeys(names)), session, store.data_dir)
    except Exception:
        return ""
    if not have:
        return ""
    present = ", ".join(sorted(have.values()))
    store.log_event(session.session_id, "build_selfdiagnosis_corrected",
                    {"claimed_missing": sorted(set(names)), "actually_installed": present})
    return (
        f"CORRECTION — that message is the script's own guess about its own crash, "
        f"and it is wrong. {present} IS installed and importable by the interpreter "
        f"that ran the build. Do NOT propose INSTALL for it. The real cause is in "
        f"the code: most often a name imported from a package re-export that moved "
        f"in a newer major version, or an API that changed signature. Read the "
        f"traceback rather than the script's error message.\n\n"
    )


def _repair_missing_deliverable(
    session: Session, manager: SessionManager, governance: Governance, store: LogStore,
    repair_call: AgentCall,
) -> bool:
    """Ask the author for the BUILD that turns its generator into the deliverable.

    Deliberately separate from ``_repair_artifact_failure``: nothing is wrong
    with the bytes on disk, so a replacement ARTIFACT repairs nothing. What is
    missing is the governed step that RUNS them — and the generic repair path
    accepts exactly one ARTIFACT block, so it can never emit INSTALL/BUILD.

    Only INSTALL/BUILD/ARTIFACT proposals are accepted here; delivery still
    goes through the ordinary promote gate afterwards. Returns True when the
    session paused for the human (a build always needs approval), so the caller
    stops instead of re-verifying a run still in flight.
    """
    missing = _missing_deliverable_formats(session)
    if not missing:
        return False
    active_repair = next(
        (attempt for attempt in reversed(session.repair_history)
         if attempt.status == "started"), None,
    )
    if active_repair is not None:
        recovery.finish_repair(session, active_repair, verified=False)
    # Bounded by the number of builds already attempted — no new session state,
    # and a seat that keeps proposing a build that does not produce the file
    # cannot spin here.
    attempts = sum(1 for a in session.proposed_actions if a.kind == "build_artifact")
    if attempts >= config.MAX_ARTIFACT_REPAIR_ATTEMPTS:
        return False
    package_owner = (
        CouncilMember(
            role=Role.implementer,
            agent=session.work_package_owner,
            active=True,
        )
        if session.work_package_owner else None
    )
    who = package_owner or _codifier(session)
    if not (who and who.active):
        return False

    written = [a.filename for a in session.proposed_actions
               if a.kind in ("write_file", "edit_file") and a.status == "executed"
               and a.role != Role.panelist and a.filename]
    wanted = ", ".join(f".{fmt}" for fmt in missing)
    # The previous attempt's real failure — without it this round is blind. One
    # live run declared PRODUCES: Escoffier_Master_Recipes.pdf while its script
    # wrote escoffier_recipes.pdf; the build gate rejected the mismatch (rightly),
    # but the repair prompt never carried the rejection, so the seat rewrote the
    # generator from scratch instead of correcting one filename.
    last_failure = next(
        (a.error for a in reversed(session.proposed_actions)
         if a.kind == "build_artifact" and a.status == "failed" and a.error),
        None,
    )
    previously = (
        f"Your previous BUILD was rejected:\n{last_failure[:1500]}\n"
        + _false_install_claim(session, last_failure, store)
        + "Fix THAT — usually the declared PRODUCES name and the name the script "
        "writes must be made identical. Do not start over if the generator works.\n\n"
        if last_failure else ""
    )
    store.log_event(session.session_id, "deliverable_build_requested",
                    {"formats": missing, "attempt": attempts + 1,
                     "agent": who.agent, "written": written[:20],
                     "previous_failure": (last_failure or "")[:500]})
    failure_record = recovery.record_failure(
        session, stage="materialization", category="missing_deliverable",
        summary="required binary deliverable has not been produced",
        evidence={"formats": missing}, responsible_owner=who.agent or "",
        producer_paths=(session.materialization_plan.producing_files
                        if session.materialization_plan else []),
    )
    producer_hashes = {
        action.filename.replace("\\", "/"): hashlib.sha256(
            (action.content or "").encode("utf-8")
        ).hexdigest()
        for action in session.proposed_actions
        if (action.kind in {"write_file", "edit_file"}
            and action.filename and (action.content or "").strip())
    }
    # The COMPLETE current producer, once per path (latest real write, never the
    # captured namespaced scratch copy). CLI seats run without file tools, so a
    # 40KB cut of an 80KB generator left a live supervisor unable to see half
    # the file it was asked to repair. Truncation is stated, never silent.
    current_producers: dict[str, ProposedAction] = {}
    for action in session.proposed_actions:
        if (action.kind in {"write_file", "edit_file"}
                and action.role != Role.panelist and action.filename
                and action.status != "captured"
                and (action.content or "").strip()):
            current_producers[action.filename.replace("\\", "/")] = action
    producer_excerpt = "\n\n".join(
        f"CURRENT PRODUCER {name} (complete):\n{action.content}"
        if len(action.content or "") <= config.REPAIR_PRODUCER_MAX_CHARS else
        f"CURRENT PRODUCER {name} (TRUNCATED to the first "
        f"{config.REPAIR_PRODUCER_MAX_CHARS} of {len(action.content)} chars; use "
        "EDIT on text you can see, or replace the whole file):\n"
        f"{action.content[:config.REPAIR_PRODUCER_MAX_CHARS]}"
        for name, action in current_producers.items()
    )
    prompt = (
        f"Task: {_execution_task(session)}\n\n"
        f"The deliverable of this task is a {wanted} file, and no {wanted} file "
        "exists. A script that WOULD produce one is not the deliverable.\n"
        f"Already written into your sandbox: {', '.join(written) or '(nothing)'}\n\n"
        f"{previously}"
        "Reply with the governed build that actually produces the file, and nothing "
        "else — no analysis, no code fences:\n"
        "INSTALL: <comma-separated package names the build imports>   (omit if none)\n"
        "BUILD: <one command, run from the sandbox, no shell operators or pipes>\n"
        f"PRODUCES: <the {wanted} file that command writes>\n"
        f"PROMOTE: <the same {wanted} file>\n\n"
        "If no generator exists yet, emit it first as ONE complete ARTIFACT block, "
        "then the lines above. The block is exactly a line `ARTIFACT: <path>`, "
        "the complete file, then a line `END_ARTIFACT`; any other wrapper is "
        "ignored. If the previous build crashed, repair the producer before "
        "repeating the build: for a local fix, emit a surgical edit\n"
        "EDIT: <producer path>\n<<<<<<< OLD\n<text occurring exactly once>\n"
        "=======\n<replacement>\n>>>>>>> NEW\n"
        "otherwise replace it as a complete ARTIFACT. Never "
        "reference a local file that is absent from the working set; make the "
        "producer self-contained or emit every required local input. The command "
        "must write its output into the sandbox "
        "using a relative path. Every file named on PRODUCES must really appear or "
        "the build fails.\n\n"
        + producer_excerpt
    )
    try:
        reply = repair_call(who, prompt)
    except (AgentError, BudgetExceeded) as e:
        store.log_event(session.session_id, "deliverable_build_failed",
                        {"reason": str(e)[:300]})
        return False
    payload_hash = hashlib.sha256((reply.content or "").encode("utf-8")).hexdigest()[:16]
    repair_record = recovery.begin_repair(
        session, failure_record, repair_owner=reply.agent or who.agent or "",
        strategy=f"repair_materialization:{payload_hash}",
        input_hashes=producer_hashes,
    )
    if repair_record is None:
        store.log_event(
            session.session_id, "deliverable_build_failed",
            {"reason": "unchanged repair payload was already attempted"},
        )
        return False
    proposals = [a for a in _parse_proposals(session.session_id, reply.content,
                                             author=reply.agent)
                 if a.kind in ("write_file", "edit_file", "install_deps", "build_artifact", "promote")]
    if not any(a.kind == "build_artifact" for a in proposals):
        recovery.finish_repair(session, repair_record, verified=False)
        store.log_event(session.session_id, "deliverable_build_failed",
                        {"reason": "reply proposed no BUILD/PRODUCES"})
        return False
    for action in proposals:
        action.role = Role.implementer
    _append_proposals(session, store, proposals)
    return _execute_actions(session, manager, governance, store, promotes=False)


def _repair_artifact_failure(
    session: Session, manager: SessionManager, governance: Governance, store: LogStore,
    repair_call: AgentCall,
) -> bool:
    """Make bounded, auditable repairs after coordinator validation fails.

    This is intentionally separate from ``RUNTESTS`` repair: runtime smoke and
    milestone acceptance failures are discovered by Python after the model's
    own test commands have finished.  Previously they went straight to a final
    answer that looked terminally successful to goals.
    """
    package_owner = (
        CouncilMember(
            role=Role.implementer,
            agent=session.work_package_owner,
            active=True,
        )
        if session.work_package_owner else None
    )
    # A validator may diagnose an owner's file, but it must not silently become
    # the replacement author.  Package repair stays with the named owner; the
    # ordinary-session codifier remains the fallback when no package exists.
    who = package_owner or _codifier(session)
    if not (who and who.active):
        return False
    if session.assembly_mode == assembly.HTML_INLINE:
        # Never put the coordinator-expanded payload back through a context
        # window.  The package already spent its single bounded model call on
        # compact glue; accepted source bugs must be repaired in their owning
        # packages, while manifest/template defects fail semantically above.
        store.log_event(
            session.session_id, "assembly_repair_skipped",
            {
                "reason": "expanded_artifacts_are_not_model_repair_inputs",
                "model_calls": session.agent_calls,
            },
        )
        return False
    candidates = [a for a in session.proposed_actions
                  if a.kind == "write_file" and (a.content or "").strip()]
    failure = next((u for u in reversed(session.unresolved)
                    if "verification failed" in u.lower() or "required artifact" in u.lower()),
                   "coordinator validation failed")
    if session.required_files:
        normalized_required = [name.replace("\\", "/") for name in session.required_files]
        filename = next((name for name in normalized_required if name in failure),
                        normalized_required[0])
        # The basename fallback may recover the owner's source bytes, but NEVER
        # changes the repair destination.  This is the exact bug that wrote
        # asteroids.js while src/games/asteroids.js remained invalid.
        exact = [a for a in candidates
                 if a.filename.replace("\\", "/") == filename]
        matches = exact or [
            a for a in candidates
            if _basename(a.filename).split("__", 1)[-1] == _basename(filename)
        ]
        target = max(matches, key=lambda a: len(a.content or "")) if matches else None
        original = target.content if target is not None else ""
    elif candidates:
        target = max(candidates, key=lambda a: len(a.content or ""))
        filename = _basename(target.filename)
        # Panel drafts are namespaced only in the sandbox; the repaired output
        # must use the real deliverable name.
        for agent in session.panel:
            prefix = f"{agent}__"
            if filename.startswith(prefix):
                filename = filename[len(prefix):]
                break
        original = target.content
    else:
        return False
    failure_record = next(
        (record for record in reversed(session.failure_records)
         if record.stage == "artifact_verification"), None,
    )
    if failure_record is None:
        failure_record = recovery.record_failure(
            session, stage="artifact_verification",
            category="deterministic_validation", summary=failure,
            artifact_path=filename, responsible_owner=who.agent or "",
            producer_paths=(session.materialization_plan.producing_files
                            if session.materialization_plan else []),
        )
    while session.artifact_repair_attempts < config.MAX_ARTIFACT_REPAIR_ATTEMPTS:
        session.artifact_repair_attempts += 1
        attempt = session.artifact_repair_attempts
        store.log_event(session.session_id, "artifact_repair_started",
                        {"attempt": attempt, "file": filename, "failure": failure[:500]})
        prompt = (
            f"Repair the failed deliverable for this task:\n{_execution_task(session)}\n\n"
            f"Coordinator validation failure:\n{failure}\n\n"
            f"Target file: {filename}\n"
            "Return EXACTLY one complete replacement, with no analysis or fences:\n"
            f"ARTIFACT: {filename}\n<raw complete file bytes>\nEND_ARTIFACT\n\n"
            "The replacement must work with the declared dependencies already in the project.\n"
            f"CURRENT FILE:\n-----\n{original}\n-----"
        )
        try:
            reply = repair_call(who, prompt)
        except (AgentError, BudgetExceeded) as e:
            store.log_event(session.session_id, "artifact_repair_failed",
                            {"attempt": attempt, "file": filename, "reason": str(e)[:300]})
            continue
        payload_hash = hashlib.sha256((reply.content or "").encode("utf-8")).hexdigest()[:16]
        repair_record = recovery.begin_repair(
            session, failure_record,
            repair_owner=reply.agent or who.agent or "",
            strategy=f"targeted_artifact_repair:{filename}:{payload_hash}",
            input_hashes=dict(session.verified_output_hashes),
        )
        if repair_record is None:
            store.log_event(
                session.session_id, "artifact_repair_rejected",
                {"attempt": attempt, "reason": "unchanged repair payload"},
            )
            break
        writes = [a for a in _parse_proposals(session.session_id, reply.content,
                                              author=reply.agent)
                  if a.kind == "write_file"
                  and a.filename.replace("\\", "/") == filename and a.content.strip()]
        if len(writes) != 1:
            recovery.finish_repair(session, repair_record, verified=False)
            store.log_event(session.session_id, "artifact_repair_failed",
                            {"attempt": attempt, "file": filename,
                             "reason": "repair did not return one complete artifact"})
            continue
        repaired = writes[0]
        if repaired.content.strip() == (original or "").strip():
            recovery.finish_repair(session, repair_record, verified=False)
            store.log_event(
                session.session_id, "artifact_repair_failed",
                {"attempt": attempt, "file": filename,
                 "reason": "repair returned unchanged bytes"},
            )
            break
        repaired.role = Role.implementer
        repaired.filename = filename
        repaired.args["filename"] = filename
        repair_actions = [repaired]
        if (session.delivery_mode != "final_batch"
                and (session.established_root or session.delivery_root) and not any(
            a.kind == "promote" and a.filename == filename for a in session.proposed_actions
        )):
            repair_actions.append(ProposedAction(
                session_id=session.session_id, kind="promote", role=Role.implementer,
                filename=filename, args={"filename": filename}))
        _append_proposals(session, store, repair_actions)
        if _execute_actions(session, manager, governance, store, promotes=False):
            return True
        if repaired.status == "executed":
            store.log_event(session.session_id, "artifact_repair_written",
                            {"attempt": attempt, "file": filename})
            original = repaired.content
            return True
        recovery.finish_repair(session, repair_record, verified=False)
        store.log_event(session.session_id, "artifact_repair_failed",
                        {"attempt": attempt, "file": filename,
                         "reason": repaired.error or repaired.status})
    return False


def _lead_preamble(session: Session) -> str:
    """The lead's rationale text BEFORE its first ARTIFACT block — the 'what/why'
    of the build. Used for a fast deterministic summary without a second model
    call. Empty when the lead jumped straight into the file."""
    draft = next(
        (c for c in reversed(session.contributions) if c.role in (Role.lead, Role.implementer)),
        None,
    )
    if draft is None:
        return ""
    m = _ARTIFACT_MARKER.search(draft.content)
    pre = (draft.content[:m.start()] if m else draft.content).strip()
    # guard against the lead pasting file-ish content into the preamble
    return _clean_artifact_body(pre) if pre.startswith("```") else pre


def _human_size(path: Path) -> str:
    try:
        n = path.stat().st_size
    except OSError:
        return "?"
    return f"{n / 1024:.1f} KB" if n >= 1024 else f"{n} B"


_KIND_VERB = {"write_file": "written to", "edit_file": "edited at",
              "promote": "delivered to", "stage": "staged to"}
_KIND_RANK = {"promote": 3, "stage": 2, "edit_file": 1, "write_file": 0}


def _build_summary_final(session: Session, delivered: list[ProposedAction]) -> FinalAnswer:
    """A deterministic, corruption-proof final answer for a build: the lead's own
    rationale plus a real manifest of the files written. High confidence is
    EARNED — this runs only after artifact verification has already passed."""
    # one entry per filename, preferring its final destination (a file written to
    # the sandbox and then promoted should read as 'delivered', not listed twice)
    best: dict[str, ProposedAction] = {}
    for a in delivered:
        cur = best.get(a.filename)
        if cur is None or _KIND_RANK[a.kind] > _KIND_RANK[cur.kind]:
            best[a.filename] = a
    lines = [
        f"- {a.filename} ({_human_size(Path(a.result_path))}) — {_KIND_VERB[a.kind]} {a.result_path}"
        for a in best.values()
    ]
    manifest = "Files written:\n" + "\n".join(lines)
    html = next((a for a in best.values() if a.filename.lower().endswith((".html", ".htm"))), None)
    hint = f"\n\nOpen {html.filename} in a web browser to use it." if html else ""
    preamble = _lead_preamble(session)
    if len(preamble) > 1400:
        preamble = preamble[:1400].rstrip() + " …"
    answer = (f"{preamble}\n\n{manifest}{hint}" if preamble else f"{manifest}{hint}").strip()
    # don't surface the (passed) verification chatter as a risk
    risks = [u for u in session.unresolved if "verification" not in u.lower()]
    return FinalAnswer(
        answer=answer,
        confidence=_council_confidence(session),
        assumptions=[],
        risks_unresolved=risks,
    )


def _noop_acceptance_command(command: str) -> bool:
    """Return true for planner sentinels that explicitly mean no check.

    New plans discard these while parsing; this runtime defense also repairs
    old persisted goals whose acceptance list already contains ``NONE``.
    """
    normalized = (command or "").strip().strip("`").strip().lower()
    return normalized in {
        "", "none", "n/a", "na", "-", "not applicable", "no check", "no checks",
    }


def _run_acceptance_checks(session: Session, store: LogStore,
                           actions: list[ProposedAction]) -> list[str]:
    """Stage an exact project tree and run static planner checks only."""
    commands = [
        command for command in session.acceptance_commands
        if not _noop_acceptance_command(command)
    ]
    if not commands:
        return []
    import shutil

    stage = executor.artifacts_dir(store.data_dir, session.session_id) / ".acceptance"
    roots = [executor.artifacts_dir(store.data_dir, session.session_id),
             session.workspace_root, session.delivery_root, session.established_root]

    def source_for(name: str) -> Optional[Path]:
        for root in roots:
            if not root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(root), name)
            except ExecutionError:
                continue
            if candidate.is_file():
                return candidate
        return None

    try:
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        for name in session.runtime_dependencies:
            src = source_for(name)
            if src is None:
                return [f"required runtime dependency missing: {name}"]
            expected = session.dependency_hashes.get(name)
            if expected and hashlib.sha256(src.read_bytes()).hexdigest() != expected:
                return [f"runtime dependency changed since acceptance: {name}"]
            dst = executor.resolve_in_workspace(stage, name)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        for action in actions:
            src = Path(action.result_path or "")
            if not src.is_file():
                continue
            dst = executor.resolve_in_workspace(stage, action.filename.replace("\\", "/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        failures: list[str] = []
        for command in commands:
            try:
                argv = validation.static_check_argv(command, stage)
                result = validation.run(argv, stage, config.RUN_TESTS_TIMEOUT,
                                        config.RUN_TESTS_OUTPUT_MAX_CHARS)
            except validation.ValidationCommandError as e:
                failures.append(f"acceptance check rejected ({command}): {e}")
                continue
            if "[passed]" not in result:
                failures.append(f"acceptance check failed ({command}): {result[-500:]}")
            else:
                store.log_event(session.session_id, "acceptance_check_passed", {"command": command})
    except (OSError, ExecutionError) as e:
        return [f"could not stage acceptance check: {e}"]
    return failures


def _revision_contract_failures(session: Session, filename: str, text: str) -> list[str]:
    """Check that a patch kept the original public surface and wired new behavior.

    This is deliberately stronger than "the page loaded": a revision that
    deletes the portal's exported APIs or leaves a new game class unregistered
    can survive a generic first-frame smoke test yet be unusable in the app.
    """
    name = filename.replace("\\", "/")
    if name not in _revision_targets(session):
        return []
    failures: list[str] = []
    for item in session.revision_api_contract.get(name, []):
        kind, symbol = item.split(":", 1)
        if kind == "window" and not re.search(rf"\bwindow\.{re.escape(symbol)}\s*=", text):
            failures.append(f"revision removed public export window.{symbol}")
        elif kind == "class" and not re.search(rf"\bclass\s+{re.escape(symbol)}\b", text):
            failures.append(f"revision removed public class {symbol}")
    for item in session.revision_assertions.get(name, []):
        kind, *parts = item.split(":")
        if kind == "extends" and len(parts) == 2:
            sub, base = parts
            if not re.search(rf"\bclass\s+{re.escape(sub)}\s+extends\s+{re.escape(base)}\b", text):
                failures.append(f"requested behavior missing: class {sub} extends {base}")
        elif kind == "registry" and len(parts) == 2:
            game_id, klass = parts
            pattern = (rf"ArcadePortal\.register\(\s*['\"]{re.escape(game_id)}['\"]\s*,"
                       rf"\s*['\"][^'\"]+['\"]\s*,\s*{re.escape(klass)}\s*\)")
            if not re.search(pattern, text):
                failures.append(f"requested behavior missing: registry {game_id} uses {klass}")
    return failures


def _source_syntax_failure(path: Path, text: str) -> str:
    """Return a deterministic per-file syntax failure before runtime assembly.

    Package validation must prove the package's own bytes independently of its
    dependencies.  This gate catches a raw Markdown tail even when an unrelated
    dependency collision forces the combined runtime check to be deferred.
    """
    suffix = path.suffix.lower()
    if suffix in {".js", ".mjs", ".cjs"}:
        node = shutil.which("node")
        if not node:
            return ""
        try:
            result = validation.run(
                [node, "--check", str(path)], path.parent,
                config.RUN_TESTS_TIMEOUT, config.RUN_TESTS_OUTPUT_MAX_CHARS,
            )
        except validation.ValidationCommandError as exc:
            return str(exc)
        if "[passed]" not in result:
            return result[-600:]
    elif suffix == ".py":
        try:
            ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            return f"Python syntax error at line {exc.lineno}: {exc.msg}"
    elif suffix == ".json":
        try:
            json.loads(text)
        except ValueError as exc:
            return f"JSON syntax error: {exc}"
    return ""


def _verify_artifact_outputs(session: Session, store: LogStore, require_file: bool = False) -> bool:
    """Deterministic guardrail run whenever a task produced (or had to produce)
    file artifacts. Every executed file must exist and be real — non-empty after
    stripping whitespace, and (for HTML) a complete document. A task that
    attempted file output but landed nothing, or a task that was REQUIRED to
    produce a file (require_file) but produced none, fails. A pure-answer task
    with no file actions and no requirement has nothing to verify and passes."""
    session.verified_output_hashes = {}
    # Panel drafts are deliberately namespaced scratch evidence.  They must
    # never satisfy (or fail) the final delivery verification; only the chosen
    # implementation actions form the candidate deliverable.
    file_actions = [a for a in session.proposed_actions
                    if a.kind in _FILE_OUTPUT_KINDS and a.role != Role.panelist]
    source_executed = [a for a in file_actions if a.status == "executed" and a.result_path]
    executed = list(source_executed)
    build_actions = [
        action for action in session.proposed_actions
        if action.kind == "build_artifact" and action.role != Role.panelist
    ]
    # Treat each declared build output as a first-class artifact.  The BUILD
    # action's own result_path is a command report, not the PDF/archive bytes.
    for build in build_actions:
        if build.status != "executed":
            continue
        declared = [item.strip().replace("\\", "/") for item in
                    str(build.args.get("produces") or "").split(",") if item.strip()]
        for name, produced in zip(declared, _build_outputs(build)):
            executed.append(ProposedAction(
                session_id=session.session_id,
                action_id=f"{build.action_id}:{name}",
                kind="build_output",
                role=Role.implementer,
                filename=name,
                status="executed",
                result_path=produced,
                args={"build_action_id": build.action_id},
            ))
    failures: list[str] = []
    missing_required: list[str] = []
    _smoke_checked: set[str] = set()  # smoke-test each filename once

    if not executed:
        if file_actions or build_actions or require_file:
            # files were attempted (and all failed) or were mandatory — not a success
            failures.append("no file artifact was successfully written to disk")
        else:
            return True  # nothing was meant to be produced; nothing to verify

    if session.required_files:
        written = {a.filename.replace("\\", "/") for a in executed}
        mutable_targets = set(_revision_targets(session))
        for required in session.required_files:
            if required in mutable_targets:
                # The target set bounds what may change; a multi-file release
                # does not require rewriting every sibling to fix one defect.
                continue
            if required not in written:
                missing_required.append(required)
                failures.append(f"required artifact missing: {required}")

    # The deliverable the user NAMED must exist, not a program that would create
    # it. Prose is already refused as proof for file tasks; a generator script is
    # the same claim wearing a file extension.
    missing_formats = _missing_deliverable_formats(session)
    for fmt in missing_formats:
        failures.append(
            f"the task's deliverable is a .{fmt} file and no .{fmt} was produced; "
            f"a script that would generate one is not the deliverable — it has to "
            f"be run with 'BUILD: <command>' + 'PRODUCES: <name>.{fmt}'"
        )

    # A later milestone must not silently build against a changed predecessor.
    # Only dependencies with an accepted delivery hash are constrained here;
    # explicitly user-supplied/established inputs can remain intentionally live.
    mutable_targets = set(_revision_targets(session))
    # A revision's own target is intentionally mutable inside the sandbox, but
    # the source it was based on must still be the same source at delivery time.
    # Otherwise an unrelated edit made while the council was working could be
    # silently overwritten by the later approved promote.
    for name, expected in session.revision_base_hashes.items():
        normalized = name.replace("\\", "/")
        if normalized not in mutable_targets or not expected:
            continue
        source = _revision_source_for(session, store.data_dir, normalized)
        if source is None:
            failures.append(f"revision base disappeared before delivery: {normalized}")
            continue
        try:
            actual = hashlib.sha256(source.read_bytes()).hexdigest()
        except OSError as e:
            failures.append(f"could not hash revision base {normalized}: {e}")
            continue
        if actual != expected:
            failures.append(
                f"revision base changed externally before delivery: {normalized}; "
                "refusing to overwrite it")
    for name, expected in session.dependency_hashes.items():
        # Defend old persisted sessions too: an output that deliberately edits
        # the same path is never an immutable dependency after authoring.
        if name.replace("\\", "/") in mutable_targets:
            continue
        found = None
        for root in (executor.artifacts_dir(store.data_dir, session.session_id),
                     session.workspace_root, session.delivery_root, session.established_root):
            if not root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(root), name)
            except ExecutionError:
                continue
            if candidate.is_file():
                found = candidate
                break
        if found is None:
            failures.append(f"accepted dependency disappeared: {name}")
            continue
        try:
            actual = hashlib.sha256(found.read_bytes()).hexdigest()
        except OSError as e:
            failures.append(f"could not hash dependency {name}: {e}")
            continue
        if actual != expected:
            failures.append(f"accepted dependency changed: {name}")

    for action in executed:
        path = Path(action.result_path)
        try:
            if not path.is_file():
                failures.append(f"{action.filename}: result path does not exist ({path})")
                continue
            assertions = (
                list(session.materialization_plan.contract_assertions)
                if session.materialization_plan else []
            )
            format_result = validation.validate_artifact(path, assertions)
            store.log_event(
                session.session_id,
                "artifact_format_validated",
                {"file": action.filename, **format_result.model_dump()},
            )
            if not format_result.passed:
                failures.extend(
                    f"{action.filename}: {failure}"
                    for failure in format_result.failures
                )
                continue
            if binary_format_of(path.name):
                # Binary semantics are handled by the format validator and the
                # independent release reviewer. Decoding opaque bytes as UTF-8
                # only manufactures meaningless source checks.
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if not text.strip():
                failures.append(f"{action.filename}: file is empty/blank")
                continue
            syntax_failure = _source_syntax_failure(path, text)
            if syntax_failure:
                failures.append(f"{action.filename}: syntax check failed: {syntax_failure}")
                continue
            if action.role != Role.panelist:
                if _LEADING_ARTIFACT_HEADER.match(text):
                    failures.append(f"{action.filename}: leaked ARTIFACT protocol header into delivered content")
                    continue
                for failure in _matched_source_structure_failures(session, text):
                    failures.append(f"{action.filename}: {failure}")
                for failure in _revision_contract_failures(session, action.filename, text):
                    failures.append(f"{action.filename}: {failure}")
            if path.suffix.lower() in {".html", ".htm"}:
                try:
                    assembly.validate_template_directives(text)
                except assembly.AssemblyError as exc:
                    failures.append(
                        f"{action.filename}: assembly template contract failed: {exc}"
                    )
                    continue
                low = text.lower()
                has_open = "<!doctype" in low or "<html" in low
                if has_open and "</html>" not in low:
                    failures.append(f"{action.filename}: HTML document is incomplete (no closing </html>)")
                elif has_open:
                    tail = text[_html_doc_end(low):].strip()
                    if len(tail) > 40:  # commentary/fence leaked in after the document
                        failures.append(
                            f"{action.filename}: {len(tail)} chars of stray content after </html> "
                            "(not a clean single file)")
                # a fragment/partial (no <html> opening) is valid — only the
                # non-empty check above applies to it
            # RUNTIME: a web file must actually RUN. Reading it — even a complete,
            # well-formed document — cannot catch a first-frame crash (live: a
            # blind 5-judge vote shipped a Centipede that threw on load and
            # showed a black screen). Execute it headless; a throw is a failure.
            deferred_module_runtime = (
                path.suffix.lower() in {".js", ".mjs"}
                and bool(session.deferred_runtime_dependencies)
            )
            if deferred_module_runtime:
                store.log_event(
                    session.session_id,
                    "runtime_deferred",
                    {
                        "file": action.filename,
                        "waiting_for": list(session.deferred_runtime_dependencies),
                        "reason": "contract provider is still building; integration verifies assembled runtime",
                    },
                )
            elif smoke.is_web_file(path) and action.filename not in _smoke_checked:
                _smoke_checked.add(action.filename)
                dependency_sources = _runtime_dependency_sources(session, action.filename)
                dependency_problem = None
                combined = ""
                for dependency_name, dependency_text in dependency_sources:
                    combined = (combined + "\n\n" + dependency_text).strip()
                    dep_ran, dep_testable, dep_detail, _dep_dynamic = smoke.smoke_source(
                        combined, ".js")
                    if dep_testable and not dep_ran:
                        dependency_problem = (dependency_name, dep_detail)
                        break
                if dependency_problem:
                    dependency_name, dep_detail = dependency_problem
                    message = (
                        f"integration runtime deferred for {action.filename}: declared "
                        f"dependencies are incompatible at {dependency_name} ({dep_detail}); "
                        "the integration package must reconcile them"
                    )
                    if message not in session.unresolved:
                        session.unresolved.append(message)
                    store.log_event(
                        session.session_id, "runtime_dependency_incompatible",
                        {"file": action.filename, "dependency": dependency_name,
                         "detail": dep_detail[:300], "hard_failure": False},
                    )
                else:
                    dependency_prelude = "\n\n".join(
                        text for _name, text in dependency_sources)
                    ran, testable, detail, dynamic = smoke.smoke_test(
                        path, prelude=dependency_prelude)
                    if not ran:
                        try:
                            artifact_text = Path(path).read_text(
                                encoding="utf-8", errors="replace")
                        except OSError:
                            artifact_text = ""
                        if browser_acceptance.confirms_runtime_failure(
                                artifact_text, Path(action.filename).suffix,
                                prelude=dependency_prelude):
                            failures.append(
                                f"{action.filename}: does not run — {detail}")
                        else:
                            store.log_event(
                                session.session_id,
                                "smoke_false_rejection_overridden",
                                {"file": action.filename, "detail": detail[:300]})
                    elif testable:
                        store.log_event(session.session_id, "runtime_ok",
                                        {"file": action.filename, "dynamic": dynamic})
                        # A static/frozen render is NOT a hard failure (a report or a
                        # not-yet-started game is legitimately still) — but flag it so a
                        # possibly-unplayable delivery isn't reported as a clean success.
                        if dynamic is False:
                            session.unresolved.append(
                                f"{action.filename}: the delivered file renders a static "
                                "screen and showed no motion under simulated input — "
                                "verify it is actually interactive/playable")
        except OSError as e:
            failures.append(f"{action.filename}: verification error: {e}")

    # Static contract checks are independent evidence. Never suppress them just
    # because runtime smoke already found something: that masking caused a
    # dependency collision to hide the actual source syntax failure.
    failures.extend(_run_acceptance_checks(session, store, source_executed))

    if failures:
        message = "artifact verification failed: " + "; ".join(failures)
        session.unresolved.append(message)
        store.log_event(session.session_id, "artifact_verification_failed", {"failures": failures})
        active_repair = next(
            (attempt for attempt in reversed(session.repair_history)
             if attempt.status == "started"), None,
        )
        if active_repair is not None:
            recovery.finish_repair(session, active_repair, verified=False)
        failure = recovery.record_failure(
            session,
            stage="artifact_verification",
            category=(
                "missing_deliverable"
                if missing_required or missing_formats
                else "deterministic_validation"
            ),
            summary=message,
            evidence={"failures": failures},
            artifact_path=(
                missing_required[0]
                if missing_required else
                f"deliverable.{missing_formats[0]}"
                if missing_formats else
                executed[0].result_path
                if executed else ""
            ),
            responsible_owner=session.work_package_owner,
            producer_paths=(
                session.materialization_plan.producing_files
                if session.materialization_plan else []
            ),
        )
        session.recovery_state = RecoveryState.observing
        return False

    verified_hashes: dict[str, str] = {}
    for action in executed:
        if action.role == Role.panelist or not action.result_path:
            continue
        try:
            verified_hashes[action.filename.replace("\\", "/")] = hashlib.sha256(
                Path(action.result_path).read_bytes()
            ).hexdigest()
        except OSError:
            continue
    session.verified_output_hashes = verified_hashes
    session.phase = "objective_validated"
    session.artifact_lineage = [
        ArtifactLineage(
            path=name,
            sha256=digest,
            produced_by_action=next((
                action.args.get("build_action_id", action.action_id)
                for action in executed
                if action.filename.replace("\\", "/") == name
            ), ""),
            producing_files=list(
                session.materialization_plan.producing_files
                if session.materialization_plan else []
            ),
            input_hashes=dict(
                session.materialization_plan.input_hashes
                if session.materialization_plan else {}
            ),
            validator_ids=list(
                session.materialization_plan.validator_ids
                if session.materialization_plan else []
            ),
            verified_at=utcnow(),
        )
        for name, digest in verified_hashes.items()
    ]
    if session.materialization_plan:
        session.materialization_plan.status = "verified"
    checkpoint_record: dict = {}
    checkpoint_store = getattr(store, "checkpoints", None)
    checkpoint_paths: dict[str, Path] = {}
    for action in executed:
        name = action.filename.replace("\\", "/")
        path = Path(action.result_path) if action.result_path else None
        if name in verified_hashes and path is not None and path.is_file():
            checkpoint_paths[name] = path
    if checkpoint_store is not None and checkpoint_paths:
        try:
            checkpoint_record = checkpoint_store.seal_paths(
                goal_id=session.goal_id or session.session_id,
                package_id=session.work_package_id or "session",
                session_id=session.session_id,
                paths=checkpoint_paths,
                expected_hashes={
                    name: verified_hashes[name] for name in checkpoint_paths
                },
                parent_id=session.base_checkpoint_id,
                state="verified_candidate",
                evidence={"validator_ids": list(
                    session.materialization_plan.validator_ids
                    if session.materialization_plan else []
                )},
            )
            session.candidate_checkpoint_id = checkpoint_record["checkpoint_id"]
        except (OSError, ValueError) as exc:
            store.log_event(
                session.session_id, "checkpoint_seal_failed",
                {"detail": str(exc)[:500]},
            )
    active_repair = next(
        (attempt for attempt in reversed(session.repair_history)
         if attempt.status == "started"), None,
    )
    if active_repair is not None:
        learned_failure = next(
            (item for item in session.failure_records
             if item.failure_id == active_repair.failure_id),
            None,
        )
        recovery.finish_repair(
            session, active_repair, verified=True,
            changed_files=verified_hashes.keys(),
            after_hashes=verified_hashes,
            verification_evidence={"artifact_hashes": verified_hashes},
            result_checkpoint_id=session.candidate_checkpoint_id,
        )
        profiles = getattr(store, "seat_profiles", None)
        if profiles is not None and active_repair.owner:
            try:
                profiles.remember_verified_recovery(
                    active_repair.owner,
                    fault_signature=(learned_failure.fault_signature
                                     if learned_failure else active_repair.failure_id),
                    category=(learned_failure.category
                              if learned_failure else "artifact_verification"),
                    strategy=active_repair.strategy,
                    changed_files=verified_hashes.keys(),
                    session_id=session.session_id,
                )
            except OSError as exc:
                store.log_event(
                    session.session_id, "seat_memory_write_failed",
                    {"seat": active_repair.owner, "reason": str(exc)[:300]},
                )
    recovery.seal_checkpoint(
        session,
        checkpoint_id=session.candidate_checkpoint_id,
        artifact_hashes=verified_hashes,
        action_ids=[action.action_id for action in executed],
    )
    store.log_event(
        session.session_id,
        "artifact_verification_passed",
        {"files": [a.result_path for a in executed], "hashes": verified_hashes},
    )
    return True


def _pause_for_input(
    session: Session, manager: SessionManager, store: LogStore,
    exc: AgentInputRequired, purpose: str,
) -> Session:
    """An agent asked the human a question mid-call: record it and pause."""
    req = InputRequest(
        session_id=session.session_id,
        agent=exc.agent_name or "unknown",
        role=exc.role or Role.coordinator,
        round=session.current_round,
        purpose=purpose,
        question=exc.question,
        resume_token=exc.resume_token,
    )
    session.input_requests.append(req)
    session.stop_reason = "agent needs user input"
    store.log_event(session.session_id, "input_requested", req.model_dump())
    manager.transition(session, SessionStatus.awaiting_input)
    return session


def resume_with_input(
    session: Session,
    manager: SessionManager,
    registry: AgentRegistry,
    governance: Governance,
    store: LogStore,
    role_agents: Optional[dict[Role, str]],
    req: InputRequest,
    result: AdapterResult,
    attempt_duration_ms: Optional[int] = None,
) -> Session:
    """Continue a session after the human answered an agent's question.
    `result` is the completed output of the previously paused call."""
    sid = session.session_id
    session.agent_calls += 1  # the resumed call was a real agent call
    session.agent_call_attempts += 1
    session.agent_attempt_duration_ms += int(
        result.duration_ms if attempt_duration_ms is None else attempt_duration_ms
    )
    # The human's answer joins the session context as a coordinator
    # contribution — later agent calls are fresh backend tasks and would
    # otherwise never see it (they'd re-ask the same question).
    session.contributions.append(
        Contribution(
            round=req.round, role=Role.coordinator, agent="user",
            content=f"User was asked: {req.question}\nUser answered: {req.answer}",
        )
    )
    contribution = Contribution(
        round=req.round, role=req.role, agent=req.agent,
        content=result.content, model=getattr(result, "model", None),
        tokens=result.tokens, duration_ms=result.duration_ms,
    )
    session.contributions.append(contribution)
    store.log_event(
        sid, "contribution",
        {"round": req.round, "role": req.role.value, "agent": req.agent,
         "chars": len(result.content), "resumed_after_input": True},
    )

    if req.purpose == "compose":
        manager.transition(session, SessionStatus.composing)
        session.final = parse_final(session, result.content)
        if session.final:
            session.final.authors = [req.agent]
        else:
            session.final = fallback_final(
                session, "summarizer answer after user input was unparseable")
        return _finish_composed(session, manager, session.council, registry, store)

    # Deliberation pause: the human answered an agent's question mid-run; the
    # answer (and the resumed call's output) are now in the session context.
    # Collect any files the resumed answer produced, then re-enter the lead flow
    # to finish — execution, verification, continuation, and composition.
    session.current_round = req.round
    _collect_proposals(session, store)
    return _deliberate(session, manager, registry, governance, store, role_agents)
