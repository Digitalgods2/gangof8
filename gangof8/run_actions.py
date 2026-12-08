"""Doing what was approved and checking that it worked: file writes, tests, delivery,
repairs, and the verification that decides whether a run succeeded."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Optional

from . import (
    assembly, browser_acceptance, config, executor, recovery, rounds, skills, smoke, validation,
)
from .agent_calls import (
    _append_proposals, _codifier, _execution_task, _parse_proposals,
    _record_action_execution_failure, AgentCall,
)
from .artifacts import (
    ARTIFACT_MARKER as _ARTIFACT_MARKER, basename as _basename, clean_artifact_body as
    _clean_artifact_body, html_doc_end as _html_doc_end, strip_code_fence as _strip_code_fence,
)
from .cancellation import SessionCancelled
from .classifier import binary_format_of
from .delegation import _resolve_skill_requests
from .executor import ExecutionError
from .governance import BudgetExceeded, Governance
from .logstore import LogStore
from .models import (
    ArtifactLineage, CouncilMember, FinalAnswer, InputRequest, ProposedAction, RecoveryState,
    Role, Session, SessionStatus, utcnow,
)
from .registry import AgentError, AgentInputRequired
from .run_context import (
    _build_outputs, _LEADING_ARTIFACT_HEADER, _matched_source_structure_failures,
    _missing_deliverable_formats, _readable_files, _revision_source_for, _revision_targets,
    _runtime_dependency_sources,
)
from .sessions import SessionManager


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


def _council_confidence(session: Session) -> str:
    """High confidence requires every scheduled council voice to stay available."""
    for item in session.unresolved:
        lower = item.lower()
        if (("dropped" in lower or "unavailable before run" in lower)
                and ("panel seat" in lower or "judge" in lower)):
            return "medium"
    return "high"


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
