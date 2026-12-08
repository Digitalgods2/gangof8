"""Planned builds, part 4: what happens when a package ends, and what the user can do
about a build: follow, cancel, resume, recover, or pick it up after a restart."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Optional

from . import assembly, cancellation, config, executor, recovery, reporting
from .artifacts import parse_proposals
from .models import ApprovalPolicy, Goal, GoalMilestone, RecoveryState, Role, Session, SessionStatus


class GoalProgress:
    def _maybe_advance_goal(self, session: Session, background: bool = False) -> None:
        """Advance only from the goal epoch that started this session."""
        if not session.goal_id:
            return
        with self._goal_locks[session.goal_id]:
            start = self._advance_goal(session, background)
        if start is not None:
            self._start_ready_packages(start, background=background)

    def _advance_goal(self, session: Session, background: bool) -> Optional[Goal]:
        """Record a finished package. Returns the goal when more work can start."""
        try:
            goal = None
            # Parallel completions queue on the goal lock. The lease can still be
            # held by a recovery command, so wait for it: giving up here would
            # drop a finished, paid package.
            for _ in range(3000):
                goal = self.goals.claim_worker_lease(
                    session.goal_id, {"running", "draining", "paused"})
                if goal is not None:
                    break
                current = self.goals.get(session.goal_id)
                if current is None or current.status not in ("running", "draining", "paused"):
                    return None
                time.sleep(0.02)
            if goal is None:
                raise RuntimeError("the goal stayed locked by another worker")
            token = goal.worker_lease
            schedule_ready = False
            try:
                idx = session.goal_milestone
                milestone = goal.milestones[idx] if (
                    idx is not None and 0 <= idx < len(goal.milestones)) else None
                if (milestone is None or milestone.session_id != session.session_id
                        or session.goal_epoch != goal.epoch):
                    return None
                # Fold this terminal session's spend into the goal ledger
                # before any branch saves; idempotent per session.
                self._count_goal_session(goal, session)
                self._merge_goal_research_provenance(
                    goal, milestone, session
                )
                if session.status == SessionStatus.done:
                    accepted, files, detail = self._goal_acceptance(session, milestone)
                    milestone.acceptance_detail = detail
                    if not accepted:
                        milestone.status = "failed"
                        auto_recover = self._recover_failed_milestone(
                            goal, milestone, session,
                            "acceptance_rejected", detail,
                        )
                        sibling_running = any(
                            item.status == "running" and item.index != idx
                            for item in goal.milestones
                        )
                        if not auto_recover and goal.status != "failed":
                            goal.status = "draining" if sibling_running else "paused"
                            goal.last_error = detail[:300]
                        self.goals.save_owned(goal, token)
                        self.store.log_event(session.session_id, "goal_milestone_rejected",
                                             {"goal_id": goal.goal_id, "milestone": idx + 1,
                                              "reason": detail,
                                              "auto_recovery": auto_recover})
                        if auto_recover:
                            self._pool.submit(
                                self._start_ready_packages,
                                goal.model_copy(deep=True), background,
                            )
                        return None
                    if goal.delivery_mode == "final_batch":
                        _, _, hashes = self._goal_stage_manifest(
                            session, milestone.required_files, goal.staging_root)
                    else:
                        _, _, hashes = self._goal_delivery_manifest(
                            session, milestone.required_files)
                    milestone.status = "done"
                    # Deliberately NOT clearing assembly_fault_streak here: a
                    # provider finishing a rebuild only means an attempt
                    # completed, not that the bundle-level fault is fixed. A
                    # real goal cycled release-fail -> blame renderer.js ->
                    # rebuild "done" (streak wiped right here) -> same fault
                    # again, so the loop breaker could never trip. The streak
                    # now survives until the release actually verifies.
                    milestone.files = list(files)
                    milestone.accepted_files = list(files)
                    milestone.accepted_hashes = {
                        name: hashes[name] for name in milestone.required_files if name in hashes
                    }
                    checkpoint_paths: dict[str, Path] = {}
                    if goal.delivery_mode == "final_batch":
                        for name in milestone.accepted_hashes:
                            try:
                                checkpoint_paths[name] = executor.resolve_in_workspace(
                                    Path(goal.staging_root), name
                                )
                            except executor.ExecutionError:
                                continue
                    else:
                        checkpoint_paths = {
                            name: Path(path) for name, path in zip(
                                milestone.required_files, files
                            ) if Path(path).is_file()
                        }
                    if checkpoint_paths:
                        checkpoint = self.checkpoints.seal_paths(
                            goal_id=goal.goal_id,
                            package_id=milestone.package_id,
                            session_id=session.session_id,
                            paths=checkpoint_paths,
                            expected_hashes=milestone.accepted_hashes,
                            parent_id=milestone.active_verified_checkpoint_id,
                            state="verified",
                            evidence={
                                "phase": "objective_validated",
                                "repair_mode": session.repair_mode,
                            },
                        )
                        milestone.active_verified_checkpoint_id = checkpoint[
                            "checkpoint_id"
                        ]
                        milestone.candidate_checkpoint_id = ""
                        session.candidate_checkpoint_id = checkpoint["checkpoint_id"]
                        goal.active_verified_checkpoint_id = checkpoint[
                            "checkpoint_id"
                        ]
                    if session.materialization_plan is not None:
                        milestone.materialization_plan = session.materialization_plan
                    milestone.last_good_checkpoint = dict(
                        session.last_good_checkpoint or {}
                    )
                    accepted_goal_hashes: dict[str, str] = {}
                    for completed_package in goal.milestones:
                        if completed_package.status == "done":
                            accepted_goal_hashes.update(
                                completed_package.accepted_hashes
                            )
                    recovery.seal_checkpoint(
                        goal,
                        checkpoint_id=milestone.active_verified_checkpoint_id,
                        package_id=milestone.package_id,
                        session_id=session.session_id,
                        artifact_hashes=accepted_goal_hashes,
                    )
                    active_repair = next(
                        (attempt for attempt in reversed(goal.repair_history)
                         if attempt.status == "started"
                         and attempt.owner == milestone.owner),
                        None,
                    )
                    if active_repair is not None:
                        recovery.finish_repair(
                            goal, active_repair, verified=True,
                            changed_files=milestone.accepted_files,
                            after_hashes=milestone.accepted_hashes,
                            verification_evidence={
                                "acceptance_detail": milestone.acceptance_detail,
                            },
                            result_checkpoint_id=(
                                milestone.active_verified_checkpoint_id
                            ),
                        )
                    if session.collaboration_assignments:
                        milestone.participation_reports = [
                            item.model_dump()
                            for item in session.collaboration_assignments
                        ]
                        baseline_identity = hashlib.sha256(
                            json.dumps(
                                session.collaboration_baseline,
                                sort_keys=True,
                            ).encode("utf-8")
                        ).hexdigest()[:24]
                        milestone.participation_checkpoint_id = (
                            "baseline_" + baseline_identity
                        )
                    milestone.repair_context = {}
                    milestone.resume_session_id = ""
                    milestone.phase = "objective_validated"
                    goal.phase = "objective_validated"
                    self._record_work_item(
                        goal,
                        milestone.package_id,
                        "objective_validated",
                        "completed",
                        session_id=session.session_id,
                        checkpoint_id=milestone.active_verified_checkpoint_id,
                    )
                    milestone.output_provenance = self._accepted_output_provenance(
                        session, milestone.required_files, milestone.accepted_hashes
                    )
                    milestone.summary = (session.final.answer if session.final else "")[
                        : config.GOAL_SUMMARY_MAX_CHARS]
                    self.store.log_event(session.session_id, "goal_milestone_done",
                                         {"goal_id": goal.goal_id, "milestone": idx + 1,
                                          "of": len(goal.milestones)})
                    remaining = [m.index for m in goal.milestones if m.status != "done"]
                    if goal.status == "draining":
                        if not any(m.status == "running" for m in goal.milestones):
                            goal.status = "paused"
                            failed = [m.index for m in goal.milestones if m.status == "failed"]
                            goal.current_index = min(failed or remaining or [len(goal.milestones)])
                            self._sys_log("goal_drained",
                                {"goal_id": goal.goal_id, "reason": goal.last_error},
                            )
                        self.goals.save_owned(goal, token)
                        return None
                    if not remaining:
                        if goal.delivery_mode == "final_batch" and goal.status == "running":
                            self._prepare_goal_release(goal)
                        elif goal.delivery_mode != "final_batch":
                            goal.status = "completed"
                            self._sys_log("goal_completed", {"goal_id": goal.goal_id})
                        if self.goals.save_owned(goal, token):
                            # Release prep may instead have reopened a stale
                            # assembly package; that rebuild must be scheduled,
                            # not left waiting for a human resume.
                            schedule_ready = goal.status == "running" and any(
                                m.status == "pending" for m in goal.milestones
                            )
                    else:
                        goal.current_index = min(remaining)
                        if self.goals.save_owned(goal, token):
                            schedule_ready = goal.status == "running"
                elif session.status == SessionStatus.failed:
                    milestone.status = "failed"
                    goal_status_before_attribution = goal.status
                    invalidated_provider = self._invalidate_assembly_input_provider(
                        goal, session, idx)
                    fault_loop_detected = (
                        invalidated_provider is None
                        and goal.status == "paused"
                        and goal_status_before_attribution != "paused"
                    )
                    if invalidated_provider is not None:
                        # This is an ownership-attribution correction, not a
                        # reason to make the human press Resume twice. Rebuild
                        # the exact upstream provider, then let hard-dependency
                        # scheduling rerun assembly automatically.
                        invalidated_provider.status = "pending"
                        invalidated_provider.session_id = None
                        milestone.status = "pending"
                        milestone.session_id = None
                        goal.status = "running"
                        goal.current_index = invalidated_provider.index
                        fault_scope, fault_path = self._assembly_failure_target(session)
                        goal.last_error = (
                            f"rebuilding invalid assembly {fault_scope} {fault_path} "
                            f"from package {invalidated_provider.index + 1}"
                        )
                        if self.goals.save_owned(goal, token):
                            schedule_ready = True
                        self._sys_log((
                                "assembly_template_rebuild_scheduled"
                                if fault_scope == "template" else
                                "assembly_dependency_rebuild_scheduled"
                            ),
                            {
                                "goal_id": goal.goal_id,
                                "provider_package": invalidated_provider.index + 1,
                                "assembly_package": idx + 1,
                                "fault_scope": fault_scope,
                                "input": fault_path,
                            },
                        )
                    elif fault_loop_detected:
                        # goal.status/last_error were already set by the streak
                        # breaker inside _invalidate_assembly_input_provider —
                        # preserve that diagnostic instead of the generic one.
                        if goal.approval_policy == ApprovalPolicy.god_mode:
                            goal.status = "failed"
                            goal.recovery_state = RecoveryState.manual_intervention_required
                            goal.last_error = (
                                "manual intervention required: " + goal.last_error
                            )[:300]
                        self.goals.save_owned(goal, token)
                        self._sys_log("goal_paused",
                            {"goal_id": goal.goal_id, "reason": goal.last_error},
                        )
                    else:
                        failure_detail = (
                            self._session_seat_outage(session)
                            or session.stop_reason
                            or f"milestone {idx + 1} failed"
                        )
                        auto_recover = self._recover_failed_milestone(
                            goal, milestone, session,
                            "execution_failed", failure_detail,
                        )
                        sibling_running = any(
                            item.status == "running" and item.index != idx
                            for item in goal.milestones
                        )
                        if not auto_recover and goal.status != "failed":
                            goal.status = "draining" if sibling_running else "paused"
                        # Name the SEAT truth when that is the real story: a
                        # quota-capped claude once surfaced as "no file was
                        # delivered" and read as a fatal app error.
                            goal.last_error = failure_detail[:300]
                        self.goals.save_owned(goal, token)
                        if auto_recover:
                            self._pool.submit(
                                self._start_ready_packages,
                                goal.model_copy(deep=True), background,
                            )
                        else:
                            self._sys_log(
                                "goal_draining" if sibling_running else
                                "goal_failed" if goal.status == "failed" else "goal_paused",
                                {"goal_id": goal.goal_id, "reason": goal.last_error},
                            )
                elif session.status == SessionStatus.cancelled:
                    # A restart reconciles an in-flight package as cancelled.
                    # Keep what that attempt learned: its failed producer and
                    # its latest failure. Without this a resume re-authored
                    # from scratch against a stale, symptom-only correction.
                    pending_failure = next(
                        (item for item in reversed(session.failure_records)
                         if item.resolution_state != "resolved"),
                        None,
                    )
                    if pending_failure is not None:
                        self._preserve_failed_producer(
                            goal, milestone, session, pending_failure)
                        summary = pending_failure.summary or ""
                        if len(summary) > 1100:
                            summary = summary[:250] + "\n...\n" + summary[-850:]
                        note = (
                            "\nThe failed producer from that attempt is in your "
                            "working set as an UNVERIFIED repair baseline: fix the "
                            "cause in it and emit the complete corrected file "
                            "rather than starting over."
                            if milestone.candidate_checkpoint_id else ""
                        )
                        milestone.acceptance_detail = (
                            f"{pending_failure.category}: {summary}{note}"
                        )[:1600]
                        if milestone.repair_context:
                            milestone.repair_context["detail"] = (
                                milestone.acceptance_detail)
                    milestone.status = "pending"
                    restart_interrupted = (
                        session.stop_reason == "interrupted by a server restart"
                    )
                    if (restart_interrupted
                            and goal.approval_policy == ApprovalPolicy.god_mode
                            and goal.status == "running"):
                        # Nobody cancelled this: the server restarted under a
                        # God-mode run, which is advance consent to keep going.
                        # Parking it for a manual resume stalled live runs.
                        goal.last_error = (
                            f"milestone {idx + 1} interrupted by a server restart; "
                            "resumed automatically"
                        )
                        if self.goals.save_owned(goal, token):
                            schedule_ready = True
                        self._sys_log("goal_restart_resumed",
                            {"goal_id": goal.goal_id, "milestone": idx + 1},
                        )
                    else:
                        sibling_running = any(
                            item.status == "running" and item.index != idx
                            for item in goal.milestones
                        )
                        goal.status = "draining" if sibling_running else "paused"
                        goal.last_error = f"milestone {idx + 1} was cancelled"
                        self.goals.save_owned(goal, token)
                        self._sys_log(
                            "goal_draining" if sibling_running else "goal_paused",
                            {"goal_id": goal.goal_id, "reason": goal.last_error},
                        )
            finally:
                self.goals.release_worker_lease(goal.goal_id, token)
            if schedule_ready:
                current = self.goals.get(goal.goal_id)
                if current and current.status == "running" and current.epoch == session.goal_epoch:
                    return current
        except Exception as e:  # noqa: BLE001
            self._sys_log(
                "goal_advance_error",
                {"goal_id": session.goal_id, "detail": str(e)},
            )
            self._recover_goal_advance_error(session, e, background)
        return None

    def _recover_goal_advance_error(
        self, session: Session, error: Exception, background: bool,
    ) -> None:
        """Bound a coordinator-state failure and guarantee a truthful outcome.

        This path does not spend another model call. One deterministic replay is
        allowed because the artifact/session bytes are unchanged; a repeated
        identical coordinator failure becomes an explicit paused/failed state
        instead of an immortal ``running`` goal with no worker.
        """
        if not session.goal_id:
            return
        goal = self.goals.claim_worker_lease(
            session.goal_id,
            {"running", "draining", "paused", "awaiting_release"},
        )
        if goal is None:
            return
        token = goal.worker_lease
        retry = False
        try:
            detail = " ".join(str(error).split())[:1000]
            failure = recovery.record_failure(
                goal,
                stage="coordinator",
                category="goal_advance_error",
                summary=detail or error.__class__.__name__,
                evidence={
                    "session_id": session.session_id,
                    "package_index": session.goal_milestone,
                    "exception_type": error.__class__.__name__,
                },
                responsible_owner="coordinator",
                recoverable=True,
            )
            key = "goal_advance:" + failure.fault_signature
            attempt = int(goal.recovery_attempts.get(key, 0)) + 1
            goal.recovery_attempts[key] = attempt
            terminal_session = session.status in self._TERMINAL
            retry = attempt == 1 and terminal_session
            if retry:
                goal.status = "running"
                goal.recovery_state = RecoveryState.repairing
                goal.last_error = (
                    "automatic coordinator recovery: replaying the terminal "
                    f"goal transition after {detail}"
                )[:300]
                self._record_work_item(
                    goal,
                    "__coordinator__",
                    "reconciling_goal_state",
                    "ready",
                    session_id=session.session_id,
                )
            else:
                milestone = goal.current
                if milestone is not None and milestone.status == "running":
                    milestone.status = "failed"
                    milestone.phase = "recovery_exhausted"
                goal.status = (
                    "failed"
                    if goal.approval_policy == ApprovalPolicy.god_mode
                    else "paused"
                )
                goal.recovery_state = RecoveryState.manual_intervention_required
                goal.phase = "recovery_exhausted"
                goal.last_error = (
                    "coordinator recovery stopped after the same goal-state "
                    f"transition failed {attempt} times: {detail}"
                )[:300]
                self._record_work_item(
                    goal,
                    "__coordinator__",
                    "reconciling_goal_state",
                    "failed",
                    session_id=session.session_id,
                )
            self.goals.save_owned(goal, token)
            self._sys_log(
                "goal_advance_recovery_scheduled" if retry
                else "goal_advance_recovery_exhausted",
                {
                    "goal_id": goal.goal_id,
                    "session_id": session.session_id,
                    "attempt": attempt,
                    "fault_signature": failure.fault_signature,
                    "detail": detail,
                },
            )
        finally:
            self.goals.release_worker_lease(goal.goal_id, token)
        if retry:
            self._pool.submit(
                self._maybe_advance_goal,
                session.model_copy(deep=True),
                background,
            )

    @staticmethod
    def _goal_now_line(goal: Goal, related: list[dict]) -> str:
        """Plain-language current activity for a goal card."""
        if goal.status == "planning":
            active = next(iter(goal.active_agent_calls or []), None)
            if active:
                agent = active.get("agent") or "model"
                chars = int(active.get("progress_chars") or 0)
                return (
                    f"{agent} planning the build"
                    + (f" ({chars:,} characters streamed)" if chars else "")
                )
            return "planning the build"
        if goal.status == "completed":
            followups = [
                item for item in related
                if item.get("parent_session_id")
            ]
            live = [
                item for item in followups
                if item.get("status") not in ("done", "failed", "cancelled")
            ]
            if live:
                current = max(
                    live, key=lambda item: item.get("updated_at") or ""
                )
                targets = current.get("revision_targets") or []
                calls = current.get("active_agent_calls") or []
                actor = next(
                    (
                        call.get("agent")
                        for call in calls
                        if call.get("agent")
                    ),
                    "",
                )
                if targets:
                    files = ", ".join(targets[:2])
                    prefix = f"{actor} revising" if actor else "revising"
                    return f"{prefix} {files}"
                return (
                    f"{actor} reviewing your follow-up"
                    if actor else "reviewing your follow-up"
                )
            revisions = [
                item for item in followups
                if item.get("revision_targets")
            ]
            if revisions:
                latest = max(
                    revisions, key=lambda item: item.get("updated_at") or ""
                )
                if (
                    latest.get("status") == "done"
                    and latest.get("outcome") == "succeeded"
                ):
                    return "released - latest correction applied"
                if latest.get("status") in ("failed", "cancelled") or (
                    latest.get("status") == "done"
                    and latest.get("outcome") != "succeeded"
                ):
                    return "released - latest correction needs attention"
            return "released"
        if goal.status == "cancelled":
            return "cancelled"
        if goal.status == "paused":
            reason = (goal.last_error or "").split(";")[0].strip()
            return f"paused — {reason}" if reason else "paused"
        if goal.release_status == "released" and goal.status != "completed":
            return "delivering the approved release"
        if goal.release_status == "awaiting_approval":
            return "waiting for your release approval"
        if goal.release_status == "awaiting_target":
            return "waiting for a delivery folder"
        running = [m for m in goal.milestones if m.status == "running"]
        if running:
            parts = []
            for package in running[:2]:
                meta = next(
                    (item for item in related
                     if item.get("session_id") == package.session_id), {})
                calls = meta.get("active_agent_calls") or []
                streaming = next(
                    (c for c in calls if c.get("progress_chars")), None)
                doing = f"{package.owner or 'seat'} authoring " + (
                    ", ".join(package.required_files[:2]) or package.title)
                if streaming:
                    doing += f" ({streaming['progress_chars']:,} chars streamed)"
                parts.append(doing)
            return "; ".join(parts)
        if goal.status == "running" and all(
                m.status == "done" for m in goal.milestones) and goal.milestones:
            return "verifying the final release"
        return goal.status.replace("_", " ")

    def _goal_views(self, items: list[Goal]) -> list[dict]:
        """Attach aggregate/actionable state without mutating durable goals."""
        sessions = self.store.list_sessions(limit=None)
        by_id = {item["session_id"]: item for item in sessions}
        views: list[dict] = []
        for goal in items:
            data = goal.model_dump()
            related = [item for item in sessions if item.get("goal_id") == goal.goal_id]
            live_related = [
                item for item in related
                if item.get("status") not in ("done", "failed", "cancelled")
            ]
            live_followups = [
                item for item in live_related if item.get("parent_session_id")
            ]
            live_revision = next(
                (
                    item for item in live_followups
                    if item.get("revision_targets")
                ),
                None,
            )
            # The released Goal ledger stays completed and immutable, while a
            # post-release child can still be live and actionable in the view.
            terminal_goal = (
                goal.status in ("cancelled", "failed")
                or (goal.status == "completed" and not live_followups)
            )
            approvals = (0 if terminal_goal else
                         sum(item.get("pending_approvals", 0) for item in live_related))
            inputs = (0 if terminal_goal else
                      sum(item.get("pending_inputs", 0) for item in live_related))
            planning_calls = [] if terminal_goal else list(goal.active_agent_calls or [])
            active_calls = (
                0 if terminal_goal else
                len(planning_calls)
                + sum(
                    len(item.get("active_agent_calls") or [])
                    for item in live_related
                )
            )
            package_views: list[dict] = []
            for package in goal.milestones:
                package_data = package.model_dump()
                attempts = [item for item in related
                            if item.get("work_package_id") == package.package_id]
                attempts = sorted(attempts, key=lambda item: item.get("created_at") or "")
                current = by_id.get(package.session_id or "", {})
                effective_status = package.status
                if goal.status == "cancelled" and package.status == "running":
                    # Repair the API view of pre-upgrade cancelled goals whose
                    # durable package row was left looking live.
                    effective_status = "cancelled"
                package_data.update({
                    "status": effective_status,
                    "attempt_count": len(attempts),
                    "session_status": current.get("status"),
                    "pending_approvals": current.get("pending_approvals", 0),
                    "pending_inputs": current.get("pending_inputs", 0),
                    "active_agent_calls": current.get("active_agent_calls", []),
                    "agent_calls": current.get("agent_calls", 0),
                    "agent_call_attempts": current.get("agent_call_attempts", 0),
                    "agent_attempt_duration_ms": current.get(
                        "agent_attempt_duration_ms", 0
                    ),
                    "output_authors": current.get("package_output_authors", {}),
                    "output_attempts": current.get("package_output_attempts", {}),
                    "output_history": current.get("package_output_history", {}),
                    "author_failures": current.get("package_call_failures", {}),
                    "resource_roster": current.get("resource_roster", []),
                    "participation_mode": current.get(
                        "participation_mode", goal.participation_mode
                    ),
                    "collaboration_assignments": current.get(
                        "collaboration_assignments", []
                    ) or list(package.participation_reports),
                    "collaboration_integrated_files": current.get(
                        "collaboration_integrated_files", []
                    ),
                    "collaboration_integration_status": (
                        "reused_for_targeted_repair"
                        if (package.participation_reports
                            and package.repair_context
                            and not current.get("collaboration_assignments"))
                        else current.get(
                            "collaboration_integration_status", "not_started"
                        )
                    ),
                    "authoring_started_at": current.get("package_started_at"),
                    "authoring_deadline_at": current.get("package_deadline_at"),
                    "attempts": [
                        {
                            "number": number,
                            "session_id": item.get("session_id"),
                            "status": item.get("status"),
                            "created_at": item.get("created_at"),
                            "updated_at": item.get("updated_at"),
                            "active_agent_calls": item.get("active_agent_calls") or [],
                            "agent_calls": item.get("agent_calls", 0),
                            "agent_call_attempts": item.get("agent_call_attempts", 0),
                            "agent_attempt_duration_ms": item.get(
                                "agent_attempt_duration_ms", 0
                            ),
                            "output_authors": item.get("package_output_authors") or {},
                            "output_attempts": item.get("package_output_attempts") or {},
                            "output_history": item.get("package_output_history") or {},
                            "author_failures": item.get("package_call_failures") or {},
                            "collaboration_assignments": item.get(
                                "collaboration_assignments") or [],
                            "collaboration_integrated_files": item.get(
                                "collaboration_integrated_files") or [],
                            "collaboration_integration_status": item.get(
                                "collaboration_integration_status") or "not_started",
                            "authoring_started_at": item.get("package_started_at"),
                            "authoring_deadline_at": item.get("package_deadline_at"),
                            "is_current": item.get("session_id") == package.session_id,
                        }
                        for number, item in enumerate(attempts, start=1)
                    ],
                })
                package_views.append(package_data)
            data["milestones"] = package_views
            contributing_agents = set()
            if goal.planned_by:
                contributing_agents.add(goal.planned_by)
            for item in related:
                contributing_agents.update(
                    (item.get("successful_agent_calls") or {}).keys()
                )
            artifact_contributors: set[str] = set()
            for item in related:
                artifact_contributors.update(
                    (item.get("package_output_authors") or {}).values()
                )
                artifact_contributors.update(
                    assignment.get("seat")
                    for assignment in (item.get("collaboration_assignments") or [])
                    if assignment.get("status") == "contributed"
                    and assignment.get("seat")
                )
            expected_roster = list(
                goal.resource_roster
                if goal.participation_mode != "focused" and goal.resource_roster
                else goal.build_roster or []
            )
            has_artifact_work = any(
                package.required_files for package in goal.milestones
            )
            effective_artifact_contributors = (
                artifact_contributors if has_artifact_work else contributing_agents
            )
            data["contributing_agents"] = sorted(contributing_agents)
            data["contributor_count"] = len(contributing_agents)
            data["expected_contributor_count"] = len(expected_roster)
            data["artifact_contributors"] = sorted(
                effective_artifact_contributors
            )
            data["artifact_contributor_count"] = len(
                effective_artifact_contributors
            )
            data["expected_artifact_contributor_count"] = len(expected_roster)
            # Phase 3 economics: effective budget so the UI can render
            # "used/budget" without knowing the server's config default.
            data["call_budget"] = self._goal_call_budget(goal)
            # NEXT-LEVEL R5: one plain sentence answering "what is this goal
            # doing right now" — internal states are coordinator jargon.
            data["now"] = self._goal_now_line(goal, related)
            if not goal.model_calls_used and related:
                # The durable ledger began with Phase 3; goals that predate it
                # still show their true spend from their sessions
                # (display-only — the stored goal is untouched).
                data["model_calls_used"] = sum(
                    item.get("agent_call_attempts") or 0 for item in related)
            data["participation_complete"] = (
                set(expected_roster).issubset(
                    effective_artifact_contributors
                    if goal.participation_mode != "focused"
                    else contributing_agents
                )
                if expected_roster else None
            )
            if goal.status == "completed" and live_followups:
                display_status = (
                    "revising" if live_revision else "following_up"
                )
            elif goal.status in ("cancelled", "completed", "failed"):
                display_status = goal.status
            elif approvals:
                display_status = "awaiting_approval"
            elif inputs:
                display_status = "awaiting_input"
            else:
                display_status = goal.status
            actionable = None
            if not terminal_goal:
                actionable = next(
                    (item for item in related if item.get("pending_approvals")), None)
                actionable = actionable or next(
                    (item for item in related if item.get("pending_inputs")), None)
                if actionable is None:
                    actionable = next(
                        (
                            item for item in live_followups
                            if item.get("status") not in
                            ("done", "failed", "cancelled")
                        ),
                        None,
                    )
                if actionable is None:
                    current = goal.current
                    actionable = (by_id.get(current.session_id)
                                  if current and current.session_id else None)
                if actionable is None and goal.release_session_id:
                    actionable = by_id.get(goal.release_session_id)
                if actionable is None:
                    actionable = next((item for item in related
                                       if item.get("status") not in
                                       ("done", "failed", "cancelled")), None)
            revision_sessions = [
                {
                    "session_id": item.get("session_id"),
                    "parent_session_id": item.get("parent_session_id"),
                    "status": item.get("status"),
                    "outcome": item.get("outcome"),
                    "targets": item.get("revision_targets") or [],
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                }
                for item in related
                if item.get("parent_session_id")
                and item.get("revision_targets")
            ]
            revision_sessions.sort(
                key=lambda item: item.get("created_at") or ""
            )
            data.update({
                "display_status": display_status,
                "active_packages": (0 if terminal_goal else
                                    sum(1 for package in goal.milestones
                                        if package.status == "running")),
                "pending_approvals": approvals,
                "pending_inputs": inputs,
                "active_agent_calls": active_calls,
                "planning_agent_calls": planning_calls,
                "agent_call_attempts": sum(
                    item.get("agent_call_attempts", 0) for item in related
                ),
                "agent_attempt_duration_ms": sum(
                    item.get("agent_attempt_duration_ms", 0) for item in related
                ),
                "actionable_session_id": actionable.get("session_id") if actionable else None,
                "revision_sessions": revision_sessions,
                "latest_revision_session_id": (
                    revision_sessions[-1]["session_id"]
                    if revision_sessions else None
                ),
            })
            views.append(data)
        return views

    def list_goals(self) -> list[dict]:
        return self._goal_views(list(reversed(self.goals.list())))

    def get_goal(self, goal_id: str) -> Optional[dict]:
        goal = self.goals.get(goal_id)
        return self._goal_views([goal])[0] if goal else None

    def cancel_goal(self, goal_id: str) -> dict:
        """Cancel a goal and its running milestone session. Cancelled is
        terminal — use resume on a PAUSED goal to retry a milestone."""
        existing = self.goals.get(goal_id)
        if existing is None:
            raise KeyError(f"goal {goal_id} not found")
        if existing.active_agent_calls:
            # Planning has no milestone Session yet, so use the goal id as its
            # cancellation scope and kill the registered API/CLI call directly.
            cancellation.request(goal_id)
        goal = self.goals.cancel(goal_id)
        if goal is None:
            raise KeyError(f"goal {goal_id} not found")
        if goal.status in ("completed", "cancelled", "failed"):
            # A just-cancelled goal belongs here too; its epoch/lease have
            # already been invalidated atomically by GoalStore.cancel().
            ms = goal.current
            if ms and ms.session_id:
                try:
                    self.cancel_session(ms.session_id)
                except KeyError:
                    pass
            for package in goal.milestones:
                if package.session_id and (ms is None or package.session_id != ms.session_id):
                    try:
                        self.cancel_session(package.session_id)
                    except (KeyError, ValueError):
                        pass
            cancelled_release_ids: set[str] = set()
            if goal.release_session_id:
                try:
                    self.cancel_session(goal.release_session_id)
                    cancelled_release_ids.add(goal.release_session_id)
                except (KeyError, ValueError):
                    pass
            # A coordinator fault from older versions could create the release
            # turn before persisting release_session_id. Cancellation still
            # owns every live release turn linked by goal_id; do not leave an
            # orphan looking active beside a cancelled parent.
            for meta in self.store.list_sessions(limit=None):
                release_id = str(meta.get("session_id") or "")
                if (
                    not release_id
                    or release_id in cancelled_release_ids
                    or meta.get("goal_id") != goal_id
                    or not meta.get("goal_release")
                    or meta.get("status") in {"done", "failed", "cancelled"}
                ):
                    continue
                try:
                    self.cancel_session(release_id)
                    cancelled_release_ids.add(release_id)
                except (KeyError, ValueError):
                    pass
            self._sys_log("goal_cancelled", {"goal_id": goal_id, "epoch": goal.epoch})
            return goal.model_dump()

    def stop_goal_agent_call(self, goal_id: str, call_id: str) -> dict:
        """Stop the current planning model without cancelling the goal."""
        goal = self.goals.get(goal_id)
        if goal is None:
            raise KeyError(f"goal {goal_id} not found")
        activity = next(
            (
                item for item in goal.active_agent_calls
                if item.get("call_id") == call_id
            ),
            None,
        )
        if activity is None:
            raise KeyError(f"active planning call {call_id} not found")
        cancellation.request_call(goal_id, call_id)
        self._sys_log("goal_agent_call_stop_requested",
            {
                "goal_id": goal_id,
                "call_id": call_id,
                "agent": activity.get("agent"),
                "role": activity.get("role"),
                "progress_chars": activity.get("progress_chars", 0),
            },
        )
        return {
            "goal_id": goal_id,
            "call_id": call_id,
            "agent": activity.get("agent"),
            "status": "stop_requested",
        }

    def _grant_streak_review_retry(self, goal_id: str) -> None:
        """An explicit human resume of a breaker-paused goal IS the human
        review the breaker paused for. Without this, such a goal was a dead
        end: resume would re-run the doomed assembly once and re-pause on the
        same cap. Grant exactly one more attribution cycle by dropping every
        capped streak to one below the limit — the next identical fault
        re-pauses immediately, so an unattended loop stays impossible."""
        goal = self.goals.claim_worker_lease(goal_id, {"paused"})
        if goal is None:
            return
        token = goal.worker_lease
        try:
            limit = config.ASSEMBLY_FAULT_STREAK_LIMIT
            reduced = {
                key: min(value, max(limit - 1, 0))
                for key, value in goal.assembly_fault_streak.items()
            }
            if reduced != goal.assembly_fault_streak:
                goal.assembly_fault_streak = reduced
                self.goals.save_owned(goal, token)
                self._sys_log("assembly_fault_streak_review_retry",
                    {"goal_id": goal_id, "streak": dict(reduced)},
                )
        finally:
            self.goals.release_worker_lease(goal_id, token)

    def _reopen_paused_assembly_provider(self, goal_id: str) -> bool:
        """Repair blame for an assembly failure recorded before resume.

        This also upgrades paused goals written before structured assembly
        faults existed. The rejected assembler remains retryable, while only
        the accepted package that owns the bad input is invalidated.
        """
        goal = self.goals.claim_worker_lease(goal_id, {"paused"})
        if goal is None:
            return False
        token = goal.worker_lease
        scheduled: Optional[dict] = None
        try:
            assembly_package = goal.current
            if (assembly_package is None or assembly_package.status != "failed"
                    or not assembly_package.session_id):
                return False
            session = self.manager.load(assembly_package.session_id)
            if session is None:
                return False
            status_before_attribution = goal.status
            provider = self._invalidate_assembly_input_provider(
                goal, session, assembly_package.index)
            if provider is None:
                if goal.status == "paused" and status_before_attribution != "paused":
                    # The streak breaker fired and set a diagnostic last_error;
                    # persist it, or the next /resume just recomputes streak=1
                    # and the cap never actually bites.
                    self.goals.save_owned(goal, token)
                return False
            fault_scope, fault_path = self._assembly_failure_target(session)
            provider.status = "pending"
            provider.session_id = None
            assembly_package.status = "pending"
            assembly_package.session_id = None
            goal.current_index = provider.index
            goal.last_error = (
                f"rebuilding invalid assembly {fault_scope} {fault_path} "
                f"from package {provider.index + 1}"
            )
            if not self.goals.save_owned(goal, token):
                return False
            scheduled = {
                "goal_id": goal.goal_id,
                "provider_package": provider.index + 1,
                "assembly_package": assembly_package.index + 1,
                "fault_scope": fault_scope,
                "input": fault_path,
            }
            return True
        finally:
            self.goals.release_worker_lease(goal_id, token)
            if scheduled:
                event = (
                    "assembly_template_rebuild_scheduled"
                    if scheduled["fault_scope"] == "template" else
                    "assembly_dependency_rebuild_scheduled"
                )
                self._sys_log(event, scheduled)

    def _reopen_release_regression_package(self, goal_id: str) -> str:
        """Turn a failed final release verification back into a package rebuild.

        Browser acceptance rejecting the assembled release means an ACCEPTED
        package's staged output is defective — but the release loop can only
        re-verify the same staged bytes, so resuming used to re-run another
        identical, expensive frontier verification that could never pass (a
        real goal burned two full release sessions on the exact same console
        error). Instead, reproduce the failure deterministically from the
        staged assembly inputs; when that pins a culprit file, reopen its
        owner package (and the assembly package) exactly like an
        assembly-time fault, with the same streak accounting.

        Returns "reopened" (packages rescheduled), "breaker" (the fault
        streak cap fired — stay paused for a human), or "" (could not
        reproduce or attribute — fall back to the release retry loop).
        """
        goal = self.goals.claim_worker_lease(goal_id, {"paused"})
        if goal is None:
            return ""
        token = goal.worker_lease
        scheduled: Optional[dict] = None
        try:
            if goal.release_status != "failed_verification":
                return ""
            if not (goal.milestones
                    and all(m.status == "done" for m in goal.milestones)):
                return ""
            assembly_package = next(
                (package for package in reversed(goal.milestones)
                 if package.session_id
                 and self._assembly_contract(package)[0] == assembly.HTML_INLINE),
                None,
            )
            if assembly_package is None:
                # No deterministic HTML_INLINE assembly step exists — the
                # default "one authoring package" shape for a single-file
                # deliverable. There is no separate assembly package to
                # blame; attribute the critique to the package that directly
                # authored the criticized release file(s) instead.
                return self._reopen_direct_release_owner(goal, token)
            session = self.manager.load(assembly_package.session_id)
            if session is None or session.assembly_mode != assembly.HTML_INLINE:
                return ""
            fault_path = ""
            fault_detail = ""
            runtime_path, runtime_detail = self._assembly_runtime_failure_target(session)
            if runtime_path:
                fault_path = runtime_path
                fault_detail = (
                    "release verification failed and the staged assembled runtime "
                    f"reproduces it at accepted dependency {runtime_path}: "
                    f"{runtime_detail}"
                )
            elif any("style contract" in str(d) for d in goal.release_defects):
                style_path, style_detail = self._style_contract_regression(session)
                if style_path:
                    fault_path = style_path
                    fault_detail = (
                        "release verification failed on the style contract and "
                        f"the staged inputs reproduce it: {style_detail}"
                    )
            if not fault_path and goal.release_session_id:
                release_session = self.manager.load(goal.release_session_id)
                if release_session is not None:
                    semantic_path, semantic_detail = self._semantic_release_target(
                        release_session, session)
                    if semantic_path:
                        fault_path = semantic_path
                        fault_detail = (
                            "the release verifier failed acceptance checks that "
                            f"criticize {semantic_path} — correct exactly what the "
                            f"critique states: {semantic_detail}"
                        )
            if not fault_path:
                return ""
            session.quality_gate = {
                "verdict": "FAIL",
                "stage": "deterministic_assembly",
                "detail": fault_detail,
                "fault_scope": "dependency",
                "fault_path": fault_path,
            }
            self.store.save_session(session)
            provider = self._invalidate_assembly_input_provider(
                goal, session, assembly_package.index)
            if provider is None:
                if "pausing for human review" in (goal.last_error or ""):
                    # The streak breaker fired inside the invalidation call;
                    # persist its diagnostic so repeated resumes cannot
                    # silently reset the cap and grind the same rebuild.
                    self.goals.save_owned(goal, token)
                    return "breaker"
                return ""
            provider.status = "pending"
            provider.session_id = None
            assembly_package.status = "pending"
            assembly_package.session_id = None
            goal.current_index = provider.index
            goal.release_status = "not_started"
            goal.release_session_id = None
            goal.last_error = (
                f"release verification failed; rebuilding {fault_path} "
                f"from package {provider.index + 1}"
            )
            if not self.goals.save_owned(goal, token):
                return ""
            scheduled = {
                "goal_id": goal.goal_id,
                "provider_package": provider.index + 1,
                "assembly_package": assembly_package.index + 1,
                "fault_scope": "dependency",
                "input": fault_path,
            }
            return "reopened"
        finally:
            self.goals.release_worker_lease(goal_id, token)
            if scheduled:
                self._sys_log("release_regression_rebuild_scheduled", scheduled)

    def _reopen_direct_release_owner(self, goal: Goal, token: str) -> str:
        """Attribute a failed release verification straight to the package
        that authored the criticized file(s), for the common case where
        there is no deterministic HTML_INLINE assembly step to blame — a
        single-file build's one authoring package IS the release.

        Without this, a goal with no assembly package could only retry via
        the frontier verifier's own blind self-repair loop (it did not write
        the code, has no design context, and gets a couple of attempts per
        session), so a real defect just came back unchanged on every resume.
        Routing it back to the actual owner mirrors the same streak/escalation
        protection ``_invalidate_assembly_input_provider`` uses, so a genuinely
        stuck repair still pauses for a human instead of looping forever.

        Returns "reopened", "breaker", or "" (ambiguous ownership across
        multiple contributing packages — fall back to the frontier loop).
        """
        if not goal.release_files or not goal.release_defects:
            return ""
        owners: dict[str, GoalMilestone] = {}
        for package in goal.milestones:
            for name in package.release_files:
                owners[name.replace("\\", "/")] = package
        candidates = {
            owners[name].index for name in goal.release_files if name in owners
        }
        if len(candidates) != 1:
            # Either an unowned release file (shouldn't happen) or several
            # packages each contributed distinct release files — a generic
            # critique cannot be pinned on one of them without guessing.
            return ""
        provider = goal.milestones[next(iter(candidates))]
        defects = list(goal.release_defects)
        streak_key = f"{provider.index}:release_owner"
        streak = goal.assembly_fault_streak.get(streak_key, 0) + 1
        goal.assembly_fault_streak[streak_key] = streak
        if streak > config.ASSEMBLY_FAULT_STREAK_LIMIT:
            goal.status = "paused"
            goal.last_error = (
                f"release verification has rejected package {provider.index + 1}'s "
                f"output {streak - 1} times in a row without resolving it; pausing "
                "for human review instead of rebuilding it again"
            )[:300]
            self._sys_log("release_owner_fault_loop_detected",
                {"goal_id": goal.goal_id, "provider_package": provider.index + 1,
                 "streak": streak},
            )
            self.goals.save_owned(goal, token)
            return "breaker"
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
                self._sys_log("release_owner_fault_escalated",
                    {"goal_id": goal.goal_id, "provider_package": provider.index + 1,
                     "from_owner": escalated_from, "to_owner": replacement,
                     "streak": streak},
                )
        provider.status = "pending"
        provider.resume_session_id = provider.session_id or ""
        provider.session_id = None
        provider.acceptance_detail = (
            "The independent release verifier rejected this package's output on "
            "final review. Fix every item below; do not change files you do not "
            "own:\n- " + "\n- ".join(defects)
        )[:4000]
        provider.repair_context = {
            "category": "semantic_release_defect",
            "detail": "\n".join(defects)[:3000],
            "base_checkpoint_id": provider.active_verified_checkpoint_id,
            "target_paths": list(
                provider.materialization_plan.producing_files
                if provider.materialization_plan else provider.required_files
            ),
            "repair_owner": provider.owner,
        }
        provider.phase = "repairing"
        goal.phase = "repairing"
        goal.current_index = provider.index
        goal.release_status = "not_started"
        goal.release_session_id = None
        goal.release_defects = []
        takeover = f" (escalated from {escalated_from} to {provider.owner})" if escalated_from else ""
        goal.last_error = (
            f"release verification failed; sending package {provider.index + 1} "
            f"back to its owner{takeover} for repair"
        )[:300]
        if not self.goals.save_owned(goal, token):
            return ""
        self._sys_log("release_regression_owner_reopened",
            {"goal_id": goal.goal_id, "provider_package": provider.index + 1,
             "owner": provider.owner, "defects": len(defects)},
        )
        return "reopened"

    def _recover_verified_goal_packages(
        self, goal_id: str, allowed_statuses: Optional[set[str]] = None,
    ) -> list[str]:
        """Adopt completed package attempts that lost their goal commit.

        Session verification and goal staging are separate durable transactions.
        A pause/restart in the old implementation could land between them.  On
        resume, recover exact owner/package outputs from any completed successful
        attempt before spending another model call.
        """
        goal = self.goals.claim_worker_lease(
            goal_id, allowed_statuses or {"paused"}
        )
        if goal is None:
            return []
        token = goal.worker_lease
        recovered: list[str] = []
        superseded: list[str] = []
        try:
            candidates: dict[str, list[Session]] = {}
            for meta in self.store.list_sessions(limit=None):
                session = self.manager.load(meta.get("session_id", ""))
                if (session is None or session.goal_id != goal_id
                        or session.status != SessionStatus.done
                        or session.outcome != "succeeded"
                        or not session.work_package_id):
                    continue
                candidates.setdefault(session.work_package_id, []).append(session)
            current_accepted: dict[str, str] = {}
            for done_package in goal.milestones:
                if done_package.status == "done":
                    current_accepted.update(done_package.accepted_hashes)
            for package in goal.milestones:
                if package.status == "done":
                    continue
                if any(
                    goal.milestones[dependency].status != "done"
                    for dependency in package.depends_on
                    if 0 <= dependency < len(goal.milestones)
                ):
                    # An attempt that completed against dependency bytes now
                    # being rebuilt would resurrect a stale output — a real
                    # goal adopted an assembled HTML expanded from a
                    # superseded stylesheet exactly this way.
                    continue
                match = None
                for candidate in candidates.get(package.package_id, []):
                    if (candidate.work_package_owner != package.owner
                            or not set(package.required_files).issubset(
                                set(candidate.required_files))):
                        continue
                    if any(
                        current_accepted.get(name) not in (None, digest)
                        for name, digest in candidate.dependency_hashes.items()
                    ):
                        # The attempt consumed input bytes that differ from the
                        # currently accepted ones; its output is not equivalent
                        # to what a fresh run would produce.
                        continue
                    sealed = candidate.verified_output_hashes
                    latest = {
                        action.filename.replace("\\", "/"): Path(action.result_path)
                        for action in candidate.proposed_actions
                        if (action.role != Role.panelist
                            and action.kind in ("write_file", "edit_file")
                            and action.status == "executed" and action.result_path)
                    }
                    for action in candidate.proposed_actions:
                        if (action.role == Role.panelist
                                or action.kind != "build_artifact"
                                or action.status != "executed"):
                            continue
                        declared = [
                            item.strip().replace("\\", "/")
                            for item in str(
                                action.args.get("produces") or ""
                            ).split(",") if item.strip()
                        ]
                        try:
                            produced = [
                                Path(item) for item in json.loads(
                                    action.args.get("produced_paths") or "[]"
                                )
                            ]
                        except (json.JSONDecodeError, TypeError):
                            produced = []
                        for name, path in zip(declared, produced):
                            latest[name] = path
                    try:
                        intact = all(
                            sealed.get(name)
                            and name in latest
                            and hashlib.sha256(latest[name].read_bytes()).hexdigest()
                            == sealed[name]
                            for name in package.required_files
                        )
                    except OSError:
                        intact = False
                    if intact:
                        match = candidate
                        break
                if match is None:
                    continue
                accepted, missing, hashes = self._goal_stage_manifest(
                    match, package.required_files, goal.staging_root)
                if missing:
                    continue
                if package.session_id and package.session_id != match.session_id:
                    superseded.append(package.session_id)
                package.status = "done"
                package.session_id = match.session_id
                package.files = list(accepted)
                package.accepted_files = list(accepted)
                package.accepted_hashes = {
                    name: hashes[name] for name in package.required_files if name in hashes
                }
                package.output_provenance = self._accepted_output_provenance(
                    match, package.required_files, package.accepted_hashes
                )
                package.acceptance_detail = "recovered verified output from completed attempt"
                checkpoint_paths = {
                    name: executor.resolve_in_workspace(
                        Path(goal.staging_root), name
                    )
                    for name in package.accepted_hashes
                }
                checkpoint = self.checkpoints.seal_paths(
                    goal_id=goal.goal_id,
                    package_id=package.package_id,
                    session_id=match.session_id,
                    paths=checkpoint_paths,
                    expected_hashes=package.accepted_hashes,
                    parent_id=package.active_verified_checkpoint_id,
                    state="recovered_verified",
                    evidence={"migration": "verified_session_recovery"},
                )
                package.active_verified_checkpoint_id = checkpoint[
                    "checkpoint_id"
                ]
                package.invalidated_session_ids = [
                    item for item in package.invalidated_session_ids
                    if item != match.session_id
                ]
                package.phase = "objective_validated"
                goal.active_verified_checkpoint_id = checkpoint["checkpoint_id"]
                goal.phase = "objective_validated"
                if match.collaboration_assignments:
                    package.participation_reports = [
                        item.model_dump()
                        for item in match.collaboration_assignments
                    ]
                package.summary = (match.final.answer if match.final else "")[
                    : config.GOAL_SUMMARY_MAX_CHARS]
                recovered.append(package.package_id)
                self.store.log_event(
                    match.session_id, "goal_milestone_recovered",
                    {"goal_id": goal_id, "milestone": package.index + 1},
                )
            remaining = [m.index for m in goal.milestones if m.status != "done"]
            goal.current_index = min(remaining) if remaining else len(goal.milestones)
            self.goals.save_owned(goal, token)
        finally:
            self.goals.release_worker_lease(goal_id, token)
        for session_id in superseded:
            try:
                self.cancel_session(session_id)
            except (KeyError, ValueError):
                pass
        return recovered

    def resume_goal(self, goal_id: str, background: bool = True) -> dict:
        """Retry a paused goal's current milestone with a FRESH session (the
        prior attempt failed or was cancelled)."""
        goal = self.goals.get(goal_id)
        if goal is None:
            raise KeyError(f"goal {goal_id} not found")
        if goal.status != "paused":
            raise ValueError(f"cannot resume a goal in status '{goal.status}'")
        if not goal.milestones:
            replanning = self.goals.replan(goal_id)
            if replanning is None:
                raise ValueError("goal changed while attempting to restart planning")
            self._sys_log("goal_replanning", {"goal_id": goal_id})
            if background:
                self._pool.submit(self._plan_and_start_safely, goal_id)
                return self.get_goal(goal_id) or replanning.model_dump()
            self._plan_and_start(goal_id)
            return self.get_goal(goal_id) or replanning.model_dump()
        if "pausing for human review" in (goal.last_error or ""):
            self._grant_streak_review_retry(goal_id)
        if "goal call budget reached" in (goal.last_error or ""):
            self._grant_budget_extension(goal_id)
            goal = self.goals.get(goal_id) or goal
        self._reopen_paused_assembly_provider(goal_id)
        recovered = self._recover_verified_goal_packages(goal_id)
        goal = self.goals.get(goal_id) or goal
        if recovered:
            self._sys_log("goal_packages_recovered",
                {"goal_id": goal_id, "packages": recovered},
            )
        if (goal.milestones
                and all(m.status == "done" for m in goal.milestones)
                and goal.delivery_mode == "final_batch"):
            # A release that failed verification cannot pass by re-verifying
            # the same staged bytes. Reproduce the failure deterministically
            # and reopen the culprit package first; only fall back to the
            # frontier release-repair loop when nothing can be attributed.
            regression = self._reopen_release_regression_package(goal_id)
            if regression == "breaker":
                return self.get_goal(goal_id) or goal.model_dump()
            if regression == "reopened":
                goal = self.goals.resume(goal_id)
                if goal is None:
                    raise ValueError("goal changed while attempting to resume")
                self._sys_log("goal_resumed",
                    {"goal_id": goal_id, "epoch": goal.epoch})
                self._start_ready_packages(goal, background=background)
                return self.get_goal(goal_id) or goal.model_dump()
            retry_defects = list(goal.release_defects)
            previous_release = (
                self.manager.load(goal.release_session_id)
                if goal.release_session_id else None
            )
            if previous_release is not None:
                retry_defects.extend(
                    previous_release.quality_gate.get("remaining_defects") or []
                )
                for contribution in previous_release.contributions:
                    for action in parse_proposals(
                        previous_release.session_id, contribution.content,
                        Role.implementer,
                    ):
                        if (action.kind != "edit_file"
                                or action.filename not in goal.release_files):
                            continue
                        old = str(action.args.get("old") or "")[:500]
                        new = str(action.args.get("new") or "")[:500]
                        retry_defects.append(
                            f"pending prior frontier repair for {action.filename}: "
                            f"replace exact OLD [{old}] with NEW [{new}]"
                        )
            goal = self.goals.resume(goal_id)
            if goal is None:
                raise ValueError("goal changed while attempting to resume final release")
            goal.release_defects = list(dict.fromkeys(retry_defects))
            goal.release_session_id = None
            goal.release_status = "not_started"
            goal.last_error = ""
            self._prepare_goal_release(goal)
            self.goals.save(goal)
            if goal.status == "running" and any(
                    m.status == "pending" for m in goal.milestones):
                # Release prep reopened a stale assembly package instead of
                # opening a release session; start its rebuild now.
                self._start_ready_packages(goal, background=background)
            return self.get_goal(goal_id) or goal.model_dump()
        if goal.current is None:  # defensive: nothing left to run
            goal.status = "completed"
            self.goals.save(goal)
            return goal.model_dump()
        goal = self.goals.resume(goal_id)
        if goal is None:
            raise ValueError("goal changed while attempting to resume")
        self._sys_log("goal_resumed", {"goal_id": goal_id, "epoch": goal.epoch})
        self._start_ready_packages(goal, background=background)
        return self.get_goal(goal_id) or goal.model_dump()

    def recover_goal(
        self, goal_id: str, strategy: str, background: bool = True,
    ) -> dict:
        """Apply an explicit operator recovery command to persisted state."""
        strategy = (strategy or "").strip().lower()
        if strategy not in {"retry_verifier", "repair_owner", "frontier_takeover"}:
            raise ValueError(
                "strategy must be retry_verifier, repair_owner, or frontier_takeover"
            )
        if strategy == "retry_verifier":
            self._recover_verified_goal_packages(
                goal_id, {"paused", "failed"}
            )
        goal = self.goals.claim_worker_lease(goal_id, {"paused", "failed"})
        if goal is None:
            if self.goals.get(goal_id) is None:
                raise KeyError(f"goal {goal_id} not found")
            raise ValueError("goal is not in a recoverable terminal state")
        token = goal.worker_lease
        prepare_release = False
        schedule = False
        try:
            if strategy == "retry_verifier":
                if not goal.milestones or not (
                        goal.active_verified_checkpoint_id
                        or all(
                            package.status == "done"
                            for package in goal.milestones
                        )):
                    raise ValueError("release verification is not the current failure")
                if goal.active_verified_checkpoint_id and goal.staging_root:
                    self.checkpoints.materialize(
                        goal.active_verified_checkpoint_id,
                        Path(goal.staging_root),
                        names=goal.release_files or None,
                    )
                goal.status = "running"
                goal.release_session_id = None
                goal.release_status = "not_started"
                goal.last_error = "operator requested a fresh independent verifier"
                prepare_release = True
            else:
                latest_failure = next(iter(reversed(goal.failure_records)), None)
                if (latest_failure is not None
                        and latest_failure.stage == "orchestrator"):
                    raise ValueError(
                        "this is an orchestrator capability-contract failure; "
                        "another artifact author cannot repair it"
                    )
                target = next(
                    (package for package in goal.milestones
                     if package.status == "failed"),
                    None,
                )
                if target is None and goal.release_status not in {
                        "not_started", "released"}:
                    release_packages = [
                        package for package in goal.milestones if package.release_files
                    ]
                    target = release_packages[0] if len(release_packages) == 1 else None
                if target is None:
                    target = goal.current
                if target is None:
                    raise ValueError("no package can be attributed for recovery")
                prior_owner = target.owner
                if strategy == "frontier_takeover":
                    replacement = next(
                        (seat for seat in self._frontier_seats()
                         if seat in self.panel and seat != target.owner
                         and not self.seat_health.is_unavailable(seat)),
                        None,
                    )
                    if replacement is None:
                        raise ValueError("no healthy independent frontier seat is available")
                    target.owner = replacement
                target.status = "pending"
                target.resume_session_id = target.session_id or ""
                target.session_id = None
                target.acceptance_detail = (
                    f"Operator selected {strategy}; preserve the last-good inputs, "
                    "change the producing source, and rerun every gate."
                )
                target.repair_context = {
                    "category": "operator_recovery",
                    "detail": target.acceptance_detail,
                    "base_checkpoint_id": target.active_verified_checkpoint_id,
                    "target_paths": list(
                        target.materialization_plan.producing_files
                        if target.materialization_plan else target.required_files
                    ),
                    "repair_owner": target.owner,
                }
                target.phase = "repairing"
                goal.phase = "repairing"
                goal.status = "running"
                goal.current_index = target.index
                goal.release_session_id = None
                goal.release_status = "not_started"
                goal.last_error = f"operator selected {strategy} for {target.package_id}"
                failure = next(iter(reversed(goal.failure_records)), None)
                if failure is None:
                    failure = recovery.record_failure(
                        goal, stage="operator", category="manual_recovery",
                        summary=f"operator recovery for {target.package_id}",
                        evidence={"package_id": target.package_id},
                        responsible_owner=prior_owner,
                    )
                recovery.begin_repair(
                    goal, failure, repair_owner=target.owner,
                    strategy=f"operator_{strategy}",
                    input_hashes=self._milestone_input_hashes(goal, target),
                )
                schedule = True
            goal.recovery_state = RecoveryState.repairing
            if not self.goals.save_owned(goal, token):
                raise ValueError("goal changed while applying recovery")
        finally:
            self.goals.release_worker_lease(goal_id, token)
        current = self.goals.get(goal_id) or goal
        self._sys_log("operator_recovery_selected",
            {"goal_id": goal_id, "strategy": strategy},
        )
        if prepare_release:
            self._prepare_goal_release(current)
            self.goals.save(current)
            if current.status == "running" and any(
                    m.status == "pending" for m in current.milestones):
                # The re-run release review routed a defect back to its
                # producer. Like resume_goal, start that repair now; leaving
                # it unscheduled parked a live goal with no worker.
                self._start_ready_packages(current, background=background)
        elif schedule:
            self._start_ready_packages(current, background=background)
        return self.get_goal(goal_id) or current.model_dump()

    def delete_goal(self, goal_id: str) -> bool:
        """Remove the goal record. Its milestone sessions remain in the store."""
        return self.goals.remove(goal_id)

    def _reconcile_goal_orphans(self) -> None:
        """Resume durable work after restart or park it with a truthful reason.

        Terminal package sessions can advance without another author call, and
        dependency-ready packages can be scheduled directly. Only work with no
        resumable transition is parked for operator attention.
        """
        try:
            found = self.goals.list()
        except Exception as e:  # noqa: BLE001 — never stop the server
            self._sys_log("goal_reconcile_error", {"detail": str(e)[:300]})
            return
        for goal in found:
            try:
                self._reconcile_goal_orphan(goal)
            except Exception as e:  # noqa: BLE001 — one bad record, not all of them
                self._sys_log("goal_reconcile_error",
                              {"goal_id": goal.goal_id, "detail": str(e)[:300]})

    def _reconcile_goal_orphan(self, goal: Goal) -> None:
        if goal.status == "cancelled":
            # Older cancellation logic made the parent terminal but
            # left package rows as "running", which kept the dashboard
            # visually alive forever. Normalize those records once.
            changed = False
            if goal.last_error != "cancelled by user":
                goal.last_error = "cancelled by user"
                changed = True
            for package in goal.milestones:
                if package.status == "running":
                    package.status = "cancelled"
                    changed = True
            if changed:
                self.goals.save(goal)
            return
        # The process that held this lease is gone. Left in place, it refuses
        # every later advance, resume and recovery.
        if self.goals.release_worker_lease(goal.goal_id, goal.worker_lease):
            goal.worker_lease = ""
        if goal.status not in ("planning", "running", "draining", "awaiting_release"):
            return
        if goal.milestones and all(package.status == "done" for package in goal.milestones):
            release = (self.manager.load(goal.release_session_id)
                       if goal.release_session_id else None)
            if (goal.status == "awaiting_release" and release is not None
                    and release.status == SessionStatus.awaiting_input):
                return  # reviewed already; it still waits for the user's folder
            # The crash may have happened after the last package was
            # accepted but before (or during) final promotion. Re-enter
            # release preparation directly; it reuses a hash-matching
            # passed review and otherwise creates only the missing
            # review step.
            self._sys_log(
                "goal_release_transition_resumed",
                {"goal_id": goal.goal_id,
                 "release_session_id": goal.release_session_id},
            )
            self._pool.submit(self._resume_release_after_restart, goal.goal_id)
            return
        # A terminal package turn has already spent its model calls and
        # contains durable output/failure evidence. Resume the goal
        # transition itself instead of throwing that work away and
        # forcing another author attempt after every restart. Every one of
        # them: the goal waits for each package it still counts as running.
        ready = any(self._package_ready(goal, index) for index in range(len(goal.milestones)))
        bound = [(package, self.manager.load(package.session_id) if package.session_id else None)
                 for package in goal.milestones if package.status == "running"]
        terminal = [s for _, s in bound if s is not None and s.status in self._TERMINAL]
        # Waiting on the user: answering still advances the goal, so leave it be.
        waiting = any(s is not None and s.status in self._PAUSED for _, s in bound)
        if terminal or waiting:
            for package, session in bound:
                if session is None:  # nothing left to wait for
                    package.status, package.session_id = "pending", None
                    self.goals.save(goal)
        if terminal:
            self._sys_log(
                "goal_terminal_transition_resumed",
                {"goal_id": goal.goal_id,
                 "session_ids": [session.session_id for session in terminal]},
            )
            for session in terminal:
                self._pool.submit(self._maybe_advance_goal, session, True)
            return
        if ready:
            self._sys_log("goal_ready_work_resumed", {"goal_id": goal.goal_id})
            self._pool.submit(self._start_ready_packages, goal, True)
            return
        if waiting:
            return
        parked = self.goals.park_active(goal.goal_id, "interrupted by a server restart")
        if parked is not None:
            self._sys_log("goal_paused",
                          {"goal_id": parked.goal_id, "reason": parked.last_error})

    def goal_timeline(self, goal_id: str) -> dict:
        """One ordered story for a whole goal, plus a derived postmortem.

        Events are logged per-session (goal-scoped ones in that goal's own log,
        or the legacy shared "-" log for goals created before that split, both
        keyed by a goal_id payload), so a goal's narrative was previously scattered
        across files and only recoverable by hand. This merges every related
        log, and summarizes what a human wants after the fact: duration,
        spend per seat, packages/owners/attempts, and how attempts were
        actually lost (completed vs seat outage vs interrupted) so model
        cost and infrastructure cost are separated honestly.
        """
        import json as _json

        goal = self.goals.get(goal_id)
        if goal is None:
            raise KeyError(f"goal {goal_id} not found")

        def read_log(session_id: str) -> list[dict]:
            path = self.store.session_log_path(session_id)
            out: list[dict] = []
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        out.append(_json.loads(line))
                    except _json.JSONDecodeError:
                        continue
            return out

        related = [
            meta for meta in self.store.list_sessions(limit=None)
            if meta.get("goal_id") == goal_id
        ]
        events: list[dict] = []
        for meta in related:
            for record in read_log(meta["session_id"]):
                record["session_id"] = meta["session_id"]
                events.append(record)
        # Goal-scoped events now live in this goal's own log. Goals created
        # before that still have theirs in the shared "-" log, so read both and
        # keep filtering on goal_id — a legacy timeline must not go blank.
        for source in (f"goal-{goal_id}", "-"):
            for record in read_log(source):
                if (record.get("payload") or {}).get("goal_id") == goal_id:
                    record["session_id"] = source
                    events.append(record)
        events.sort(key=lambda record: record.get("ts") or "")
        events = events[-400:]

        attempts = 0
        completed = 0
        outage_attempts = 0
        interrupted = 0
        session_verification_signatures: set[str] = set()
        from .seat_health import UNAVAILABLE_STATES, classify_failure
        for meta in related:
            session = self.manager.load(meta["session_id"])
            if session is None:
                continue
            attempts += session.agent_call_attempts
            successful = sum(self._successful_session_calls(session).values())
            completed += successful
            if session.status == SessionStatus.cancelled:
                interrupted += max(
                    0, session.agent_call_attempts - successful)
            for failure in session.failure_records:
                if ("verification" in failure.stage
                        or "validation" in failure.category):
                    session_verification_signatures.add(
                        failure.fault_signature or failure.failure_id
                    )
            for note in (session.unresolved or []):
                if ("dropped" in str(note)
                        and classify_failure(str(note)) in UNAVAILABLE_STATES):
                    outage_attempts += 1
        failed_other = max(
            0, attempts - completed - interrupted - outage_attempts)
        summary = {
            "status": goal.status,
            "release_status": goal.release_status,
            "created_at": goal.created_at,
            "updated_at": goal.updated_at,
            "calls_used": goal.model_calls_used,
            "call_budget": self._goal_call_budget(goal),
            "calls_by_seat": dict(goal.model_calls_by_seat),
            "attempts": {
                "total": attempts,
                "completed": completed,
                "seat_outage": outage_attempts,
                "interrupted": interrupted,
                "other_failures": failed_other,
            },
            "economics": {
                "useful_completed_calls": completed,
                "repair_attempts": len(goal.repair_history),
                "verification_failures": len({
                    failure.fault_signature or failure.failure_id
                    for failure in goal.failure_records
                    if ("verification" in failure.stage
                        or "validation" in failure.category)
                } | session_verification_signatures),
                "transport_or_seat_failures": outage_attempts,
                "orchestration_calls": max(0, goal.model_calls_used - attempts),
            },
            "recovery_state": goal.recovery_state,
            "failure_records": [item.model_dump() for item in goal.failure_records],
            "repair_history": [item.model_dump() for item in goal.repair_history],
            "last_good_checkpoint": dict(goal.last_good_checkpoint),
            "packages": [
                {
                    "package": package.index + 1,
                    "title": package.title,
                    "owner": package.owner,
                    "status": package.status,
                    "invalidated_attempts": len(package.invalidated_session_ids),
                }
                for package in goal.milestones
            ],
        }
        return {
            "goal_id": goal_id,
            "summary": summary,
            "events": reporting.format_timeline(events),
        }
