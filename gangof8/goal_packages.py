"""Planned builds, part 2: running one package, accepting its files into the shared
staging folder, and recovering one that failed."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Optional

from . import executor, goals, recovery
from .models import Goal, GoalMilestone, MaterializationMode, ProposedAction, Role, Session, utcnow
from .peer_review import _file_authors


class GoalPackages:
    @staticmethod
    def _session_seat_outage(session: Session) -> str:
        """A human-readable seat-outage explanation for a failed session, or
        "" when the failure was not a seat outage. Scans the session's
        unresolved notes for dropped seats whose error classifies as
        hard-unavailable (quota/auth/offline)."""
        from .seat_health import UNAVAILABLE_STATES, classify_failure
        for note in (session.unresolved or []):
            match = re.search(
                r"seat '([\w.\-]+)' dropped[^:]*:\s*(.+)", str(note))
            if not match:
                continue
            seat, error_text = match.group(1), match.group(2)
            state = classify_failure(error_text)
            if state in UNAVAILABLE_STATES:
                return (
                    f"seat {seat} is unavailable ({state.replace('_', ' ')}): "
                    f"{error_text.strip()[:160]}"
                )
        return ""

    @staticmethod
    def _session_orchestrator_failure(session: Session) -> Optional[ProposedAction]:
        return next(
            (
                action for action in reversed(session.proposed_actions)
                if action.status == "failed"
                and action.failure_layer == "orchestrator"
            ),
            None,
        )

    @staticmethod
    def _milestone_input_hashes(
        goal: Goal, milestone: GoalMilestone,
    ) -> dict[str, str]:
        """Seal every accepted byte the package actually consumes."""
        wanted = {
            name.replace("\\", "/")
            for name in [
                *milestone.dependencies,
                *((milestone.materialization_plan.authoritative_inputs)
                  if milestone.materialization_plan else []),
            ]
            if name
        }
        hashes: dict[str, str] = {}
        for package in goal.milestones:
            if package.status != "done":
                continue
            for name, digest in package.accepted_hashes.items():
                normalized = name.replace("\\", "/")
                if not wanted or normalized in wanted:
                    hashes[normalized] = digest
        return hashes

    @staticmethod
    def _merge_goal_research_provenance(
        goal: Goal, milestone: GoalMilestone, session: Session,
    ) -> None:
        existing = {
            (str(item.get("session_id") or ""), str(item.get("recorded_at") or ""))
            for item in goal.research_provenance
        }
        for raw in session.research_provenance:
            item = dict(raw)
            item["session_id"] = session.session_id
            item["package_id"] = milestone.package_id
            key = (session.session_id, str(item.get("recorded_at") or ""))
            if key not in existing:
                goal.research_provenance.append(item)
                existing.add(key)
        modes = {str(item.get("mode") or "") for item in goal.research_provenance}
        if "retrieved" in modes:
            goal.research_mode = "retrieved"
        elif "capability_gap" in modes or "recall_only" in modes:
            goal.research_mode = "capability_gap"

    def _recover_failed_milestone(
        self, goal: Goal, milestone: GoalMilestone, session: Session,
        category: str, detail: str,
    ) -> bool:
        """Apply bounded recovery; approval policy governs actions, not diagnosis."""
        prior_repair = next(
            (attempt for attempt in reversed(goal.repair_history)
             if attempt.status == "started" and attempt.owner == milestone.owner),
            None,
        )
        if prior_repair is not None:
            recovery.finish_repair(goal, prior_repair, verified=False)
        orchestrator_action = self._session_orchestrator_failure(session)
        if orchestrator_action is not None:
            exact = (
                f"{orchestrator_action.kind}: "
                f"{orchestrator_action.error or detail}"
            )
            failure = recovery.record_failure(
                goal,
                stage="orchestrator",
                category="capability_contract",
                summary=exact,
                evidence={
                    "package_id": milestone.package_id,
                    "milestone": milestone.index,
                    "session_id": session.session_id,
                    "action_id": orchestrator_action.action_id,
                    "diagnostic": exact,
                },
                responsible_owner="coordinator",
                recoverable=False,
                producer_paths=(
                    list(milestone.materialization_plan.producing_files)
                    if milestone.materialization_plan else []
                ),
            )
            recovery.mark_exhausted(goal, failure)
            milestone.status = "failed"
            goal.status = "failed"
            goal.last_error = (
                "manual intervention required: orchestrator capability contract "
                f"failed; {exact}"
            )[:300]
            self._sys_log(
                "goal_orchestrator_failure",
                {"goal_id": goal.goal_id, "package": milestone.package_id,
                 "session_id": session.session_id,
                 "action_id": orchestrator_action.action_id,
                 "fault_signature": failure.fault_signature,
                 "error": orchestrator_action.error},
            )
            return False
        unresolved_failures = [
            item for item in session.failure_records
            if item.resolution_state != "resolved"
        ]
        # Missing-output verification is commonly the final symptom of an
        # earlier build/test/dependency failure.  Recovery must diagnose and
        # fingerprint the causal execution failure, not repeatedly retry the
        # most recent secondary symptom.
        causal_categories = {
            "build_command_failed",
            "test_command_failed",
            "dependency_install_failed",
            "invalid_producer",
            "dependency_closure",
        }
        source_failure = next(
            (
                item for item in reversed(unresolved_failures)
                if item.category in causal_categories
            ),
            unresolved_failures[-1] if unresolved_failures else None,
        )
        self._preserve_failed_producer(goal, milestone, session, source_failure)
        failure_stage = source_failure.stage if source_failure else "milestone"
        failure_category = source_failure.category if source_failure else category
        failure_summary = (
            source_failure.summary if source_failure else category
        )
        failure = recovery.record_failure(
            goal,
            stage=failure_stage,
            category=failure_category,
            summary=f"{milestone.package_id or milestone.index}: {failure_summary}",
            evidence={"package_id": milestone.package_id,
                      "milestone": milestone.index,
                      "diagnostic": detail[:1000],
                      "session_failure_id": (
                          source_failure.failure_id if source_failure else ""
                      )},
            responsible_owner=milestone.owner,
            recoverable=(source_failure.recoverable if source_failure else True),
            validator_id=(source_failure.validator_id if source_failure else ""),
            producer_paths=(
                list(source_failure.repair_scope)
                if source_failure else
                list(milestone.materialization_plan.producing_files)
                if milestone.materialization_plan else []
            ),
            expected_hash=(source_failure.expected_hash if source_failure else ""),
            command_result=(source_failure.command_result if source_failure else {}),
        )
        # Preserve the rich changing diagnostic without letting incidental
        # wording create an unbounded series of distinct fault signatures.
        failure.evidence["diagnostic"] = detail[:1000]
        if not failure.recoverable:
            recovery.mark_exhausted(goal, failure)
            milestone.status = "failed"
            goal.status = "failed"
            goal.last_error = (
                f"manual intervention required: {failure.stage} / "
                f"{failure.category}; {detail}"
            )[:300]
            self._sys_log(
                "goal_nonrecoverable_failure",
                {"goal_id": goal.goal_id, "package": milestone.package_id,
                 "stage": failure.stage, "category": failure.category,
                 "fault_signature": failure.fault_signature,
                 "reason": detail[:500]},
            )
            return False
        frontier = [
            seat for seat in self._frontier_seats()
            if seat in self.panel and not self.seat_health.is_unavailable(seat)
        ]
        decision = recovery.choose_goal_recovery(
            goal, failure, milestone.owner, frontier)
        if decision.action == "exhausted":
            recovery.mark_exhausted(goal, failure)
            milestone.status = "failed"
            goal.status = "failed"
            goal.last_error = (
                f"manual intervention required: {milestone.package_id or milestone.title} "
                f"exhausted bounded recovery for {category}; {detail}"
            )[:300]
            self._sys_log("goal_recovery_exhausted",
                {"goal_id": goal.goal_id, "package": milestone.package_id,
                 "fault_signature": failure.fault_signature,
                 "attempt": decision.attempt},
            )
            return False
        attempt = recovery.begin_repair(
            goal, failure,
            repair_owner=decision.owner,
            strategy=decision.action,
            input_hashes=self._milestone_input_hashes(goal, milestone),
        )
        if attempt is None:
            recovery.mark_exhausted(goal, failure)
            milestone.status = "failed"
            goal.status = "failed"
            goal.last_error = "manual intervention required: unchanged retry rejected"
            return False
        previous_owner = milestone.owner
        milestone.owner = decision.owner
        milestone.status = "pending"
        milestone.resume_session_id = milestone.session_id or session.session_id
        milestone.session_id = None
        # The owner's RETRY CORRECTION must carry the causal execution record,
        # not the downstream symptom. A live retry was told only "no .pdf file
        # was produced" while the recorded cause was its own generator raising
        # at build time, so it re-authored blind. Keep the traceback's tail:
        # that is where the exception message lives.
        retry_detail = f"{category}: {detail}"
        # Up to two distinct causal records, newest first: a repair's own
        # rejected command must not hide the producer crash it failed to fix.
        causal_records = []
        seen_causes: set[str] = set()
        for item in reversed(unresolved_failures):
            key = (item.summary or "")[-300:]
            if item.category in causal_categories and key not in seen_causes:
                seen_causes.add(key)
                causal_records.append(item)
            if len(causal_records) == 2:
                break
        if causal_records:
            parts = []
            for item in causal_records:
                causal = item.summary or ""
                if len(causal) > 700:
                    causal = causal[:150] + "\n...\n" + causal[-550:]
                parts.append(f"{item.category}: {causal}")
            retry_detail = (
                "\n\nEarlier: ".join(parts)
                + f"\nResulting symptom: {category}: {detail[:200]}"
            )
        if milestone.candidate_checkpoint_id:
            retry_detail += (
                "\nThe failed producer from that attempt is in your working set "
                "as an UNVERIFIED repair baseline: fix the cause in it and emit "
                "the complete corrected file rather than starting over."
            )
        milestone.acceptance_detail = (
            f"{retry_detail}\nFault signature: {failure.fault_signature}. "
            "Change the producing source or relevant implementation; do not "
            "repeat unchanged bytes."
        )[:1600]
        # Never demote or erase the last verified candidate merely because a
        # repair branch is starting. The branch becomes authoritative only
        # after it passes objective verification and seals a new checkpoint.
        milestone.repair_context = {
            "failure_id": failure.failure_id,
            "fault_signature": failure.fault_signature,
            "category": failure.category,
            "detail": retry_detail[:1600],
            "base_checkpoint_id": milestone.active_verified_checkpoint_id,
            "target_paths": list(failure.repair_scope),
            "repair_owner": decision.owner,
        }
        milestone.phase = "repairing"
        goal.phase = "repairing"
        goal.status = "running"
        goal.current_index = milestone.index
        goal.release_status = "not_started"
        goal.release_session_id = None
        goal.last_error = (
            f"automatic recovery {decision.attempt}: {decision.action} "
            f"for {milestone.package_id or milestone.title}"
        )
        self._record_work_item(
            goal,
            milestone.package_id,
            "repairing",
            "ready",
            checkpoint_id=milestone.active_verified_checkpoint_id,
        )
        self._sys_log("goal_recovery_scheduled",
            {"goal_id": goal.goal_id, "package": milestone.package_id,
             "from_owner": previous_owner, "to_owner": decision.owner,
             "strategy": decision.action, "attempt": decision.attempt,
             "fault_signature": failure.fault_signature},
        )
        return True

    def _restore_failed_producer(
        self, session: Session, milestone: GoalMilestone,
    ) -> None:
        """Hand a repair attempt the exact failed producer bytes to fix.

        _preserve_failed_producer seals them, but nothing put them back: live
        retries got an empty working set and re-authored an ~80KB generator
        from scratch, discarding a producer that needed a one-line repair. The
        bytes land in the session sandbox, which the package working set
        already copies as the (unverified) repair baseline.
        """
        if not milestone.candidate_checkpoint_id:
            return
        planned = set(
            milestone.materialization_plan.producing_files
            if milestone.materialization_plan else []
        )
        try:
            record = self.checkpoints.get(milestone.candidate_checkpoint_id)
            names = [
                name for name in (record or {}).get("manifest", {})
                if not planned or name in planned
            ]
            if not names:
                return
            restored = self.checkpoints.materialize(
                milestone.candidate_checkpoint_id,
                executor.artifacts_dir(self.store.data_dir, session.session_id),
                names=names,
            )
        except (KeyError, OSError, ValueError) as exc:
            self.store.log_event(
                session.session_id, "failed_producer_restore_failed",
                {"checkpoint_id": milestone.candidate_checkpoint_id,
                 "reason": str(exc)[:300]},
            )
            return
        self.store.log_event(
            session.session_id, "failed_producer_restored",
            {"checkpoint_id": milestone.candidate_checkpoint_id,
             "files": sorted(restored)},
        )

    def _preserve_failed_producer(
        self,
        goal: Goal,
        milestone: GoalMilestone,
        session: Session,
        source_failure,
    ) -> None:
        """Checkpoint failed source bytes for the next bounded repair attempt."""
        if not goal.staging_root:
            return
        planned = list(
            milestone.materialization_plan.producing_files
            if milestone.materialization_plan else []
        )
        scoped = list(source_failure.repair_scope) if source_failure else []
        producer_paths = {
            name.replace("\\", "/") for name in [*scoped, *planned] if name
        }
        if not producer_paths:
            return
        latest = {}
        for action in session.proposed_actions:
            name = str(action.filename or action.args.get("filename") or "").replace(
                "\\", "/"
            )
            if (
                name in producer_paths
                and action.kind in {"write_file", "edit_file"}
                and action.status == "executed"
                and (action.content or action.args.get("content"))
            ):
                latest[name] = action
        if not latest:
            return
        candidate_paths: dict[str, Path] = {}
        for name, action in latest.items():
            path = Path(action.result_path) if action.result_path else None
            if path is not None and path.is_file():
                candidate_paths[name] = path
        if not candidate_paths:
            return
        try:
            record = self.checkpoints.seal_paths(
                goal_id=goal.goal_id,
                package_id=milestone.package_id,
                session_id=session.session_id,
                paths=candidate_paths,
                parent_id=milestone.active_verified_checkpoint_id,
                state="failed_candidate",
                evidence={
                    "causal_failure_id": (
                        source_failure.failure_id if source_failure else ""
                    )
                },
            )
        except (OSError, ValueError):
            return
        milestone.candidate_checkpoint_id = record["checkpoint_id"]
        milestone.recovery_source_checkpoint = record
        self._sys_log(
            "goal_failed_producer_preserved",
            {
                "goal_id": goal.goal_id,
                "package": milestone.package_id,
                "session_id": session.session_id,
                "checkpoint_id": record["checkpoint_id"],
                "producer_paths": list(record["manifest"]),
            },
        )

    def _route_around_unavailable_owners(self, goal: Goal) -> None:
        """Reassign pending packages away from seats that cannot answer.

        A seat in a hard-unavailable state (quota exhausted, auth expired,
        CLI offline) fails every attempt by definition; scheduling against
        it burns budget and surfaces as a fake-fatal session error. When a
        healthy frontier seat exists, transfer ownership BEFORE the session
        opens and say so; when none exists, the package start will fail
        honestly and the goal error names the seat, not the symptom.
        """
        changed = False
        for package in goal.milestones:
            if package.status != "pending" or not package.owner:
                continue
            if not self.seat_health.is_unavailable(package.owner):
                continue
            replacement = next(
                (seat for seat in self._frontier_seats()
                 if seat in self.panel and seat != package.owner
                 and not self.seat_health.is_unavailable(seat)),
                None,
            )
            if replacement is None:
                continue
            reason = self.seat_health.state(package.owner)
            self._sys_log("package_owner_rerouted_seat_unavailable",
                {"goal_id": goal.goal_id, "package": package.index + 1,
                 "from_owner": package.owner, "to_owner": replacement,
                 "seat_state": reason,
                 "detail": self.seat_health.reason(package.owner)[:200]},
            )
            package.owner = replacement
            changed = True
        if changed:
            self.goals.save(goal)

    @staticmethod
    def _record_work_item(
        goal: Goal,
        package_id: str,
        phase: str,
        status: str,
        *,
        session_id: str = "",
        checkpoint_id: str = "",
    ) -> dict:
        """Upsert one idempotent durable phase cursor."""
        identity = hashlib.sha256(
            f"{goal.goal_id}|{package_id}|{phase}|{checkpoint_id}".encode("utf-8")
        ).hexdigest()[:24]
        key = f"wi_{identity}"
        item = next(
            (entry for entry in goal.work_items
             if entry.get("work_item_id") == key),
            None,
        )
        if item is None:
            item = {
                "work_item_id": key,
                "package_id": package_id,
                "phase": phase,
                "checkpoint_id": checkpoint_id,
                "created_at": utcnow(),
            }
            goal.work_items.append(item)
        item.update({
            "status": status,
            "session_id": session_id,
            "updated_at": utcnow(),
        })
        goal.phase = phase
        return item

    def _bind_milestone_session(
        self, goal: Goal, index: int,
    ) -> Optional[tuple[Goal, Session]]:
        """Create a session and atomically bind it to one live goal epoch."""
        current = self.goals.get(goal.goal_id)
        if (current is None or current.status != "running" or current.epoch != goal.epoch
                or not (0 <= index < len(current.milestones))):
            return None
        if (current.delivery_mode == "final_batch" and not self._package_ready(current, index)):
            return None
        if (current.delivery_mode != "final_batch"
                and (current.current_index != index or current.current is None)):
            return None
        if current.milestones[index].materialization_plan is None:
            current.milestones[index].materialization_plan = self._materialization_plan(
                current.milestones[index], current.outcome_contract)
            if (current.milestones[index].materialization_plan.mode
                    == MaterializationMode.build):
                for producer in current.milestones[index].materialization_plan.producing_files:
                    if producer not in current.milestones[index].required_files:
                        current.milestones[index].required_files.append(producer)
            self.goals.save(current)
        session = self._open(
            goals.compose_milestone_task(current, index),
            "goal",
            None,
            None,
            outcome_contract=current.outcome_contract,
            execution_profile=current.execution_profile,
            routing_decision=current.routing_decision,
            playbook_id=current.playbook_id,
            approval_policy=current.approval_policy,
        )
        bound = self.goals.bind_milestone(
            current.goal_id, index, current.epoch, session.session_id)
        if bound is None:
            self.store.delete_session(session.session_id)
            return None
        milestone = bound.milestones[index]
        self._record_work_item(
            bound,
            milestone.package_id,
            "repairing" if milestone.repair_context else "baseline_ready",
            "running",
            session_id=session.session_id,
            checkpoint_id=milestone.active_verified_checkpoint_id,
        )
        self.goals.save(bound)
        return bound, session

    def _start_milestone(self, goal: Goal, index: int, background: bool) -> Optional[Session]:
        """Bind a fresh session to the package, then run it outside the goal lock."""
        with self._goal_locks[goal.goal_id]:
            started = self._bind_milestone_session(goal, index)
        if started is None:
            return None
        bound, session = started
        milestone = bound.milestones[index]
        prior_hashes: dict[str, str] = {}
        for prior in bound.milestones:
            if prior.status == "done":
                prior_hashes.update(prior.accepted_hashes)
        session.goal_id = bound.goal_id
        session.goal_milestone = index
        session.goal_epoch = bound.epoch
        session.goal_background = bound.background
        session.collaboration_mode = bound.collaboration_mode
        session.delivery_mode = bound.delivery_mode
        session.work_package_id = milestone.package_id
        session.work_package_owner = milestone.owner
        session.materialization_plan = milestone.materialization_plan
        session.repair_mode = bool(milestone.repair_context)
        session.base_checkpoint_id = milestone.active_verified_checkpoint_id
        session.candidate_checkpoint_id = milestone.candidate_checkpoint_id
        session.reused_participation_reports = list(
            milestone.participation_reports
        ) if session.repair_mode else []
        session.phase = "repairing" if session.repair_mode else "baseline_ready"
        self._restore_failed_producer(session, milestone)
        if milestone.resume_session_id and not session.repair_mode:
            previous = self.manager.load(milestone.resume_session_id)
            if previous is not None and previous.work_package_id == milestone.package_id:
                session.candidate_fallbacks = list(
                    previous.candidate_fallbacks
                )
                session.candidate_fallback_groups = [
                    list(group) for group in previous.candidate_fallback_groups
                ]
                standby_names = {
                    name
                    for group in session.candidate_fallback_groups
                    for name in group
                } | set(session.candidate_fallbacks)
                resumable_kinds = {
                    "write_file", "edit_file", "install_deps",
                    "build_artifact", "run_tests",
                }
                session.proposed_actions = []
                for prior_action in previous.proposed_actions:
                    if prior_action.kind not in resumable_kinds:
                        continue
                    if (prior_action.role == Role.panelist
                            and prior_action.filename not in standby_names):
                        continue
                    restored = prior_action.model_copy(deep=True)
                    restored.session_id = session.session_id
                    restored.status = "proposed"
                    restored.approval_id = None
                    restored.result_path = None
                    restored.error = None
                    session.proposed_actions.append(restored)
                session.contributions = [
                    item.model_copy(deep=True) for item in previous.contributions
                ]
                session.collaboration_assignments = [
                    item.model_copy(deep=True)
                    for item in previous.collaboration_assignments
                ]
                for assignment in session.collaboration_assignments:
                    if assignment.status in {"running", "requesting_context"}:
                        assignment.status = "pending"
                session.collaboration_baseline = dict(
                    previous.collaboration_baseline
                )
                session.collaboration_integrated_files = list(
                    previous.collaboration_integrated_files
                )
                session.collaboration_integration_status = (
                    previous.collaboration_integration_status
                )
                session.package_output_authors = dict(
                    previous.package_output_authors
                )
                session.package_output_history = dict(
                    previous.package_output_history
                )
                session.phase = previous.phase or "baseline_ready"
                self.store.log_event(
                    session.session_id,
                    "package_phase_resumed",
                    {
                        "from_session_id": previous.session_id,
                        "phase": session.phase,
                        "reused_actions": len(session.proposed_actions),
                        "reused_contributions": sum(
                            1 for item in session.collaboration_assignments
                            if item.status == "contributed"
                        ),
                    },
                )
        session.resource_roster = list(bound.resource_roster or session.panel)
        if bound.research_mode == "retrieved":
            reusable = [
                dict(item) for item in bound.research_provenance
                if item.get("mode") == "retrieved" and item.get("evidence")
            ]
            if reusable:
                session.research_mode = "retrieved"
                session.research_provenance = reusable
        session.participation_mode = bound.participation_mode
        if milestone.package_id.startswith("portfolio_research_"):
            # Each dossier already has a disjoint, explicit folder assignment.
            # Convening the full council for every shard multiplies cost without
            # adding coverage; save broad challenge for the one final report.
            session.participation_mode = "focused"
        session.package_helpers = [
            seat for seat in session.resource_roster
            if seat and seat != milestone.owner
        ]
        session.assembly_mode, session.assembly_template = self._assembly_contract(milestone)
        session.frontier_author_seats = self._frontier_seats()
        session.required_frontier_authors = (
            [milestone.owner]
            if (not session.assembly_mode
                and milestone.owner in session.frontier_author_seats)
            else []
        )
        if bound.delivery_mode == "final_batch":
            session.workspace_root = bound.staging_root
            session.established_root = bound.established_root
            session.delivery_root = bound.delivery_root
            if (session.participation_mode != "focused"
                    and session.resource_roster):
                # The owner controls final bytes, but every enabled resource is
                # part of the Planned team from package start. Keeping only the
                # owner here made the live council announce a gang of one even
                # though peers were scheduled to challenge the baseline later.
                session.panel = list(dict.fromkeys(session.resource_roster))
            elif milestone.owner:
                session.panel = [milestone.owner]
        session.required_files = list(milestone.required_files)
        ready_contract_files: list[str] = []
        pending_contract_files: list[str] = []
        for dependency_index in milestone.contract_depends_on:
            dependency = bound.milestones[dependency_index]
            target = (ready_contract_files if dependency.status == "done"
                      else pending_contract_files)
            target.extend(
                name for name in dependency.required_files
                if Path(name).suffix.lower() in (".js", ".mjs")
            )
        session.runtime_dependencies = list(dict.fromkeys(
            list(milestone.dependencies)
            + list(
                milestone.materialization_plan.authoritative_inputs
                if milestone.materialization_plan else []
            )
            + ready_contract_files
        ))
        session.deferred_runtime_dependencies = list(dict.fromkeys(pending_contract_files))
        # A same-path dependency is an in-place revision target, not an
        # immutable predecessor.  The old hash gate compared the edited file to
        # its own pre-edit hash and made every correct revision fail forever.
        mutable = {name.replace("\\", "/") for name in session.required_files}
        session.revision_targets = [
            name.replace("\\", "/") for name in session.runtime_dependencies
            if name.replace("\\", "/") in mutable
        ]
        session.dependency_hashes = {
            name: prior_hashes[name] for name in session.runtime_dependencies
            if name in prior_hashes and name.replace("\\", "/") not in mutable
        }
        if session.materialization_plan is not None:
            session.materialization_plan.input_hashes = dict(session.dependency_hashes)
            if session.materialization_plan.build is not None:
                session.materialization_plan.build.inputs = list(dict.fromkeys([
                    *session.materialization_plan.build.inputs,
                    *session.materialization_plan.authoritative_inputs,
                    *session.materialization_plan.producing_files,
                ]))
        session.revision_base_hashes = {
            name: prior_hashes[name] for name in session.revision_targets if name in prior_hashes
        }
        session.acceptance_commands = list(milestone.acceptance_commands)
        self.store.save_session(session)
        self.store.log_event(session.session_id, "goal_milestone_started",
                             {"goal_id": bound.goal_id, "milestone": index + 1,
                              "of": len(bound.milestones), "title": milestone.title,
                              "epoch": bound.epoch})
        return self._run_owned(session, self._run_full, background=background)

    @staticmethod
    def _goal_delivery_manifest(
        session: Session, required: list[str]
    ) -> tuple[list[str], list[str], dict[str, str]]:
        """Exact-path, hash-bearing manifest of artifacts actually promoted."""
        promoted = {
            a.filename.replace("\\", "/"): a.result_path
            for a in session.proposed_actions
            if a.kind == "promote" and a.status == "executed" and a.result_path
        }
        missing = [name for name in required if name not in promoted]
        accepted = [promoted[name] for name in required if name in promoted]
        if not required:
            accepted = list(dict.fromkeys(promoted.values()))
        hashes: dict[str, str] = {}
        for name, path in promoted.items():
            try:
                hashes[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except OSError:
                if name in required:
                    missing.append(name)
        return accepted, list(dict.fromkeys(missing)), hashes

    @staticmethod
    def _goal_output_sources(
        session: Session, required: list[str],
    ) -> tuple[dict[str, Path], list[str]]:
        latest: dict[str, Path] = {}
        for action in session.proposed_actions:
            name = action.filename.replace("\\", "/")
            if (
                action.role != Role.panelist
                and action.kind in ("write_file", "edit_file")
                and action.status == "executed"
                and action.result_path
            ):
                latest[name] = Path(action.result_path)
            if (
                action.role != Role.panelist
                and action.kind == "build_artifact"
                and action.status == "executed"
            ):
                declared = [
                    item.strip().replace("\\", "/")
                    for item in str(action.args.get("produces") or "").split(",")
                    if item.strip()
                ]
                try:
                    produced = [
                        Path(item) for item in json.loads(
                            action.args.get("produced_paths") or "[]"
                        )
                    ]
                except (json.JSONDecodeError, TypeError):
                    produced = []
                for output_name, output_path in zip(declared, produced):
                    latest[output_name] = output_path
        sources = {
            name.replace("\\", "/"): latest[name.replace("\\", "/")]
            for name in required
            if name.replace("\\", "/") in latest
            and latest[name.replace("\\", "/")].is_file()
        }
        missing = [
            name for name in required if name.replace("\\", "/") not in sources
        ]
        return sources, missing

    @staticmethod
    def _goal_stage_manifest(
        session: Session, required: list[str], staging_root: str,
    ) -> tuple[list[str], list[str], dict[str, str]]:
        """Copy only verified package outputs into the shared goal overlay."""
        stage = Path(staging_root)
        stage.mkdir(parents=True, exist_ok=True)
        sources, missing = GoalPackages._goal_output_sources(session, required)
        accepted: list[str] = []
        hashes: dict[str, str] = {}
        for name in required:
            source = sources.get(name.replace("\\", "/"))
            if source is None or not source.is_file():
                continue
            try:
                target = executor.resolve_in_workspace(stage, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                if source.resolve() != target.resolve():
                    shutil.copy2(source, target)
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
            except (OSError, executor.ExecutionError):
                missing.append(name)
                continue
            accepted.append(str(target))
            hashes[name.replace("\\", "/")] = digest
        return accepted, list(dict.fromkeys(missing)), hashes

    @staticmethod
    def _portfolio_package_names(milestone: GoalMilestone) -> list[str]:
        prefix = "portfolio-folders:"
        raw = milestone.interface_contract or ""
        if not raw.startswith(prefix):
            return []
        try:
            value = json.loads(raw[len(prefix):])
        except (json.JSONDecodeError, TypeError):
            return []
        return [str(item) for item in value if str(item).strip()]

    @staticmethod
    def _portfolio_report_failures(
        path: Path, expected_names: list[str], *, final_report: bool, task_text: str = "",
    ) -> list[str]:
        """What is missing, measured against the labels `task_text` asked for."""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return [f"portfolio output could not be read: {exc}"]
        failures: list[str] = []
        asked = re.search(r"literal labels:? APP, ([A-Z][A-Z, ]*[A-Z])", task_text)
        ranked = final_report and (not asked or "Top Opportunities" in task_text)
        if ranked:
            upper = text.upper()
            if "EXECUTIVE SUMMARY" not in upper:
                failures.append("portfolio report is missing EXECUTIVE SUMMARY")
            if "TOP OPPORTUNITIES" not in upper:
                failures.append("portfolio report is missing TOP OPPORTUNITIES")
        matches = list(re.finditer(
            r"(?im)^\s*(?:[-*]\s*)?APP\s*:\s*(.+?)\s*$", text
        ))
        sections: dict[str, str] = {}
        for index, match in enumerate(matches):
            name = re.sub(r"[*_`]", "", match.group(1)).strip().casefold()
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            sections[name] = text[match.end():end]
        if ranked and "EXECUTIVE SUMMARY" in text.upper():
            summary_start = text.upper().find("EXECUTIVE SUMMARY")
            summary_end = matches[0].start() if matches else len(text)
            summary = text[summary_start:summary_end]
            for expected in expected_names:
                if not re.search(
                    rf"(?i)(?<![\w-]){re.escape(expected)}(?![\w-])",
                    summary,
                ):
                    failures.append(
                        f"executive ranking omits top-level folder {expected}"
                    )
        labels = asked[1].split(", ") if asked else (
            "PURPOSE", "STACK", "DEPENDENCIES", "RUN", "AUDIENCE",
            "COMPLETENESS", "IMPLEMENTED", "EVIDENCE", "MARKET",
            "DIFFERENTIATION", "MONETIZATION", "DEVELOPMENT DISTANCE",
            "LEVERAGE", "VERDICT", "NEXT STEPS",
        )
        for expected in expected_names:
            section = sections.get(expected.casefold())
            if section is None:
                failures.append(f"missing APP record for top-level folder {expected}")
                continue
            for label in labels:
                if not re.search(
                    rf"(?im)^\s*(?:[-*]\s*)?{re.escape(label)}\s*:[^\r\n]*\S",
                    section,
                ):
                    failures.append(f"{expected}: missing {label} field")
        if failures:
            omitted = max(0, len(failures) - 30)
            failures = failures[:30]
            if omitted:
                failures.append(f"{omitted} additional portfolio coverage failures")
        return failures

    @staticmethod
    def _accepted_output_provenance(
        session: Session, required: list[str], hashes: dict[str, str],
    ) -> dict[str, dict]:
        """Bind accepted hashes to the real author or deterministic transform."""
        records: dict[str, dict] = {}
        file_authors = _file_authors(session)
        assembly_result = dict(session.assembly_result or {})
        deterministic = bool(assembly_result)
        model_calls = int(assembly_result.get("model_calls") or 0)
        for raw_name in required:
            name = raw_name.replace("\\", "/")
            history = session.package_output_history.get(name) or []
            authored = next(
                (entry for entry in reversed(history)
                 if entry.get("status") == "completed" and entry.get("agent")),
                None,
            )
            build_action = next((
                action for action in reversed(session.proposed_actions)
                if action.kind == "build_artifact" and action.status == "executed"
                and name in {part.strip().replace("\\", "/") for part in
                             str(action.args.get("produces") or "").split(",")}
            ), None)
            if build_action is not None:
                record = {
                    "sha256": hashes.get(name, ""),
                    "session_id": session.session_id,
                    "method": "deterministic_build",
                    "agent": session.work_package_owner or None,
                    "build_action_id": build_action.action_id,
                    "command": build_action.args.get("command", ""),
                    "producer_files": list(
                        session.materialization_plan.producing_files
                        if session.materialization_plan else []
                    ),
                    "input_hashes": dict(
                        session.materialization_plan.input_hashes
                        if session.materialization_plan else {}
                    ),
                }
            elif deterministic:
                record = {
                    "sha256": hashes.get(name, ""),
                    "session_id": session.session_id,
                    "method": (
                        "model_template+deterministic_assembly"
                        if model_calls else "deterministic_assembly"
                    ),
                    "agent": authored.get("agent") if model_calls and authored else None,
                    "template_hash": assembly_result.get("template_hash", ""),
                    "source_hashes": dict(assembly_result.get("source_hashes") or {}),
                }
            else:
                record = {
                    "sha256": hashes.get(name, ""),
                    "session_id": session.session_id,
                    "method": "model_authored",
                    "agent": authored.get("agent") if authored else None,
                }
            record["authors"] = file_authors
            records[name] = record
        return records

    def _goal_acceptance(self, session: Session, milestone: GoalMilestone) -> tuple[bool, list[str], str]:
        if session.outcome != "succeeded":
            detail = session.stop_reason or session.outcome or "session did not succeed"
            return False, [], f"milestone execution did not succeed: {detail}"
        if not milestone.contract_declared:
            return False, [], "planner omitted the required OUTPUTS contract"
        if milestone.contract_error:
            return False, [], "invalid delivery contract: " + milestone.contract_error
        if milestone.requires_delivery and not milestone.required_files:
            return False, [], "delivery contract declares no required files"
        goal = self.goals.get(session.goal_id) if session.goal_id else None
        if goal and goal.delivery_mode == "final_batch":
            sources, source_missing = self._goal_output_sources(
                session, milestone.required_files,
            )
            if source_missing:
                return False, [], (
                    "required delivery missing: " + ", ".join(source_missing)
                )
            candidate_hashes = {
                name: hashlib.sha256(path.read_bytes()).hexdigest()
                for name, path in sources.items()
            }
            previous_hashes = {
                name.replace("\\", "/"): digest
                for name, digest in milestone.accepted_hashes.items()
            }
            if (
                session.repair_mode
                and previous_hashes
                and candidate_hashes
                and all(
                    candidate_hashes.get(name) == digest
                    for name, digest in previous_hashes.items()
                )
            ):
                return False, [], (
                    "repair produced byte-identical output; skipped another "
                    "release verifier and retained the prior accepted artifact"
                )
            portfolio_names = self._portfolio_package_names(milestone)
            if portfolio_names and milestone.required_files:
                candidate = sources.get(
                    milestone.required_files[0].replace("\\", "/")
                )
                if candidate is not None:
                    coverage_failures = self._portfolio_report_failures(
                        candidate,
                        portfolio_names,
                        final_report=(milestone.package_id == "portfolio_report"),
                        task_text=milestone.task_text,
                    )
                    if coverage_failures:
                        return False, [], (
                            "portfolio coverage rejected before release: "
                            + " | ".join(coverage_failures)
                        )[:1800]
                    if (
                        session.repair_mode
                        and milestone.package_id == "portfolio_report"
                        and goal.staging_root
                    ):
                        try:
                            baseline = executor.resolve_in_workspace(
                                Path(goal.staging_root),
                                milestone.required_files[0],
                            )
                            baseline_failures = self._portfolio_report_failures(
                                baseline,
                                portfolio_names,
                                final_report=True,
                                task_text=milestone.task_text,
                            )
                            baseline_size = baseline.stat().st_size
                            candidate_size = candidate.stat().st_size
                        except (OSError, executor.ExecutionError):
                            baseline_failures = ["baseline unavailable"]
                            baseline_size = 0
                            candidate_size = 0
                        if (
                            not baseline_failures
                            and baseline_size
                            and candidate_size < baseline_size * 0.70
                        ):
                            return False, [], (
                                "repair regressed a complete portfolio artifact "
                                f"from {baseline_size} to {candidate_size} bytes; "
                                "retained the larger accepted baseline instead "
                                "of allowing a lossy takeover"
                            )
            accepted, missing, _ = self._goal_stage_manifest(
                session, milestone.required_files, goal.staging_root)
        else:
            accepted, missing, _ = self._goal_delivery_manifest(session, milestone.required_files)
        if missing:
            return False, accepted, "required delivery missing: " + ", ".join(missing)
        return True, accepted, "acceptance passed"
