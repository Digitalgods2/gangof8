"""Help a model asks for during its turn: governed skill requests, and work handed to
another seat."""

from __future__ import annotations

import re
from typing import Optional

from concurrent.futures import ThreadPoolExecutor

from . import config, executor, rounds
from .agent_calls import (
    _append_proposals, _execution_task, _MAX_FANOUT_WORKERS, _parse_proposals,
    _record_action_execution_failure, _SESSION_LOCK, AgentCall,
)
from .artifacts import basename as _basename, BLOCK_START as _BLOCK_START
from .executor import ExecutionError
from .governance import BudgetExceeded, Governance
from .logstore import LogStore
from .models import Contribution, Council, CouncilMember, ProposedAction, Role, Session, TaskType
from .registry import AgentError
from .rounds import _recent_context, role_instruction
from .skills import get_skill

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
