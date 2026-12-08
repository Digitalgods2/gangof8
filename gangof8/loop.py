"""Deliberation Loop — the 10-step coordinator loop (DESIGN.md section 3).

The Coordinator is code, not an agent. Every loop is bounded by the session
budgets; exceeding any cap force-stops with a partial answer.
"""

from __future__ import annotations

import re
import time
from typing import Optional

from concurrent.futures import ThreadPoolExecutor, wait

from . import assembly, cancellation, config, executor, recovery, rounds
from .agent_calls import (
    _agent_call, _append_proposals, _ensure_package_deadline, _fan_out, _has_proposals,
    _package_seconds_remaining, _package_time_available, _parse_proposals, _SESSION_LOCK,
    AgentCall, QualityGateFailed, ResearchUnavailable,
)
from .best_of import (
    _capture_panel_artifacts, _is_strict_best_of_n, _linked_candidate_envelope,
    _materialize_artifacts, _refresh_candidate_author_metrics, _run_best_of_n,
    _salvage_from_panel, _try_next_candidate,
)
from .cancellation import SessionCancelled
from .classifier import classify
from .composer import compose, fallback_final, parse_final
from .delegation import (
    _reply_has_artifact, _resolve_delegations, _resolve_skill_requests, _SKILL_REQUEST_MARKER,
)
from .governance import ApprovalRequired, BudgetExceeded, Governance
from .logstore import LogStore
from .models import (
    ApprovalPolicy, Complexity, Contribution, Council, CouncilMember, FinalAnswer, InputRequest,
    IntegrationProposal, ProposedAction, Role, RoundSpec, Session, SessionStatus, TaskType,
    utcnow,
)
from .package_work import (
    _adopt_owned_package_artifacts, _ensure_collaboration_assignments, _full_council_package,
    _package_author_jobs, _package_author_timeout, _package_baseline,
    _package_failover_assignments, _package_output_assignments, _prepare_deterministic_assembly,
    _record_package_job_results, _run_in_place_revision, _run_package_collaboration,
)
from .peer_review import (
    _frontier_seats, _maybe_ask_intent, _refine_classification, _review_deliverable,
    _review_seats,
)
from .registry import AdapterResult, AgentCallStopped, AgentError, AgentInputRequired, AgentRegistry
from .roles import build_council
from .run_actions import (
    _build_summary_final, _complete_truncated_artifacts, _council_confidence,
    _ensure_deliverable_promotes, _execute_actions, _failing_tests, _FILE_OUTPUT_KINDS,
    _repair_artifact_failure, _repair_missing_deliverable, _run_test_fix_loop,
    _suppress_package_promotes, _tests_failed, _verify_artifact_outputs,
)
from .run_context import (
    _accepted_dependency_context, _accepted_dependency_manifest, _conversation_overview,
    _ensure_session_materialization_plan, _established_overview, _has_executed_file_mutation,
    _has_usable_retrieved_research, _is_in_place_revision, _missing_deliverable_formats,
    _prepare_package_working_set, _readable_files, _requires_file_output,
    _requires_retrieved_research, _research_provenance_note, _WEB_FAILURES, _web_overview,
)
from .sessions import SessionManager
from .uploads import image_inputs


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
