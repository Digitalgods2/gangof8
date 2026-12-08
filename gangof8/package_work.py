"""Writing one package of a planned build: the owner's version, what the other seats
add to it, and bringing both together."""

from __future__ import annotations

import ast
import hashlib
import re
from pathlib import Path
from typing import Optional

from . import assembly, config, executor, recovery, rounds, smoke
from .agent_calls import (
    _append_proposals, _fan_out, _package_call_timeout, _parse_proposals, _SESSION_LOCK,
    AgentCall, QualityGateFailed,
)
from .artifacts import (
    basename as _basename, clean_artifact_body as _clean_artifact_body, html_doc_end as
    _html_doc_end,
)
from .cancellation import SessionCancelled
from .delegation import _resolve_skill_requests, _SKILL_REQUEST_MARKER
from .governance import BudgetExceeded, Governance
from .logstore import LogStore
from .models import (
    CollaborationAssignment, Contribution, Council, CouncilMember, MaterializationMode,
    ProposedAction, Role, RoundSpec, Session, utcnow,
)
from .peer_review import _frontier_seats
from .registry import AgentError, AgentInputRequired
from .run_actions import _execute_actions
from .run_context import _prepare_in_place_revision, _revision_source_context, _revision_targets
from .sessions import SessionManager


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
