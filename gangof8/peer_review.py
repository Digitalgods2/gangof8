"""The independent check every result gets from a seat that did not write it, and the
optional second look at what the user meant."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import classifier, config, intent, rounds
from .agent_calls import _agent_call
from .governance import BudgetExceeded
from .logstore import LogStore
from .models import (
    Classification, Council, CouncilMember, InputRequest, ProposedAction, Role, Session,
    SessionStatus, TaskType,
)
from .registry import AgentError, AgentInputRequired, AgentRegistry
from .run_context import _build_outputs
from .sessions import SessionManager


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
