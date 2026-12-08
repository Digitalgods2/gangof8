"""One model call: which seat, how long it may take, what it may still spend, and the
record it leaves. Also the parallel fan-out and the reading of a reply's proposals."""

from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from . import cancellation, config, recovery
from .artifacts import parse_proposals as _parse_proposals_impl
from .cancellation import SessionCancelled
from .classifier import _ATTACHMENTS_MARKER
from .executor import CapabilityContractError, ExecutionError
from .governance import BudgetExceeded
from .logstore import LogStore
from .models import (
    ApprovalPolicy, Contribution, CouncilMember, MAX_AGENT_CALLS, MAX_WALL_SECONDS,
    ProposedAction, Role, Session, TaskType, utcnow,
)
from .registry import AgentCallStopped, AgentError, AgentInputRequired, AgentRegistry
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
