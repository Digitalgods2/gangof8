"""Planned builds, part 3: checking the finished set as a whole, tracing a fault back to
the package that caused it, and delivering everything in one approved step."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

from . import (
    assembly, browser_acceptance, config, executor, goals, recovery, rounds, smoke, validation,
)
from .agent_calls import _agent_call
from .artifacts import parse_proposals
from .cancellation import SessionCancelled
from .models import (
    ApprovalPolicy, CouncilMember, FinalAnswer, Goal, GoalMilestone, InputRequest,
    ProposedAction, RecoveryState, ReviewStatus, Role, Session, SessionStatus, utcnow,
)
from .seat_health import classify_failure, UNAVAILABLE_STATES

# Shared browser-global namespace detection for assembled multi-file bundles.
# Roots are established either as `<x>.NS = <x>.NS || {...}` (any receiver
# alias — window, globalThis, or an IIFE's `global` parameter) or literally
# `window.NS = {...}`; modules then attach exports as `NS.Member = ...` or
# `window.NS.Member = ...`.
_ASSEMBLY_NS_ROOT_RE = re.compile(
    r"\b[\w$]+\.([A-Za-z_$][\w$]*)\s*=\s*[\w$]+\.\1\s*\|\|\s*\{"
)

_ASSEMBLY_WINDOW_ROOT_RE = re.compile(
    r"\bwindow\.([A-Za-z_$][\w$]*)\s*=\s*\{"
)


def _assembly_member_assign_re(namespace: str) -> str:
    """Pattern matching an export attachment `NS.Member =` (not `==`/`===`),
    with an optional single receiver prefix such as `window.` or `global.`."""
    return rf"\b(?:[\w$]+\.)?{re.escape(namespace)}\.([A-Za-z_$][\w$]*)\s*=(?!=)"


class GoalRelease:
    @staticmethod
    def _goal_release_files(goal: Goal) -> list[str]:
        """Return only the explicit user-facing manifest, never all staging.

        Package ``required_files`` are internal build inputs.  Treating every one
        as a deliverable leaked source trees and test harnesses into goals that
        requested one final artifact.
        """
        files: list[str] = []
        for package in goal.milestones:
            for name in package.release_files:
                normalized = name.replace("\\", "/")
                if normalized not in files:
                    files.append(normalized)
        return files

    @staticmethod
    def _release_baselines(files: list[str], destination: str) -> dict[str, Optional[str]]:
        root = Path(destination)
        out: dict[str, Optional[str]] = {}
        for name in files:
            try:
                path = executor.resolve_in_workspace(root, name)
                out[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            except (OSError, executor.ExecutionError):
                out[name] = None
        return out

    def _authorize_goal_release(
        self, session: Session, *, linked_goal: Optional[Goal] = None,
    ) -> Session:
        """Create exactly one approval-bearing action for the complete manifest."""
        destination = session.delivery_root or session.established_root
        if not destination:
            raise ValueError("final delivery folder has not been selected")
        files = list(session.required_files)
        baselines = self._release_baselines(files, destination)
        stage = Path(session.workspace_root or "")
        source_hashes = dict(session.release_verified_hashes)
        missing_seals = [name for name in files if not source_hashes.get(name)]
        if missing_seals:
            raise ValueError(
                "cannot authorize release without final verified hashes: "
                + ", ".join(missing_seals)
            )
        for name in files:
            try:
                path = executor.resolve_in_workspace(stage, name)
                if not path.is_file():
                    raise OSError("staged file is missing")
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                if actual != source_hashes[name]:
                    raise OSError("staged bytes changed after final verification")
            except (OSError, executor.ExecutionError) as exc:
                raise ValueError(
                    f"cannot authorize an unhashable staged release file {name}: {exc}"
                ) from exc
        action = ProposedAction(
            session_id=session.session_id,
            kind="promote_batch",
            role=Role.implementer,
            filename=f"final batch ({len(files)} files)",
            args={
                "files": json.dumps(files),
                "baselines": json.dumps(baselines),
                "source_hashes": json.dumps(source_hashes),
            },
        )
        session.proposed_actions = [action]
        approval = self.governance.authorize_action(session, action)
        if approval is None:
            raise RuntimeError("final batch unexpectedly bypassed its approval gate")
        action.approval_id = approval.approval_id
        if approval.status == "approved":
            action.status = "approved"
            self.store.save_session(session)
            self.store.log_event(
                session.session_id, "final_batch_approval_auto_resolved",
                {"approval_id": approval.approval_id,
                 "policy": session.approval_policy.value},
            )
            return self._finish_goal_release(
                session, True, linked_goal=linked_goal,
            )
        action.status = "awaiting_approval"
        if session.status == SessionStatus.awaiting_input:
            self.manager.transition(session, SessionStatus.deliberating)
        self.manager.transition(session, SessionStatus.awaiting_approval)
        session.stop_reason = "one final batch approval needed"
        self.store.save_session(session)
        return session

    def _verify_goal_release(self, goal: Goal, session: Session) -> bool:
        """Verify an assembled batch deterministically or by an independent frontier."""
        session.release_verified_hashes = {}
        release_packages = [package for package in goal.milestones if package.release_files]
        stage = Path(goal.staging_root)
        deterministic_release = bool(release_packages) and all(
            self._assembly_contract(package)[0] == assembly.HTML_INLINE
            for package in release_packages
        )
        deterministic_preflight: dict = {}
        expected_hashes = {
            name.replace("\\", "/"): package.accepted_hashes.get(
                name.replace("\\", "/"), "")
            for package in release_packages for name in package.release_files
        }
        format_failures: list[str] = []
        format_evidence: list[dict] = []
        assertions = list(
            (goal.outcome_contract or {}).get("acceptance_criteria") or []
        )
        for name in session.required_files:
            try:
                path = executor.resolve_in_workspace(stage, name)
                raw = path.read_bytes()
            except (OSError, executor.ExecutionError) as exc:
                format_failures.append(f"{name}: release file is unavailable ({exc})")
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if expected_hashes.get(name) != digest:
                format_failures.append(
                    f"{name}: staged bytes do not match the package's accepted hash"
                )
                continue
            result = validation.validate_artifact(path, assertions)
            format_evidence.append({"file": name, **result.model_dump()})
            format_failures.extend(
                f"{name}: {failure}" for failure in result.failures
            )
        for package in release_packages:
            portfolio_names = self._portfolio_package_names(package)
            if not portfolio_names:
                continue
            for name in package.release_files:
                try:
                    path = executor.resolve_in_workspace(stage, name)
                except executor.ExecutionError as exc:
                    format_failures.append(f"{name}: {exc}")
                    continue
                format_failures.extend(
                    f"{name}: {failure}"
                    for failure in self._portfolio_report_failures(
                        path, portfolio_names, final_report=True,
                        task_text=package.task_text,
                    )
                )
        self.store.log_event(
            session.session_id, "release_format_validated",
            {"verdict": "FAIL" if format_failures else "PASS",
             "files": format_evidence, "failures": format_failures},
        )
        if format_failures:
            session.quality_gate = {
                "verdict": "FAIL", "stage": "release_format_validation",
                "files": format_evidence, "remaining_defects": format_failures,
            }
            session.unresolved.extend(format_failures)
            session.stop_reason = "strict final-artifact validation failed"
            session.outcome = "failed_verification"
            self.manager.transition(session, SessionStatus.composing)
            session.final = FinalAnswer(
                answer="The final artifact failed deterministic format or hash validation and was not released.",
                confidence="low", risks_unresolved=list(session.unresolved),
                next_action="Repair the producing source identified by the validation evidence.",
            )
            self.manager.transition(session, SessionStatus.failed)
            self.store.save_session(session)
            return False
        if deterministic_release:
            failures: list[str] = []
            verified_hashes: dict[str, str] = {}
            expected = {
                name: package.accepted_hashes.get(name, "")
                for package in release_packages for name in package.release_files
            }
            for name in session.required_files:
                try:
                    path = executor.resolve_in_workspace(stage, name)
                    raw = path.read_bytes()
                except (OSError, executor.ExecutionError) as exc:
                    failures.append(f"{name}: unavailable during deterministic release verification ({exc})")
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                verified_hashes[name] = digest
                if not expected.get(name) or digest != expected[name]:
                    failures.append(f"{name}: staged bytes no longer match the accepted assembly output")
                    continue
                content = raw.decode("utf-8", errors="replace")
                ran, testable, detail, _dynamic = smoke.smoke_source(
                    content, Path(name).suffix or ".txt"
                )
                if testable and not ran:
                    failures.append(f"{name}: {detail}")
            deterministic_preflight = {
                "verdict": "FAIL" if failures else "PASS",
                "stage": "deterministic_assembly_release",
                "verifier": "coordinator",
                "files": list(session.required_files),
                "hashes": verified_hashes,
                "remaining_defects": failures,
            }
            session.quality_gate = dict(deterministic_preflight)
            self.store.log_event(
                session.session_id, "deterministic_release_verified",
                {"verdict": session.quality_gate["verdict"],
                 "files": list(session.required_files), "failures": failures},
            )
            if failures:
                session.unresolved.extend(failures)
                session.stop_reason = "deterministic final-batch verification failed"
                session.outcome = "failed_verification"
                self.manager.transition(session, SessionStatus.composing)
                session.final = FinalAnswer(
                    answer="The deterministic assembly changed or failed its runtime check and was not released.",
                    confidence="low", risks_unresolved=list(session.unresolved),
                    next_action="Restore the accepted staged inputs and resume the goal.",
                )
                self.manager.transition(session, SessionStatus.failed)
                self.store.save_session(session)
                return False
            # Integrity is necessary, but it is not semantic acceptance. Continue
            # into the independent checklist below; deterministic concatenation
            # must never bypass product-quality review again.

        def run_browser_acceptance() -> tuple[list[dict], list[str]]:
            evidence: list[dict] = []
            failures: list[str] = []
            for name in session.required_files:
                if Path(name).suffix.lower() not in {".html", ".htm"}:
                    continue
                try:
                    path = executor.resolve_in_workspace(stage, name)
                    result = browser_acceptance.browser_acceptance(path)
                except (OSError, executor.ExecutionError) as exc:
                    failures.append(f"{name}: browser acceptance could not start ({exc})")
                    continue
                record = {
                    "file": name,
                    "passed": result.passed,
                    "interactive": result.interactive,
                    "testable": result.testable,
                    "detail": result.detail,
                    "browser": result.browser,
                    "errors": list(result.errors),
                }
                evidence.append(record)
                if result.interactive and not result.passed:
                    failures.append(f"{name}: {result.detail}")
            return evidence, failures

        browser_evidence, browser_failures = run_browser_acceptance()
        self.store.log_event(
            session.session_id,
            "browser_release_verified",
            {
                "verdict": "FAIL" if browser_failures else "PASS",
                "files": len(browser_evidence),
                "failures": browser_failures,
            },
        )

        if not browser_failures:
            objective_paths: dict[str, Path] = {}
            objective_hashes: dict[str, str] = {}
            for name in session.required_files:
                path = executor.resolve_in_workspace(stage, name)
                objective_paths[name] = path
                objective_hashes[name] = hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
            objective_checkpoint = self.checkpoints.seal_paths(
                goal_id=goal.goal_id,
                package_id="__release__",
                session_id=session.session_id,
                paths=objective_paths,
                expected_hashes=objective_hashes,
                parent_id=goal.active_verified_checkpoint_id,
                state="objective_validated",
                evidence={
                    "format_validation": format_evidence,
                    "deterministic_preflight": deterministic_preflight,
                    "browser_acceptance": browser_evidence,
                },
            )
            session.base_checkpoint_id = objective_checkpoint["checkpoint_id"]
            goal.active_verified_checkpoint_id = objective_checkpoint[
                "checkpoint_id"
            ]
            goal.phase = "objective_validated"
            session.phase = "objective_validated"
            self._record_work_item(
                goal, "__release__", "objective_validated", "completed",
                session_id=session.session_id,
                checkpoint_id=objective_checkpoint["checkpoint_id"],
            )

        def seal_verified_hashes() -> dict[str, str]:
            sealed: dict[str, str] = {}
            checkpoint_paths: dict[str, Path] = {}
            for name in session.required_files:
                path = executor.resolve_in_workspace(stage, name)
                if not path.is_file():
                    raise OSError(f"verified release file disappeared: {name}")
                sealed[name] = hashlib.sha256(path.read_bytes()).hexdigest()
                checkpoint_paths[name] = path
            checkpoint = self.checkpoints.seal_paths(
                goal_id=goal.goal_id,
                package_id="__release__",
                session_id=session.session_id,
                paths=checkpoint_paths,
                expected_hashes=sealed,
                parent_id=goal.active_verified_checkpoint_id,
                state="release_verified",
                evidence={
                    "criteria": [
                        item.model_dump() for item in session.criteria
                    ],
                    "quality_gate": dict(session.quality_gate),
                },
            )
            session.release_verified_hashes = sealed
            session.candidate_checkpoint_id = checkpoint["checkpoint_id"]
            goal.active_verified_checkpoint_id = checkpoint["checkpoint_id"]
            goal.phase = "release_ready"
            session.phase = "release_ready"
            self._record_work_item(
                goal,
                "__release__",
                "release_ready",
                "completed",
                session_id=session.session_id,
                checkpoint_id=checkpoint["checkpoint_id"],
            )
            session.quality_gate["verified_hashes"] = dict(sealed)
            session.quality_gate["checkpoint_id"] = checkpoint["checkpoint_id"]
            return sealed

        enabled_frontier = [
            seat for seat in self._frontier_seats()
            if seat in self.panel and seat in self.registry.names()
        ]
        release_owners = {
            seat for package in goal.milestones if package.release_files
            for seat in (
                package.owner,
                *(author for record in package.output_provenance.values()
                  for author in record.get("authors") or []),
            ) if seat
        }
        registered = self.registry.names()
        other_seats = [
            seat for seat in dict.fromkeys([*self.panel, *sorted(registered)])
            if seat in registered and seat not in release_owners
            and seat not in ("system", "mock")
        ]
        if not enabled_frontier and not other_seats:
            if not deterministic_release and not browser_failures:
                session.quality_gate = {
                    "verdict": "SKIPPED", "detail": "no second model is enabled",
                    "browser_acceptance": browser_evidence,
                }
                try:
                    seal_verified_hashes()
                except (OSError, executor.ExecutionError) as exc:
                    browser_failures = [f"could not seal verified release bytes: {exc}"]
                else:
                    self.store.save_session(session)
                    return True
            detail = (
                "; ".join(browser_failures)
                if browser_failures else
                "deterministic assembly passed integrity checks, but no independent "
                "frontier seat is enabled for semantic acceptance"
            )
            session.quality_gate = {
                "verdict": "FAIL", "detail": detail,
                "deterministic_preflight": deterministic_preflight,
                "browser_acceptance": browser_evidence,
            }
            session.unresolved.append(detail)
            session.stop_reason = "semantic final-batch verification unavailable"
            session.outcome = "failed_verification"
            self.manager.transition(session, SessionStatus.composing)
            session.final = FinalAnswer(
                answer="The assembled batch passed integrity checks but was not released without semantic review.",
                confidence="low", risks_unresolved=list(session.unresolved),
                next_action="Enable an independent frontier seat and resume the goal.",
            )
            self.manager.transition(session, SessionStatus.failed)
            self.store.save_session(session)
            return False
        verifier_pool = [
            seat for seat in enabled_frontier if seat not in release_owners
        ]
        healthy_pool = [
            seat for seat in verifier_pool
            if not self.seat_health.is_unavailable(seat)
        ]
        # Independent fallback: any other enabled seat that did not author the
        # release. Frontier seats stay first; the fallback only matters when
        # they cannot answer (a live goal failed while its only independent
        # frontier seat sat behind a session limit and Gemini was idle).
        # Drawn from every registered seat, like the deliverable review: the
        # duo panel is [claude, codex], so a panel-only pool left a healthy
        # Gemini out and the release paused anyway.
        fallback_pool = [
            seat for seat in other_seats
            if seat not in verifier_pool
            and not self.seat_health.is_unavailable(seat)
        ]
        # Prefer seats that can actually answer; if health has marked every
        # candidate unavailable, keep the original pool so the transport
        # retry/UNAVAILABLE path reports honestly rather than aborting here.
        verifier_pool = (healthy_pool + fallback_pool) or verifier_pool or other_seats
        verifier_name = verifier_pool[0] if verifier_pool else None
        if verifier_name is None:
            detail = (
                "no independent frontier release engineer is available after "
                f"excluding release owner(s): {', '.join(sorted(release_owners)) or 'none'}"
            )
            session.quality_gate = {"verdict": "FAIL", "detail": detail}
            session.unresolved.append(detail)
            session.stop_reason = "frontier final-batch verification failed"
            session.outcome = "failed_verification"
            self.manager.transition(session, SessionStatus.composing)
            session.final = FinalAnswer(
                answer="The assembled final batch was not released because independent frontier verification was unavailable.",
                confidence="low", risks_unresolved=list(session.unresolved),
                next_action="Restore a second frontier seat and resume the goal.",
            )
            self.manager.transition(session, SessionStatus.failed)
            self.store.save_session(session)
            return False

        def read_files() -> list[tuple[str, str]]:
            loaded: list[tuple[str, str]] = []
            for name in session.required_files:
                path = executor.resolve_in_workspace(stage, name)
                suffix = path.suffix.lower()
                if suffix == ".pdf":
                    try:
                        from pypdf import PdfReader
                        reader = PdfReader(str(path), strict=True)
                        body = "\n\n".join(
                            f"--- PAGE {index + 1} ---\n{page.extract_text() or ''}"
                            for index, page in enumerate(reader.pages)
                        )
                        metadata = dict(reader.metadata or {})
                        body = (
                            "[STRICTLY PARSED PDF TEXT FOR SEMANTIC REVIEW]\n"
                            f"Metadata: {metadata}\nPages: {len(reader.pages)}\n\n{body}"
                        )
                    except Exception as exc:
                        body = f"[PDF text extraction failed after format validation: {exc}]"
                elif suffix in self._DERIVED_SUFFIXES:
                    body = (
                        f"[BINARY ARTIFACT: {path.stat().st_size} bytes. The exact "
                        "file is available in the verifier working directory and "
                        "passed deterministic format validation.]"
                    )
                else:
                    body = path.read_text(encoding="utf-8", errors="replace")
                loaded.append((name, body))
            return loaded

        review_root = Path(config.SANDBOX_ROOT) / f"release-review-{session.session_id}"

        def write_review_copy() -> str:
            """A disposable directory holding the exact release bytes, used as
            the verifier CLI's working directory. Agentic CLIs inspect "their
            workspace" with tools and trust it over inline prompt text — codex
            FAILed a passing game with "frogger.html is absent from the
            workspace" because it ran from the empty neutral sandbox. A copy
            (not the staging dir itself) so a verifier's shell experiments can
            never mutate accepted staged bytes."""
            import shutil as _shutil
            if review_root.exists():
                _shutil.rmtree(review_root, ignore_errors=True)
            review_root.mkdir(parents=True, exist_ok=True)
            for name in session.required_files:
                source = executor.resolve_in_workspace(stage, name)
                target = review_root / name.replace("\\", "/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
            return str(review_root)

        files = read_files()
        total_edits = 0
        for attempt in range(max(1, config.FRONTIER_VERIFY_ATTEMPTS)):
            if attempt:
                browser_evidence, browser_failures = run_browser_acceptance()
            if not browser_failures:
                # The current real-browser run is the authority on
                # browser-detected defects: register entries recorded by
                # earlier runs describe a state that no longer exists, and
                # feeding them to the verifier as open defects sends it
                # hunting for problems that are already fixed. The bare
                # no-usable-repair note is meta-history, not a defect.
                goal.release_defects = [
                    entry for entry in goal.release_defects
                    if "browser acceptance failed" not in str(entry)
                    and str(entry) != (
                        "verifier rejected the batch without a usable "
                        "implementation repair"
                    )
                ]
            release_defect_register = list(dict.fromkeys(
                [*goal.release_defects, *browser_failures]
            ))
            prompt = rounds.frontier_release_prompt(
                session, files, defect_register=release_defect_register,
                repair_attempt=attempt) + (
                "\n\nWORKSPACE NOTE: your working directory contains the exact "
                "release file bytes under review — identical to the inline "
                "copies above. Inspect them with your tools freely. Never "
                "report a file as missing without listing the directory first."
            )
            review_cwd = write_review_copy()
            # A verifier CLI that exits, times out, or reports capacity did NOT
            # judge the batch — a real release recorded "verifier rejected
            # release" over a codex "model is at capacity" outage, for a game
            # that had just PASSED real-browser acceptance. Rotate through the
            # eligible independent seats with a short backoff, and when none
            # can run, report the verifier as UNAVAILABLE (retryable via
            # resume), never as a rejection.
            answer = None
            transport_error = ""
            # A hard-unavailable seat (quota, auth, missing CLI) is dropped for
            # the rest of this release instead of being retried: a live goal
            # spent all three attempts on a seat behind a session limit.
            dead_seats: set[str] = set()
            attempts = max(
                config.RELEASE_VERIFIER_TRANSPORT_RETRIES + 1, len(verifier_pool))
            for transport_attempt in range(attempts):
                live_seats = [s for s in verifier_pool if s not in dead_seats]
                if not live_seats:
                    break
                seat = live_seats[transport_attempt % len(live_seats)]
                if seat not in enabled_frontier:
                    self.store.log_event(
                        session.session_id, "release_verifier_fallback",
                        {"agent": seat, "reason": "no independent frontier seat could answer"},
                    )
                member = CouncilMember(role=Role.panelist, agent=seat, active=True)
                try:
                    answer = _agent_call(
                        session, self.registry, self.store, member, prompt,
                        timeout_s=config.FRONTIER_VERIFY_TIMEOUT,
                        cwd=review_cwd,
                    )
                    verifier_name = seat
                    break
                except Exception as e:
                    # Do not absorb explicit cancellation; the goal
                    # cancellation path owns that state transition.
                    if isinstance(e, SessionCancelled):
                        raise
                    transport_error = str(e)
                    self.store.log_event(
                        session.session_id, "release_verifier_transport_failed",
                        {"agent": seat, "attempt": transport_attempt + 1,
                         "detail": transport_error[:300]},
                    )
                    if classify_failure(transport_error) in UNAVAILABLE_STATES:
                        dead_seats.add(seat)
                        continue  # another seat may answer now; no backoff
                    if transport_attempt < attempts - 1:
                        time.sleep(config.RELEASE_VERIFIER_TRANSPORT_BACKOFF)
            if answer is None:
                session.quality_gate = {
                    "verifier": verifier_name, "verdict": "UNAVAILABLE",
                    "detail": (
                        "release verifier did not run (transport failure): "
                        f"{transport_error}"
                    )[:400],
                    "browser_acceptance": browser_evidence,
                }
                session.unresolved.append(
                    "release verification could not run — the verifier seat was "
                    "unavailable; the batch was NOT judged. Resume the goal to "
                    "retry verification."
                )
                session.stop_reason = "frontier release verifier unavailable"
                session.outcome = "failed_verification"
                self.manager.transition(session, SessionStatus.composing)
                session.final = FinalAnswer(
                    answer=(
                        "The assembled batch passed deterministic and browser "
                        "checks but its independent verification could not run."
                    ),
                    confidence="low", risks_unresolved=list(session.unresolved),
                    next_action="Resume the goal to retry the release verifier.",
                )
                self.manager.transition(session, SessionStatus.failed)
                self.store.save_session(session)
                return False
            criteria = rounds.frontier_acceptance_criteria(session)
            report = rounds.parse_frontier_review(
                answer.content,
                criteria,
                checkpoint_id=(goal.active_verified_checkpoint_id
                               or session.base_checkpoint_id),
                reviewer=verifier_name,
            )
            session.review_attempts.append(report)
            goal.review_attempts.append(report)
            verdict, checks, defects = rounds.parse_frontier_verdict(answer.content)
            if report.status == ReviewStatus.protocol_invalid:
                # No CHECK lines, no DEFECT lines, no VERDICT at all — the
                # turn produced real output (this is not a transport
                # failure) but never performed an actual review. A real
                # goal saw a verifier CLI propose exploratory tool calls
                # ("Tool: bash" ... list the directory) and stop there
                # instead of reading the results and continuing; treating
                # that as a genuine rejection burned a fault-streak attempt
                # on the package owner and overwrote real defects an
                # earlier round had already found with a meaningless
                # "missing acceptance checks: ALL" placeholder. Retry with
                # a fresh call before ever attributing this to the code.
                self.store.log_event(
                    session.session_id, "release_verifier_protocol_invalid",
                    {"agent": verifier_name, "attempt": attempt + 1,
                     "response_chars": len(answer.content or ""),
                     "detail": report.protocol_detail},
                )
                if attempt + 1 < config.FRONTIER_VERIFY_ATTEMPTS:
                    continue
                session.quality_gate = {
                    "verifier": verifier_name, "verdict": "UNAVAILABLE",
                    "detail": (
                        "release verifier did not complete a review (incomplete "
                        "turn, no checks or defects emitted)"
                    ),
                    "review_status": report.status.value,
                    "checkpoint_id": report.checkpoint_id,
                    "browser_acceptance": browser_evidence,
                }
                session.unresolved.append(
                    "release verification could not complete — the verifier's "
                    "turn ended without reviewing the release; the batch was NOT "
                    "judged. Resume the goal to retry verification."
                )
                session.stop_reason = "frontier release verifier unavailable"
                session.outcome = "failed_verification"
                self.manager.transition(session, SessionStatus.composing)
                session.final = FinalAnswer(
                    answer=(
                        "The assembled batch passed deterministic and browser "
                        "checks but its independent verification did not complete."
                    ),
                    confidence="low", risks_unresolved=list(session.unresolved),
                    next_action="Resume the goal to retry the release verifier.",
                )
                self.manager.transition(session, SessionStatus.failed)
                self.store.save_session(session)
                return False
            checks = [
                {
                    "id": item.criterion_id,
                    "status": item.status.upper(),
                    "detail": item.detail,
                }
                for item in report.criteria
            ]
            defects = [
                str(item.get("description") or "")
                for item in report.defects if item.get("description")
            ]
            # Advisory findings stay visible in remaining_defects but are never
            # typed as release-blocking or routed to the producer as repairs.
            advisory = {
                str(item.get("description") or "")
                for item in report.defects if not item.get("blocks_release", True)
            }
            verdict = (
                "PASS" if report.status in {
                    ReviewStatus.passed, ReviewStatus.nonblocking
                } else "FAIL"
            )
            # Reviewers diagnose immutable checkpoint bytes; they never become
            # an untracked second author. Any attempted rewrite is evidence of
            # a protocol/ownership violation and routes back to the producer.
            proposed_repairs = [action for action in parse_proposals(
                session.session_id, answer.content, Role.implementer)
                if action.kind in ("edit_file", "write_file")
                and action.filename in session.required_files
            ]
            if proposed_repairs:
                verdict = "FAIL"
                defects.append(
                    "release reviewer attempted to rewrite owner-controlled bytes; "
                    "route the diagnosed issue to the accountable producer"
                )
            if browser_failures:
                verdict = "FAIL"
                defects = list(dict.fromkeys(browser_failures + defects))
            missing_checks: list[str] = []
            default_targets = list(dict.fromkeys(
                path
                for package in release_packages
                for path in (
                    package.materialization_plan.producing_files
                    if package.materialization_plan else package.required_files
                )
            )) if len(release_packages) == 1 else []
            blocking_defects = [
                {
                    "criterion_id": str(check.get("id") or ""),
                    "description": str(check.get("detail") or ""),
                    "severity": "error",
                    "blocks_release": True,
                    "observed_checkpoint_id": report.checkpoint_id,
                    "target_producer_paths": default_targets,
                }
                for check in checks
                if str(check.get("status") or "").upper() == "FAIL"
            ]
            blocking_defects.extend({
                "criterion_id": "",
                "description": defect,
                "severity": "error",
                "blocks_release": True,
                "observed_checkpoint_id": report.checkpoint_id,
                "target_producer_paths": default_targets,
            } for defect in defects if defect not in advisory)
            session.quality_gate = {
                "verifier": verifier_name,
                "verdict": verdict,
                "review_status": report.status.value,
                "checkpoint_id": report.checkpoint_id,
                "checks": checks,
                "remaining_defects": defects,
                "blocking_defects": blocking_defects,
                "missing_checks": missing_checks,
                "attempt": attempt + 1,
                "repairs_applied": total_edits,
                "browser_acceptance": browser_evidence,
            }
            if deterministic_preflight:
                session.quality_gate["deterministic_preflight"] = deterministic_preflight
            self.store.log_event(
                session.session_id, "frontier_final_batch_verdict",
                {"agent": verifier_name, "verdict": verdict,
                 "checks": len(checks), "defects": len(defects),
                 "attempt": attempt + 1},
            )
            if verdict == "PASS":
                try:
                    seal_verified_hashes()
                except (OSError, executor.ExecutionError) as exc:
                    session.quality_gate["verdict"] = "FAIL"
                    session.quality_gate["detail"] = (
                        f"could not seal verified release bytes: {exc}"
                    )
                    break
                session.outcome = "succeeded"
                goal.release_defects = []
                # The release is the only proof an assembly fault is truly
                # resolved; the streak intentionally persists across provider
                # rebuilds (see _maybe_advance_goal) and resets only here.
                goal.assembly_fault_streak = {}
                self.store.save_session(session)
                return True
            # A valid semantic FAIL ends this reviewer pass immediately. The
            # typed defect below opens a producer-owned repair branch; only a
            # protocol-invalid turn is retried against the unchanged checkpoint.
            break

        detail = session.quality_gate.get("detail") or (
            "; ".join(session.quality_gate.get("remaining_defects") or [])
            or "semantic acceptance did not pass"
        )
        retry_defects = list(session.quality_gate.get("remaining_defects") or [])
        # A verifier that FAILs specific acceptance checks without a usable
        # repair leaves its whole critique inside `checks`; losing it here
        # made the next verification start from scratch and stranded the
        # goal with no path back to the responsible package.
        for check in (session.quality_gate.get("checks") or []):
            if (str(check.get("status") or "").upper() == "FAIL"
                    and check.get("detail")):
                entry = f"acceptance {check.get('id') or 'check'}: {check['detail']}"
                if entry not in retry_defects:
                    retry_defects.append(entry)
        if detail and detail not in retry_defects:
            retry_defects.append(detail)
        goal.release_defects = list(dict.fromkeys(
            [*goal.release_defects, *retry_defects]
        ))
        session.unresolved.append(f"frontier final-batch verifier rejected release: {detail}")
        session.stop_reason = "frontier final-batch verification failed"
        session.outcome = "failed_verification"
        self.manager.transition(session, SessionStatus.composing)
        session.final = FinalAnswer(
            answer=(
                "The assembled final batch failed independent frontier "
                "verification and was not offered for approval. "
                f"Verifier detail: {detail[:1000]}"
            ),
            confidence="low", risks_unresolved=list(session.unresolved),
            next_action="Repair the accountable producer, then rerun objective and semantic verification.",
        )
        self.manager.transition(session, SessionStatus.failed)
        self.store.save_session(session)
        return False

    @staticmethod
    def _goal_call_budget(goal: Goal) -> int:
        """Effective model-call budget: per-goal override, else the config
        default. <= 0 disables the cap."""
        return goal.model_calls_budget or config.GOAL_MAX_MODEL_CALLS

    @staticmethod
    def _goal_cost_report(goal: Goal) -> str:
        by_seat = ", ".join(
            f"{seat} {count}" for seat, count in sorted(
                goal.model_calls_by_seat.items(), key=lambda kv: (-kv[1], kv[0]))
        ) or "no completed calls"
        return f"{goal.model_calls_used} model calls ({by_seat})"

    def _successful_session_calls(self, session: Session) -> dict[str, int]:
        """Return exact successful calls, with a legacy-session fallback.

        Current sessions increment ``successful_agent_calls`` at the same
        transaction boundary as ``agent_call_finished``. Older saved sessions
        predate that field, so recover the authoritative events from their log.
        Only fixtures/very old sessions without either signal fall back to
        contributions; those are capped at attempted calls so deterministic
        coordinator summaries cannot inflate the total.
        """
        explicit = {
            str(seat): int(count)
            for seat, count in (session.successful_agent_calls or {}).items()
            if int(count) > 0
        }
        if explicit:
            return explicit

        from_events: dict[str, int] = {}
        path = self.store.session_log_path(session.session_id)
        if path.exists():
            try:
                for line in path.read_text(encoding="utf-8").splitlines():
                    record = json.loads(line)
                    if record.get("event") != "agent_call_finished":
                        continue
                    seat = str((record.get("payload") or {}).get("agent") or "")
                    if seat:
                        from_events[seat] = from_events.get(seat, 0) + 1
            except (OSError, json.JSONDecodeError):
                from_events = {}
        if from_events:
            return from_events

        remaining = max(0, int(session.agent_call_attempts))
        legacy: dict[str, int] = {}
        for contribution in session.contributions:
            if remaining <= 0:
                break
            seat = str(contribution.agent or "")
            if not seat or seat == "system":
                continue
            legacy[seat] = legacy.get(seat, 0) + 1
            remaining -= 1
        return legacy

    def _count_goal_session(self, goal: Goal, session: Session) -> None:
        """Fold a session's spend into the goal ledger exactly once.

        agent_call_attempts includes timeouts and transport failures — those
        cost real time and often real money, so they count; contributions
        attribute the completed calls per seat for the report.
        """
        if session.session_id in goal.counted_session_ids:
            return
        goal.counted_session_ids.append(session.session_id)
        attempts = int(session.agent_call_attempts)
        reserved = [
            item for item in goal.model_call_reservations
            if item.get("session_id") == session.session_id
        ]
        unreserved_attempts = max(0, attempts - len(reserved))
        goal.model_calls_used += unreserved_attempts
        successful = self._successful_session_calls(session)
        # New calls were attributed to their dispatched seat at reservation
        # time. Only legacy/unreserved attempts need the old terminal fold.
        if not reserved:
            for seat, count in successful.items():
                goal.model_calls_by_seat[seat] = (
                    goal.model_calls_by_seat.get(seat, 0) + int(count))
        unattributed = (
            max(0, attempts - sum(int(n) for n in successful.values()))
            if not reserved else unreserved_attempts
        )
        if unattributed:
            goal.model_calls_by_seat["unattributed_attempts"] = (
                goal.model_calls_by_seat.get("unattributed_attempts", 0)
                + unattributed
            )

    def _pause_goal_over_budget(self, goal: Goal) -> bool:
        """Phase 3 cap: a goal at/over budget pauses with a cost report
        instead of spending further; mutates the goal only — callers own
        persistence. Resume grants another default block."""
        budget = self._goal_call_budget(goal)
        if budget <= 0 or goal.model_calls_used < budget:
            return False
        if goal.approval_policy == ApprovalPolicy.god_mode:
            goal.status = "failed"
            goal.recovery_state = RecoveryState.manual_intervention_required
            goal.last_error = (
                f"goal call budget exhausted after {self._goal_cost_report(goal)} "
                f"against {budget}; God mode will not wait for an approval or "
                "silently buy more attempts"
            )[:300]
            self._sys_log("goal_budget_exhausted",
                {"goal_id": goal.goal_id, "used": goal.model_calls_used,
                 "budget": budget, "policy": "god_mode"},
            )
            return True
        goal.status = "paused"
        goal.last_error = (
            f"goal call budget reached: {self._goal_cost_report(goal)} against "
            f"a budget of {budget}; pausing for cost review — resume grants "
            f"another {config.GOAL_MAX_MODEL_CALLS} calls"
        )[:300]
        self._sys_log("goal_budget_reached",
            {"goal_id": goal.goal_id, "used": goal.model_calls_used,
             "budget": budget, "by_seat": dict(goal.model_calls_by_seat)},
        )
        return True

    def _grant_budget_extension(self, goal_id: str) -> None:
        """An explicit human resume of a budget-paused goal IS the cost
        review: grant one more default block and clear the pause reason."""
        goal = self.goals.claim_worker_lease(goal_id, {"paused"})
        if goal is None:
            return
        token = goal.worker_lease
        try:
            goal.model_calls_budget = (
                self._goal_call_budget(goal) + config.GOAL_MAX_MODEL_CALLS)
            goal.last_error = ""
            self.goals.save_owned(goal, token)
            self._sys_log("goal_budget_extended",
                {"goal_id": goal_id, "budget": goal.model_calls_budget},
            )
        finally:
            self.goals.release_worker_lease(goal_id, token)

    def _mark_stale_assembly_packages(self, goal: Goal) -> bool:
        """Reopen any done assembly package whose accepted output was built
        from input bytes other packages have since rebuilt.

        Deterministic assembly records the exact source/template hashes it
        expanded (``assembly_result``). If a provider package was rebuilt
        afterwards, the accepted HTML is a fossil of superseded inputs —
        releasing it re-verifies (and re-fails on) defects the inputs no
        longer have. One real goal recovered a stale assembly this way and
        was headed into a frontier release of an HTML expanded from the old
        stylesheet. Mutates the goal only; callers own persistence and
        scheduling. Returns True when a package was reopened.
        """
        current_accepted: dict[str, str] = {}
        for package in goal.milestones:
            if package.status == "done":
                current_accepted.update(package.accepted_hashes)
        reopened = False
        for package in goal.milestones:
            if package.status != "done" or not package.session_id:
                continue
            if self._assembly_contract(package)[0] != assembly.HTML_INLINE:
                continue
            session = self.manager.load(package.session_id)
            if session is None:
                continue
            recorded = dict(
                (session.assembly_result or {}).get("source_hashes") or {})
            template_name = (session.assembly_template or "").replace("\\", "/")
            template_hash = str(
                (session.assembly_result or {}).get("template_hash") or "")
            if template_name and template_hash:
                recorded.setdefault(template_name, template_hash)
            stale = sorted(
                name for name, digest in recorded.items()
                if current_accepted.get(name) not in (None, digest)
            )
            if not stale:
                continue
            package.status = "pending"
            package.session_id = None
            goal.current_index = package.index
            goal.release_status = "not_started"
            goal.release_session_id = None
            goal.last_error = (
                "accepted assembly output is stale — inputs were rebuilt "
                "after acceptance (" + ", ".join(stale[:6]) + "); reassembling"
            )
            self._sys_log("assembly_reopened_stale_inputs",
                {"goal_id": goal.goal_id, "package": package.index + 1,
                 "stale": stale[:12]},
            )
            reopened = True
        return reopened

    def _reusable_goal_release(
        self, goal: Goal, files: list[str],
    ) -> Optional[Session]:
        """Return a previously verified release turn whose bytes still match.

        A server/process fault can happen after semantic verification but before
        the final promotion transaction.  Repeating the frontier review spends
        money without adding evidence.  Reuse is therefore allowed only when
        every sealed release hash still matches the current staging bytes.
        """
        candidates: list[Session] = []
        for meta in self.store.list_sessions(limit=None):
            if meta.get("goal_id") != goal.goal_id:
                continue
            session_id = str(meta.get("session_id") or "")
            session = self.manager.load(session_id) if session_id else None
            if session is None or not session.goal_release:
                continue
            if session.status not in {
                SessionStatus.deliberating, SessionStatus.awaiting_approval,
            }:
                continue
            if session.outcome != "succeeded":
                continue
            if str((session.quality_gate or {}).get("verdict") or "").upper() != "PASS":
                continue
            hashes = dict(session.release_verified_hashes or {})
            if any(not hashes.get(name) for name in files):
                continue
            stage = Path(goal.staging_root)
            valid = True
            for name in files:
                try:
                    path = executor.resolve_in_workspace(stage, name)
                    valid = bool(
                        path.is_file()
                        and hashlib.sha256(path.read_bytes()).hexdigest()
                        == hashes[name]
                    )
                except (OSError, executor.ExecutionError):
                    valid = False
                if not valid:
                    break
            if valid:
                candidates.append(session)
        return max(candidates, key=lambda item: item.updated_at) if candidates else None

    def _resume_reusable_goal_release(
        self, goal: Goal, session: Session,
    ) -> None:
        """Resume the deterministic promotion step without another model call."""
        goal.release_session_id = session.session_id
        goal.status = "awaiting_release"
        goal.release_status = "awaiting_approval"
        goal.phase = "semantic_review_passed"
        self.goals.save(goal)

        pending = next(
            (approval for approval in session.approvals
             if approval.status == "pending"),
            None,
        )
        if pending is not None and goal.approval_policy != ApprovalPolicy.god_mode:
            if session.status == SessionStatus.deliberating:
                self.manager.transition(session, SessionStatus.awaiting_approval)
            self.store.save_session(session)
            return

        # A promotion authorization captures destination baselines. Re-create
        # it after an interrupted transaction so a file changed while the app
        # was down is detected against a fresh, explicit audit record. God mode
        # resolves the new in-contract action immediately; manual mode asks once.
        if session.status == SessionStatus.awaiting_approval:
            self.manager.transition(session, SessionStatus.deliberating)
        for approval in session.approvals:
            if approval.status == "pending":
                approval.status = "denied"
                approval.resolved_at = utcnow()
                approval.resolved_by = "release_reconciliation_superseded"
                self.store.log_event(
                    session.session_id,
                    "approval_superseded",
                    {"approval_id": approval.approval_id,
                     "reason": "fresh destination baseline required"},
                )
        session.proposed_actions = [
            action for action in session.proposed_actions
            if action.kind != "promote_batch"
        ]
        self.store.save_session(session)
        self.store.log_event(
            session.session_id,
            "verified_release_resumed",
            {"goal_id": goal.goal_id, "model_calls_added": 0},
        )
        self._authorize_goal_release(session, linked_goal=goal)
        self._adopt_finished_release(goal)

    def _adopt_finished_release(self, goal: Goal) -> None:
        """God mode can authorize and complete the release synchronously.

        Reflect that durable result in the leased object the caller is about to
        save, instead of overwriting it with awaiting_release."""
        persisted = (self.goals.get(goal.goal_id)
                     if goal.approval_policy == ApprovalPolicy.god_mode else None)
        if persisted is not None:
            goal.status = persisted.status
            goal.release_status = persisted.release_status
            goal.last_error = persisted.last_error
            goal.recovery_state = persisted.recovery_state
            goal.phase = persisted.phase
            goal.work_items = list(persisted.work_items)

    def _resume_release_after_restart(self, goal_id: str) -> None:
        """Every package is done; redo the release step and save what it decided."""
        with self._goal_locks[goal_id]:
            goal = self.goals.claim_worker_lease(
                goal_id, {"running", "draining", "awaiting_release"})
            if goal is None:
                return
            token = goal.worker_lease
            try:
                goal.status = "running"
                self._prepare_goal_release(goal)
            except Exception as e:  # noqa: BLE001 - Resume must stay possible
                goal.status = "paused"
                goal.last_error = f"final release could not restart: {e}"[:300]
                self._sys_log("goal_paused", {"goal_id": goal_id, "reason": goal.last_error})
            finally:
                self.goals.save_owned(goal, token)
                self.goals.release_worker_lease(goal_id, token)
        if goal.status == "running":
            # Release prep reopened a package instead of opening a release.
            self._start_ready_packages(goal, background=True)

    def _prepare_goal_release(self, goal: Goal) -> None:
        """Create the final review session after every package has staged cleanly."""
        if self._mark_stale_assembly_packages(goal):
            # A pending assembly package now exists; the caller's normal
            # scheduling path rebuilds it from current inputs before any
            # release session is opened or paid for.
            return
        if self._pause_goal_over_budget(goal):
            # Release verification spends frontier calls; a goal at budget
            # pauses for cost review before opening the session.
            return
        files = self._goal_release_files(goal)
        goal.release_files = files
        if not files:
            if goals.requires_delivery_contract(goal.text):
                goal.status = "paused"
                goal.release_status = "failed"
                goal.last_error = "final release has no verified output files"
                self._sys_log("goal_release_blocked",
                    {"goal_id": goal.goal_id, "reason": goal.last_error},
                )
                return
            goal.status = "completed"
            goal.release_status = "released"
            self._sys_log("goal_completed", {"goal_id": goal.goal_id})
            return
        reusable = self._reusable_goal_release(goal, files)
        if reusable is not None:
            self._resume_reusable_goal_release(goal, reusable)
            return
        session = self._open(
            f"[FINAL BATCH RELEASE] {goal.text}\nReview and release all staged package outputs together.",
            "goal-release", None, None,
            outcome_contract=goal.outcome_contract,
            execution_profile=goal.execution_profile,
            routing_decision=goal.routing_decision,
            playbook_id=goal.playbook_id,
            approval_policy=goal.approval_policy,
        )
        session.goal_id = goal.goal_id
        session.goal_epoch = goal.epoch
        session.goal_release = True
        # Semantic verification must evaluate the original brief, not the short
        # coordinator wrapper used to create this release session.
        session.task.text = goal.text
        session.task.original_text = goal.text
        if goal.criteria:
            session.criteria = list(goal.criteria)
        else:
            goal.criteria = rounds.canonical_acceptance_criteria(session)
        session.base_checkpoint_id = goal.active_verified_checkpoint_id
        session.phase = "objective_validated"
        session.collaboration_mode = "build_team"
        session.delivery_mode = "final_batch"
        session.workspace_root = goal.staging_root
        session.established_root = goal.established_root
        session.delivery_root = goal.delivery_root
        session.required_files = files
        session.panel = []
        self.store.save_session(session)
        self.manager.transition(session, SessionStatus.classified)
        self.manager.transition(session, SessionStatus.deliberating)
        goal.release_session_id = session.session_id
        goal.status = "awaiting_release"
        goal.release_status = "verifying"
        goal.phase = "semantic_review"
        # The release session link is a prerequisite of God mode's synchronous
        # promotion. Persist it before verification/authorization so the final
        # transaction can never reload a stale goal and report an incomplete
        # release state after all artifact gates passed.
        self.goals.save(goal)
        verified = self._verify_goal_release(goal, session)
        self._count_goal_session(goal, session)
        if not verified:
            gate = dict(session.quality_gate or {})
            blocking_defects = list(gate.get("blocking_defects") or [])
            release_packages = [
                package for package in goal.milestones if package.release_files
            ]
            diagnostic = session.stop_reason or "frontier final-batch verification failed"
            # The owner must see WHAT the reviewer found, not only that it
            # failed: a live repair was sent "verification failed" and rewrote
            # a verified 80KB generator blind.
            findings = [
                (f"{item.get('criterion_id')}: " if item.get("criterion_id") else "")
                + str(item.get("description") or "").strip()
                for item in blocking_defects
                if str(item.get("description") or "").strip()
            ]
            if findings:
                diagnostic = (
                    "release reviewer found: " + " | ".join(dict.fromkeys(findings))
                )[:1200]
            target_package = next(
                (
                    package for package in release_packages
                    if set(
                        name.replace("\\", "/")
                        for item in blocking_defects
                        for name in (
                            item.get("target_producer_paths") or []
                        )
                    ) & set(
                        name.replace("\\", "/") for name in [
                            *package.required_files,
                            *package.release_files,
                            *(
                                package.materialization_plan.producing_files
                                if package.materialization_plan else []
                            ),
                        ]
                    )
                ),
                release_packages[0] if len(release_packages) == 1 else None,
            )
            auto_recover = bool(
                target_package is not None
                and gate.get("verdict") == "FAIL"
                and (
                    (
                        blocking_defects
                        and any(
                            item.get("target_producer_paths")
                            for item in blocking_defects
                        )
                    )
                    or gate.get("stage") in {
                    "release_format_validation", "deterministic_assembly_release"
                    }
                )
                and self._recover_failed_milestone(
                    goal, target_package, session,
                    "release_verification_rejected", diagnostic,
                )
            )
            if auto_recover:
                goal.release_status = "not_started"
                goal.release_session_id = None
                return
            failure = recovery.record_failure(
                goal,
                stage="release_verification",
                category="verification_failed",
                summary=diagnostic,
                evidence={"session_id": session.session_id,
                          "quality_gate": gate},
                responsible_owner=str((session.quality_gate or {}).get("verifier") or ""),
            )
            # A reviewer that could not RUN did not judge the batch: that is a
            # capacity outage, retryable once a seat recovers, never an
            # exhausted recovery. Only a real rejection fails a God-mode goal.
            verifier_unavailable = gate.get("verdict") == "UNAVAILABLE"
            goal.status = (
                "failed"
                if goal.approval_policy == ApprovalPolicy.god_mode
                and not verifier_unavailable
                else "paused"
            )
            if goal.status == "failed":
                recovery.mark_exhausted(goal, failure)
            goal.release_status = "failed_verification"
            goal.last_error = diagnostic
            return
        goal.status = "awaiting_release"
        if not (session.delivery_root or session.established_root):
            request = InputRequest(
                session_id=session.session_id, agent="system", role=Role.coordinator,
                round=0, purpose="promote_target", resume_token="",
                question=(
                    f"The complete goal batch is staged ({len(files)} files). Where should "
                    "the final batch go? Reply with one folder path. You will then see one "
                    "aggregate diff and approve the whole release once."
                ),
            )
            session.input_requests.append(request)
            session.stop_reason = "final batch needs a delivery target"
            goal.release_status = "awaiting_target"
            self.store.log_event(session.session_id, "input_requested", request.model_dump())
            self.manager.transition(session, SessionStatus.awaiting_input)
        else:
            goal.release_status = "awaiting_approval"
            goal.phase = "semantic_review_passed"
            self.goals.save(goal)
            self._authorize_goal_release(session, linked_goal=goal)
            self._adopt_finished_release(goal)

    @staticmethod
    def _assembly_runtime_interface_hint(
        loaded_sources: list[tuple[str, str]],
        all_sources: Optional[list[tuple[str, str]]] = None,
    ) -> str:
        """Describe browser-global paths earlier scripts require at runtime.

        Runtime errors such as ``cannot set ... fire`` reveal only the final
        property and caused expensive whole-package retries to add one field
        while dropping another. Recover the complete cross-file surface from
        the accepted consumers, including aliases such as
        ``var portalInput = window.NS.input``. Works for ANY shared window
        namespace the sources establish — an earlier version was hardcoded
        to one past project's ``ArcadePortal.input`` and silently did
        nothing for every other build.
        """
        namespaces: set[str] = set()
        # Roots may be DECLARED by a file that loads after the consumers being
        # scanned (that is often the fault itself), so detect them across the
        # whole declared order, not only the already-loaded prefix.
        for _name, text in (all_sources or loaded_sources):
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_NS_ROOT_RE.finditer(text))
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_WINDOW_ROOT_RE.finditer(text))
        if not namespaces:
            return ""
        requirements: list[tuple[str, list[str]]] = []
        for source_name, text in loaded_sources:
            paths: set[str] = set()
            for ns in sorted(namespaces):
                chains = [
                    m.group(1) for m in re.finditer(
                        rf"(?:window\.)?{re.escape(ns)}"
                        r"((?:\.[A-Za-z_$][\w$]*)+)",
                        text,
                    )
                ]
                alias_decl = re.compile(
                    rf"\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*"
                    rf"(?:window\.)?{re.escape(ns)}"
                    r"((?:\.[A-Za-z_$][\w$]*)+)\b"
                )
                for alias, base in alias_decl.findall(text):
                    for m in re.finditer(
                            rf"\b{re.escape(alias)}((?:\.[A-Za-z_$][\w$]*)+)",
                            text):
                        chains.append(base + m.group(1))
                for chain in chains:
                    pieces = [piece for piece in chain.split(".") if piece]
                    for size in range(1, len(pieces) + 1):
                        paths.add(f"{ns}." + ".".join(pieces[:size]))
            if paths:
                ordered = sorted(paths, key=lambda path: (path.count("."), path))
                requirements.append((source_name, ordered[:14]))

        if not requirements:
            return ""
        clauses = [
            f"{name} requires window paths [{', '.join(paths)}]"
            for name, paths in requirements[:3]
        ]
        return "cross-file interface mismatch: " + "; ".join(clauses)

    @staticmethod
    def _assembly_export_probe(ordered: list[tuple[str, str]]) -> str:
        """Fail-loud probe appended to a combined bundle before smoking it.

        Any shared-namespace export a file's own source assigns
        (``window.NS.Member = ...`` / ``NS.Member = ...`` where some file
        establishes ``window.NS``/``x.NS = x.NS || {}``) must actually EXIST
        once the page has loaded. A module-pattern file whose defensive guard
        bails at load — because a module it reads is loaded later in the
        template order — neither throws nor logs: it just silently never
        attaches its export, and the defect only surfaces as the entry
        point's "missing modules" complaint, far from the culprit. The probe
        turns that silence into a deterministic, attributable throw:
        ``MISSING_EXPORT NS.Member (declared in file)``. It runs two timer
        hops after the load event, so exports legitimately attached inside
        DOMContentLoaded/load handlers are not false positives. Textual
        detection can be fooled by an assignment mentioned only in a comment,
        so this probe is used for attribution of already-failing bundles, and
        the fault streak caps any misfire.
        """
        namespaces: set[str] = set()
        for _name, text in ordered:
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_NS_ROOT_RE.finditer(text))
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_WINDOW_ROOT_RE.finditer(text))
        if not namespaces:
            return ""
        checks: list[str] = []
        seen: set[tuple[str, str]] = set()
        for name, text in ordered:
            for ns in sorted(namespaces):
                for m in re.finditer(_assembly_member_assign_re(ns), text):
                    member = m.group(1)
                    if (ns, member) in seen:
                        continue
                    seen.add((ns, member))
                    checks.append(
                        f"if (!(window.{ns} && window.{ns}.{member} !== undefined)) "
                        f"throw new Error(\"MISSING_EXPORT {ns}.{member} "
                        f"(declared in {name})\");"
                    )
        if not checks:
            return ""
        return (
            "\n;window.addEventListener('load', function(){ "
            "setTimeout(function(){ setTimeout(function(){\n"
            + "\n".join(checks)
            + "\n}, 0); }, 0); });\n"
        )

    @staticmethod
    def _late_namespace_reads(
        blamed: str, ordered: list[tuple[str, str]],
    ) -> list[str]:
        """Shared-namespace members the blamed file reads whose attaching file
        loads LATER in the declared order — the deterministic signature of a
        load-order hazard, e.g. ``["Frogger.World (attached by world.js)"]``."""
        namespaces: set[str] = set()
        for _name, text in ordered:
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_NS_ROOT_RE.finditer(text))
            namespaces.update(
                m.group(1) for m in _ASSEMBLY_WINDOW_ROOT_RE.finditer(text))
        order = [name for name, _text in ordered]
        blamed_position = order.index(blamed) if blamed in order else -1
        if blamed_position < 0:
            return []
        blamed_text = ordered[blamed_position][1]
        late: list[str] = []
        for ns in sorted(namespaces):
            own = set(re.findall(_assembly_member_assign_re(ns), blamed_text))
            reads = set(re.findall(
                rf"\b(?:[\w$]+\.)?{re.escape(ns)}\.([A-Za-z_$][\w$]*)\b",
                blamed_text,
            )) - own
            for read in sorted(reads):
                provider_position = next(
                    (position for position, (_name, text) in enumerate(ordered)
                     if re.search(
                         rf"\b(?:[\w$]+\.)?{re.escape(ns)}\.{re.escape(read)}"
                         rf"\s*=(?!=)",
                         text)),
                    -1,
                )
                if provider_position > blamed_position:
                    late.append(
                        f"{ns}.{read} (attached by {order[provider_position]})")
        return late

    @classmethod
    def _describe_missing_export(
        cls, ns: str, member: str, declared_in: str,
        ordered: list[tuple[str, str]],
    ) -> tuple[str, str]:
        """Actionable blame for a module that silently failed to attach its
        export: name the missing attachment and, when the source shows it, the
        exact cross-module read whose provider loads later. This text lands
        verbatim in the owner's RETRY CORRECTION prompt, so it must state the
        constraint the rebuild has to satisfy — a bare symptom ("Renderer is
        missing") historically made the owner wrap its module in a defensive
        guard that silenced the crash and reproduced this very defect."""
        late = cls._late_namespace_reads(declared_in, ordered)
        detail = (
            f"{declared_in} never attached window.{ns}.{member}: its top-level "
            "code bailed out before the assignment ran"
        )
        if late:
            detail += (
                ". Root cause: it reads " + ", ".join(late) + " — loaded AFTER "
                "it in the template script order, so a script-load-time read "
                "sees undefined. Attach exports unconditionally at load time; "
                "look up other modules lazily inside functions when called"
            )
        return declared_in, detail

    @staticmethod
    def _style_contract_regression(session: Session) -> tuple[str, str]:
        """Statically reproduce the release browser gate's style-contract check.

        The browser gate fails a release whose rendered DOM classes are mostly
        unmatched by any stylesheet rule (coverage < 0.35 with >= 8 classes in
        use). That comparison needs no browser: class tokens in the staged
        template's markup vs class tokens in the staged stylesheets' selectors.
        Reproducing it here lets a failed release reopen the stylesheet's
        owner package with the exact unmatched class list, instead of praying
        the frontier verifier rewrites a whole stylesheet inline — which a
        real goal watched it decline to do, twice.

        Returns ``(css_path, detail)`` when the staged inputs reproduce the
        defect, else ``("", "")``.
        """
        if not session.workspace_root:
            return "", ""
        sources = list((session.assembly_result or {}).get("sources") or [])
        css_names = [
            str(name).replace("\\", "/") for name in sources
            if Path(str(name)).suffix.lower() == ".css"
        ]
        template = (session.assembly_template or "").replace("\\", "/")
        if not css_names or not template:
            return "", ""
        root = Path(session.workspace_root)
        try:
            html = executor.resolve_in_workspace(root, template).read_text(
                encoding="utf-8", errors="replace")
        except (OSError, executor.ExecutionError):
            return "", ""
        # Both class and id hooks count, exactly like the browser gate: a page
        # fully styled through #id selectors is a styled page. Keep this in
        # lockstep with browser_acceptance._style_contract_errors.
        used: set[str] = set()
        for quoted in re.finditer(r"class\s*=\s*\"([^\"]*)\"", html):
            used.update("." + name for name in quoted.group(1).split())
        for quoted in re.finditer(r"class\s*=\s*'([^']*)'", html):
            used.update("." + name for name in quoted.group(1).split())
        for quoted in re.finditer(r"id\s*=\s*\"([^\"]+)\"", html):
            used.add("#" + quoted.group(1).strip())
        for quoted in re.finditer(r"id\s*=\s*'([^']+)'", html):
            used.add("#" + quoted.group(1).strip())
        if len(used) < 8:
            return "", ""
        css_text = ""
        for name in css_names:
            try:
                css_text += "\n" + executor.resolve_in_workspace(
                    root, name).read_text(encoding="utf-8", errors="replace")
            except (OSError, executor.ExecutionError):
                continue
        covered = {
            token.group(0)
            for token in re.finditer(r"[.#][_a-zA-Z][_a-zA-Z0-9-]*", css_text)
        }
        matched = used & covered
        if len(matched) / len(used) >= 0.35:
            return "", ""
        missing = sorted(used - covered)
        target = css_names[0]
        detail = (
            f"{target} addresses only {len(matched)} of the {len(used)} "
            f"class/id hooks that the template {template} actually uses. The "
            "template markup and the stylesheet are ONE contract: keep the "
            "template's existing class and id names and write real rules for "
            "them — do NOT invent a different naming scheme. Hooks needing "
            "rules: " + ", ".join(missing[:24])
        )
        return target, detail

    def _semantic_release_target(
        self, release_session: Session, assembly_session: Session,
    ) -> tuple[str, str]:
        """Map a frontier verifier's FAILed acceptance checks to the staged
        file whose code they criticize.

        A verifier that fails the release on gameplay/content grounds (e.g.
        "``LANES`` places river rows below the median") without a usable
        inline repair used to strand the goal: the critique had no path back
        to the package that owns the criticized code, so resume could only
        re-run an identical verification. The check details quote the
        identifiers they judged in backticks; the file that DECLARES such an
        identifier (const/let/var/function/class) is deterministic to find,
        and its owner package is the right recipient of the critique. Files
        named outright in a detail count too. Returns ``(path, detail)`` with
        the matched critiques verbatim, or ``("", "")`` when nothing maps
        unambiguously.
        """
        checks = (release_session.quality_gate or {}).get("checks") or []
        failed = [
            check for check in checks
            if str(check.get("status") or "").upper() == "FAIL"
            and check.get("detail")
        ]
        if not failed or not assembly_session.workspace_root:
            return "", ""
        sources = list(
            (assembly_session.assembly_result or {}).get("sources") or [])
        template = (assembly_session.assembly_template or "").replace("\\", "/")
        if template:
            sources.append(template)
        loaded: list[tuple[str, str]] = []
        for name in sources:
            normalized = str(name).replace("\\", "/")
            try:
                text = executor.resolve_in_workspace(
                    Path(assembly_session.workspace_root), normalized,
                ).read_text(encoding="utf-8", errors="replace")
            except (OSError, executor.ExecutionError):
                continue
            loaded.append((normalized, text))
        if not loaded:
            return "", ""
        votes: dict[str, list[str]] = {}
        for check in failed:
            detail_text = str(check["detail"])
            entry = f"{check.get('id') or 'check'}: {detail_text}"
            matched_files: set[str] = set()
            for name, _text in loaded:
                if name in detail_text or Path(name).name in detail_text:
                    matched_files.add(name)
            for ident in set(re.findall(r"`([A-Za-z_$][\w$]{2,})`", detail_text)):
                definers = [
                    name for name, text in loaded
                    if re.search(
                        rf"\b(?:const|let|var|function|class)\s+{re.escape(ident)}\b",
                        text)
                ]
                if len(definers) == 1:
                    matched_files.add(definers[0])
            for name in matched_files:
                votes.setdefault(name, []).append(entry)
        if not votes:
            return "", ""
        blamed = max(votes, key=lambda name: len(votes[name]))
        return blamed, " | ".join(dict.fromkeys(votes[blamed]))

    def _assembly_runtime_failure_target(self, session: Session) -> tuple[str, str]:
        """Locate the accepted script that makes an assembled runtime fail.

        Deterministic assembly preserves a declared load order. Replaying those
        accepted JavaScript sources cumulatively identifies the point at which
        the bundle starts failing, without sending the expanded HTML back
        through a model context window. But the file whose ADDITION first
        flips the bundle from clean to failing is not necessarily the file
        whose CODE threw — a bug can sit dormant in an earlier dependency
        (only defined, never invoked) until a later entry-point file's
        lifecycle wiring finally calls it. So once a failing prefix is found,
        the captured stack trace's source line is mapped back through the
        known per-file line ranges of THAT prefix to find which file's own
        code was actually executing when it threw; that file is blamed
        instead of the merely-triggering one whenever the mapping succeeds.

        Each prefix also carries an export probe (see
        ``_assembly_export_probe``): a module that silently fails to attach
        its declared export — the no-throw shape a stack trace can never
        attribute — is caught at exactly the prefix that reproduces its real
        load environment, and blamed with the load-order constraint spelled
        out for the rebuild prompt.
        """
        if not session.workspace_root:
            return "", ""
        sources = list((session.assembly_result or {}).get("sources") or [])
        ordered: list[tuple[str, str]] = []
        for name in sources:
            normalized = str(name).replace("\\", "/")
            if Path(normalized).suffix.lower() not in {".js", ".mjs"}:
                continue
            try:
                path = executor.resolve_in_workspace(
                    Path(session.workspace_root), normalized,
                )
                text = path.read_text(encoding="utf-8")
            except (OSError, executor.ExecutionError, UnicodeError):
                continue
            ordered.append((normalized, text))
        combined = ""
        loaded_sources: list[tuple[str, str]] = []
        # (start_line, end_line, name) 1-based inclusive ranges within `combined`
        # for every file folded in so far, so a stack line can be mapped back.
        ranges: list[tuple[int, int, str]] = []
        for position, (normalized, text) in enumerate(ordered):
            # 1-based line number of the first character = newlines before it + 1.
            # Holds regardless of whether the preceding text ends in "\n".
            separator = "\n\n" if combined else ""
            prefix = combined + separator
            start = prefix.count("\n") + 1
            combined = prefix + text
            end = start + text.count("\n") - (1 if text.endswith("\n") else 0)
            ranges.append((start, end, normalized))
            probe = self._assembly_export_probe(ordered[:position + 1])
            ran, testable, detail, _dynamic, error_line = smoke.smoke_source_with_line(
                combined + probe, ".js")
            if testable and not ran:
                export = re.search(
                    r"MISSING_EXPORT ([\w$]+)\.([\w$]+) \(declared in (.+?)\)",
                    detail,
                )
                if export:
                    return self._describe_missing_export(
                        export.group(1), export.group(2), export.group(3), ordered)
                blamed = normalized
                for range_start, range_end, range_name in ranges:
                    if range_start <= error_line <= range_end:
                        blamed = range_name
                        break
                hints: list[str] = []
                if "undefined" in detail.lower():
                    legacy = self._assembly_runtime_interface_hint(
                        loaded_sources, ordered)
                    if legacy:
                        hints.append(legacy)
                    # A THROWN "undefined" crash needs the same load-order
                    # constraint as a silent bail: telling the owner only the
                    # symptom made one rebuild oscillate between the two
                    # shapes — guard added (silent bail), guard removed
                    # (throw) — without ever deferring the read.
                    late = self._late_namespace_reads(blamed, ordered)
                    if late:
                        hints.append(
                            f"load-order hazard: {blamed} reads "
                            + ", ".join(late)
                            + " — loaded AFTER it in the template script "
                            "order, so a script-load-time read sees undefined; "
                            "look up other modules lazily inside functions "
                            "when called, not at the top of the file"
                        )
                hint = "; ".join(hints)
                return blamed, f"{hint}; {detail}" if hint else detail
            loaded_sources.append((normalized, text))
        return "", ""

    def _assembly_failure_target(self, session: Session) -> tuple[str, str]:
        """Return the accepted input responsible for an assembly failure.

        New sessions persist structured blame from ``AssemblyError``.  The
        marker fallback keeps already-paused goals created by older versions
        recoverable without guessing from arbitrary model text.
        """
        gate = session.quality_gate or {}
        if gate.get("stage") != "deterministic_assembly":
            runtime_failure = next(
                (
                    issue for issue in reversed(session.unresolved)
                    if "artifact verification failed" in issue.lower()
                    and "does not run" in issue.lower()
                ),
                "",
            )
            if session.assembly_mode == assembly.HTML_INLINE and runtime_failure:
                runtime_path, runtime_detail = self._assembly_runtime_failure_target(session)
                if runtime_path:
                    session.quality_gate = {
                        "verdict": "FAIL",
                        "stage": "deterministic_assembly",
                        "detail": (
                            "assembled runtime became invalid at accepted dependency "
                            f"{runtime_path}: {runtime_detail}"
                        ),
                        "fault_scope": "dependency",
                        "fault_path": runtime_path,
                    }
                    self.store.save_session(session)
                    return "dependency", runtime_path
            return "", ""
        scope = str(gate.get("fault_scope") or "").lower()
        path = str(gate.get("fault_path") or "").replace("\\", "/")
        detail = str(gate.get("detail") or "").lower()
        if not scope:
            integrity_markers = (
                "assembly dependency is missing",
                "assembly dependency has no accepted hash",
                "assembly dependency changed after acceptance",
            )
            dependency_markers = (
                "assembly dependency is not utf-8 text",
                "cannot inline ",
                "inline stylesheet contains @import",
            )
            if any(marker in detail for marker in integrity_markers):
                scope = "integrity"
            elif any(marker in detail for marker in dependency_markers):
                scope = "dependency"
            elif any(marker in detail for marker in (
                "template", "directive", "external script",
                "stylesheet reference", "complete document",
            )):
                scope = "template"
        if scope == "template":
            path = session.assembly_template.replace("\\", "/")
        elif scope == "dependency" and not path:
            path = next(
                (name.replace("\\", "/") for name in session.runtime_dependencies
                 if name.replace("\\", "/").lower() in detail),
                "",
            )
        return scope, path

    def _invalidate_assembly_input_provider(
        self, goal: Goal, session: Session, assembly_index: int,
    ) -> Optional[GoalMilestone]:
        """Attribute deterministic assembly failure to its accepted input owner.

        The final assembly package cannot repair an accepted template or source
        file it does not own. Blacklist only the invalid upstream attempt so a
        retry preserves every healthy sibling package.
        """
        if (session.assembly_mode != assembly.HTML_INLINE
                or not session.assembly_template):
            return None
        scope, invalid_input = self._assembly_failure_target(session)
        if (scope == "template"
                and session.assembly_template == assembly.OWNER_TEMPLATE):
            return None
        if scope not in {"template", "dependency"} or not invalid_input:
            return None
        # Keep original case: this text is repeated to the rebuilding model,
        # and identifiers like window.Frogger.Renderer must survive verbatim.
        detail = str((session.quality_gate or {}).get("detail") or "")
        provider = next(
            (package for package in goal.milestones
             if package.index != assembly_index
             and invalid_input in {
                 name.replace("\\", "/") for name in package.required_files
             }),
            None,
        )
        if provider is None:
            return None
        streak_key = f"{provider.index}:{scope}:{invalid_input}"
        streak = goal.assembly_fault_streak.get(streak_key, 0) + 1
        goal.assembly_fault_streak[streak_key] = streak
        if streak > config.ASSEMBLY_FAULT_STREAK_LIMIT:
            goal.status = "paused"
            goal.last_error = (
                f"assembly attribution has blamed package {provider.index + 1} "
                f"for the same {scope} fault {streak - 1} times in a row without "
                f"resolving it ({invalid_input}); pausing for human review instead "
                "of rebuilding it again"
            )[:300]
            self.store.log_event(
                session.session_id,
                "assembly_fault_loop_detected",
                {
                    "goal_id": goal.goal_id,
                    "provider_package": provider.index + 1,
                    "fault_scope": scope,
                    "input": invalid_input,
                    "streak": streak,
                },
            )
            return None
        # Escalation ladder (ARCHITECTURE-REVIEW.md Phase 2): after the owner
        # has had its constrained retry, the package transfers to the
        # strongest frontier seat rather than going back to the same seat
        # with the same brief — one real fault cycled owner -> rebuild ->
        # same fault three times before the breaker finally paused it.
        escalated_from = ""
        if streak >= config.ASSEMBLY_FAULT_ESCALATE_AT:
            replacement = next(
                (seat for seat in self._frontier_seats()
                 if seat in self.panel and seat != provider.owner
                 and not self.seat_health.is_unavailable(seat)),
                None,
            )
            if replacement:
                escalated_from = provider.owner
                provider.owner = replacement
                self.store.log_event(
                    session.session_id, "assembly_fault_escalated",
                    {
                        "goal_id": goal.goal_id,
                        "provider_package": provider.index + 1,
                        "from_owner": escalated_from,
                        "to_owner": replacement,
                        "streak": streak,
                        "input": invalid_input,
                    },
                )
        provider.status = "failed"
        # Open a repair branch without destroying the accepted manifest. The
        # replacement may inspect these bytes, but cannot supersede them until
        # its own candidate passes the objective gates and is sealed.
        provider.repair_context = {
            "reason": "deterministic_assembly_failure",
            "fault_scope": scope,
            "fault_path": invalid_input,
            "base_checkpoint_id": provider.active_verified_checkpoint_id,
            "failed_session_id": session.session_id,
        }
        guidance = ""
        if "@import" in detail and "DELETE the @import" not in detail:
            # Sessions saved before the assembler's message became
            # prescriptive carry only the symptom; a real owner re-added its
            # Google-Fonts @import three times in a row on that text alone.
            guidance = (
                " Fix: the release is ONE self-contained HTML file with zero "
                "network fetches — DELETE the @import line entirely and use "
                "widely installed font stacks instead, e.g. font-family: "
                "'Courier New', monospace."
            )
        takeover = ""
        if escalated_from:
            takeover = (
                f" OWNERSHIP TAKEOVER: {escalated_from} failed to resolve this "
                f"same fault {streak - 1} time(s); you ({provider.owner}) are "
                "taking the package over. Author your own complete replacement "
                "from the contract — do not imitate the failed approach."
            )
        # 600, not 300: this exact text becomes the owner's RETRY CORRECTION
        # prompt, and load-order faults need room to state the constraint the
        # rebuild must satisfy — truncating it re-creates the blind rebuild
        # that reproduced the same defect.
        provider.acceptance_detail = (
            f"invalidated by deterministic assembly {scope}: {detail}{guidance}{takeover}"
        )[:700]
        event = (
            "assembly_template_provider_invalidated"
            if scope == "template" else
            "assembly_dependency_provider_invalidated"
        )
        self.store.log_event(
            session.session_id,
            event,
            {
                "goal_id": goal.goal_id,
                "assembly_package": assembly_index + 1,
                "provider_package": provider.index + 1,
                "provider_session_id": provider.session_id,
                "fault_scope": scope,
                "input": invalid_input,
                "reason": detail[:300],
            },
        )
        return provider

    @staticmethod
    def _release_response_excerpt(root: Path, files: list[str]) -> str:
        """Return a bounded deterministic summary for response-gated reports."""
        for name in files:
            if Path(name).suffix.casefold() not in {
                ".txt", ".md", ".rst", ".csv", ".json",
            }:
                continue
            path = root / name
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not text.strip():
                continue
            upper = text.upper()
            start = upper.find("EXECUTIVE SUMMARY")
            if start < 0:
                start = 0
            # A full portfolio ranking is commonly 4-8 KB. Keep enough to
            # include it all without copying a complete long report into the UI.
            return text[start:start + 12_000].strip()
        return ""

    def _finish_goal_release(
        self,
        session: Session,
        approved: bool,
        *,
        linked_goal: Optional[Goal] = None,
    ) -> Session:
        """Resolve the special one-action release session without another LLM run."""
        action = next((a for a in session.proposed_actions if a.kind == "promote_batch"), None)
        goal = linked_goal or (
            self.goals.get(session.goal_id) if session.goal_id else None
        )
        if action is None or goal is None or goal.release_session_id != session.session_id:
            raise ValueError("final-batch release state is incomplete")
        if not approved:
            action.status = "denied"
            action.error = "final batch approval denied; staged files retained"
            session.stop_reason = action.error
            session.outcome = "cancelled"
            self.manager.transition(session, SessionStatus.cancelled)
            goal.status = "paused"
            goal.release_status = "denied"
            goal.last_error = action.error
            self.goals.save(goal)
            return session
        action.status = "approved"
        self.manager.transition(session, SessionStatus.composing)
        try:
            destination = executor.execute(session, action, self.store.data_dir)
            action.status = "executed"
            action.result_path = destination
            files = json.loads(action.args.get("files", "[]"))
            root = Path(destination)
            session.files_changed.extend(str(root / name) for name in files)
            session.tools_called.append("promote_batch")
            paths = [str((root / name).resolve()) for name in files]
            response_required = any(
                item.gate == "response"
                for item in rounds.canonical_acceptance_criteria(session)
            )
            excerpt = (
                self._release_response_excerpt(root, files)
                if response_required else ""
            )
            answer = (
                "Released the complete verified goal batch in one transaction: "
                f"{len(files)} files.\n"
                + "\n".join(f"- {path}" for path in paths)
            )
            if excerpt:
                answer += "\n\nRequested summary from the released artifact:\n" + excerpt
            session.final = FinalAnswer(
                answer=answer,
                confidence="high", assumptions=[], risks_unresolved=[], next_action=None)
            session.outcome = "succeeded"
            session.stop_reason = "final batch released"
            self.manager.transition(session, SessionStatus.done)
            self.store.log_event(session.session_id, "final_batch_released",
                                 {"goal_id": goal.goal_id, "files": files,
                                  "destination": destination})
            goal.status = "completed"
            goal.release_status = "released"
            goal.phase = "released"
            session.phase = "released"
            self._record_work_item(
                goal, "__release__", "released", "completed",
                session_id=session.session_id,
                checkpoint_id=goal.active_verified_checkpoint_id,
            )
            goal.last_error = ""
            self.goals.save(goal)
        except Exception as e:  # noqa: BLE001
            action.status = "failed"
            action.error = str(e)
            session.outcome = "failed"
            session.stop_reason = f"final batch release failed: {e}"
            session.final = FinalAnswer(
                answer="The final batch was not released. The transaction failed and rollback was attempted.",
                confidence="low", assumptions=[], risks_unresolved=[str(e)],
                next_action="Review the conflict, then resume the goal to generate a fresh final diff.")
            self.manager.transition(session, SessionStatus.failed)
            goal.status = (
                "failed" if goal.approval_policy == ApprovalPolicy.god_mode else "paused"
            )
            goal.release_status = "failed"
            goal.last_error = session.stop_reason[:300]
            failure = recovery.record_failure(
                goal, stage="release", category="promotion_failed",
                summary=goal.last_error,
                evidence={"action_id": action.action_id, "error": str(e)},
            )
            if goal.approval_policy == ApprovalPolicy.god_mode:
                recovery.mark_exhausted(goal, failure)
            self.goals.save(goal)
        self.store.save_session(session)
        return session
