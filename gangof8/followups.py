"""Replies to a finished run: an acknowledgement closes it, a question or a correction
continues it in a new session."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from . import config
from .models import Complexity, Goal, Session, SessionStatus, TaskType
from .uploads import attachment_context
from .workbench import (
    artifact_manifest as build_artifact_manifest, OutcomeContract, resolve_artifact,
)


class Followups:
    _TERMINAL_ACKNOWLEDGEMENTS = {
        "accept",
        "accepted",
        "acknowledged",
        "agree",
        "all good",
        "approve",
        "approved",
        "done",
        "good",
        "great",
        "i accept",
        "i approve",
        "looks good",
        "looks great",
        "ok",
        "okay",
        "perfect",
        "sounds good",
        "thank you",
        "thanks",
        "that works",
        "works for me",
        "yes",
        "yes thank you",
        "yes thanks",
    }

    _PENDING_ACKNOWLEDGEMENTS = {
        "accept", "agree", "approve", "continue", "go ahead", "ok", "okay",
        "proceed", "resume", "yes",
    }

    def _resolve_pending_acknowledgement(
        self, text: str, *, background: bool, attachments: Optional[list[str]],
    ) -> Optional[tuple[str, Session | Goal]]:
        """Route a bare acknowledgment to one unambiguous pending state."""
        if attachments:
            return None
        normalized = re.sub(r"[\s.!?,;:]+", " ", (text or "").casefold()).strip()
        if normalized not in self._PENDING_ACKNOWLEDGEMENTS:
            return None
        approvals = self.pending_approvals()
        inputs = [item for item in self.pending_inputs()
                  if item.get("purpose") in {"continue_rounds", "integration_decision"}]
        if len(approvals) + len(inputs) == 1:
            if approvals:
                pending = approvals[0]
                session = self.approve(
                    pending["session_id"], pending["approval_id"], True,
                    by="chat_acknowledgement", background=background,
                )
                self.store.log_event(
                    session.session_id, "pending_state_acknowledged",
                    {"kind": "approval", "text": normalized},
                )
                return "session", session
            pending = inputs[0]
            session = self.answer(
                pending["session_id"], pending["input_id"], "yes",
                by="chat_acknowledgement", background=background,
            )
            self.store.log_event(
                session.session_id, "pending_state_acknowledged",
                {"kind": pending.get("purpose"), "text": normalized},
            )
            return "session", session
        if normalized in {"continue", "proceed", "resume", "go ahead"}:
            paused = [goal for goal in self.goals.list() if goal.status == "paused"]
            if len(paused) == 1:
                self.resume_goal(paused[0].goal_id, background=background)
                goal = self.goals.get(paused[0].goal_id) or paused[0]
                self._sys_log("pending_state_acknowledged",
                    {"goal_id": goal.goal_id, "kind": "resume",
                     "text": normalized},
                )
                return "goal", goal
        waiting = len(approvals) + len(inputs)
        if not waiting:
            # "Does not identify exactly one" read as if the user had picked the
            # wrong one, when there was nothing to acknowledge at all.
            raise ValueError(
                f"nothing is waiting for your approval or answer, so "
                f"\"{normalized}\" had nothing to act on; send a concrete "
                "instruction to start new work"
            )
        raise ValueError(
            f"{waiting} items are waiting for your approval or answer, so "
            f"\"{normalized}\" is ambiguous; open the one you mean or add a "
            "concrete instruction"
        )

    @classmethod
    def is_terminal_acknowledgement(
        cls,
        text: str,
        *,
        attachments: Optional[list[str]] = None,
        artifact_id: Optional[str] = None,
    ) -> bool:
        """True when a response only accepts an already completed result.

        This is intentionally exact and conservative. A phrase such as
        ``accept, but fix the date`` must remain an actionable follow-up, while
        punctuation and harmless whitespace around ``accept`` should not
        convene another council.
        """
        if attachments or artifact_id:
            return False
        normalized = re.sub(
            r"[\s.!?,;:]+",
            " ",
            (text or "").strip().casefold(),
        ).strip()
        return normalized in cls._TERMINAL_ACKNOWLEDGEMENTS

    _CORRECTIVE_FOLLOWUP_RE = re.compile(
        r"\b(?:fix|fixed|change|update|modify|adjust|correct|repair|patch|"
        r"debug|broken|bug|wrong|mismatch|inconsistent|except|"
        r"does(?:n't| not)|did(?:n't| not)|is(?:n't| not)|are(?:n't| not)|"
        r"was(?:n't| not)|were(?:n't| not)|can(?:not|'t| not)|"
        r"won(?:'t| not)|fails?|issue|problem|add|remove|replace|prefer|"
        r"instead|should|supposed to|blurr(?:y|ed|iness)|too fast|too slow|"
        r"not agree)\b",
        re.IGNORECASE,
    )

    @staticmethod
    def _followup_artifact_records(session: Session) -> list[dict]:
        """Exact recorded artifacts eligible to anchor a corrective follow-up."""
        manifest = build_artifact_manifest(session)
        records = [
            item for item in manifest.get("artifacts", [])
            if item.get("state") in {"verified", "delivered"}
            and item.get("relative_path")
        ]
        records.sort(
            key=lambda item: (
                0 if item.get("delivered") else 1,
                str(item.get("relative_path") or "").casefold(),
            )
        )
        # A final-batch release can record both staging and delivered copies of
        # the same logical path. Bind repairs to the delivered copy (sorted
        # first) and count that path once when deciding whether selection is
        # ambiguous.
        unique: dict[str, dict] = {}
        for item in records:
            key = str(item.get("relative_path") or "").casefold()
            unique.setdefault(key, item)
        return list(unique.values())

    def _followup_revision_records(
        self,
        session: Session,
        directive: str,
        artifact_id: Optional[str],
        latest_contract: OutcomeContract,
        current_contract: OutcomeContract,
    ) -> tuple[bool, list[dict]]:
        """Recognize a correction and bind it to exact recorded artifact bytes.

        The latest sentence is not classified in a vacuum: defect/change
        language on a completed output is a revision even when it contains no
        words such as "code" or "HTML". Ambiguous multi-artifact repairs fail
        closed instead of expanding into a whole-folder council run.
        """
        records = self._followup_artifact_records(session)
        has_output_context = bool(
            records
            or session.required_files
            or session.release_verified_hashes
            or session.verified_output_hashes
        )
        prior_output_type = current_contract.task_type in {
            TaskType.code.value,
            TaskType.content.value,
            TaskType.design.value,
        }
        explicit_revision = (
            latest_contract.task_type in {
                TaskType.code.value,
                TaskType.content.value,
                TaskType.design.value,
            }
            or bool(self._CORRECTIVE_FOLLOWUP_RE.search(directive or ""))
        )
        corrective = bool(
            has_output_context and (prior_output_type or session.goal_release)
            and explicit_revision
        )
        if not corrective:
            return False, []

        if artifact_id:
            try:
                selected_path = resolve_artifact(session, artifact_id)
            except KeyError as exc:
                raise ValueError(
                    "the selected artifact is no longer available on this session"
                ) from exc
            selected = [
                item for item in records
                if Path(str(item.get("path") or "")).resolve()
                == selected_path.resolve()
            ]
            if not selected:
                raise ValueError(
                    "the selected artifact is not a verified or delivered output"
                )
            return True, selected

        lower = (directive or "").casefold()
        path_mentions = [
            item for item in records
            if "/" in str(item.get("relative_path") or "")
            and str(item.get("relative_path") or "").casefold() in lower
        ]
        if len(path_mentions) == 1:
            return True, path_mentions
        if len(path_mentions) > 1:
            names = ", ".join(
                str(item.get("relative_path")) for item in path_mentions
            )
            raise ValueError(
                "this correction names multiple artifacts; select one exact "
                f"artifact for a surgical repair: {names}"
            )
        name_mentions = [
            item for item in records
            if str(item.get("name") or "").casefold() in lower
        ]
        if len(name_mentions) == 1:
            return True, name_mentions
        if len(name_mentions) > 1:
            names = ", ".join(
                str(item.get("relative_path")) for item in name_mentions
            )
            raise ValueError(
                "that filename matches multiple artifacts; select the exact "
                f"artifact to repair: {names}"
            )
        if len(records) == 1:
            return True, records
        # Released apps commonly include one runnable artifact plus supporting
        # repository notes.  A defect report about "the app" should bind to
        # that sole implementation file instead of forcing the operator to
        # spell out index.html merely because README.md was also delivered.
        implementation = [
            item for item in records
            if str(item.get("kind") or "") in {"html", "code"}
        ]
        auxiliary_names = {
            "readme", "license", "licence", "changelog", "contributing",
            "authors", "notice",
        }
        auxiliary = [
            item for item in records
            if str(item.get("kind") or "") in {"markdown", "text"}
            and Path(str(item.get("name") or "")).stem.casefold()
            in auxiliary_names
        ]
        if (
            len(implementation) == 1
            and len(implementation) + len(auxiliary) == len(records)
        ):
            return True, implementation
        if not records:
            raise ValueError(
                "this looks like a correction, but the completed run has no "
                "recorded verified artifact to revise"
            )
        names = ", ".join(str(item.get("relative_path")) for item in records[:8])
        raise ValueError(
            "this correction could apply to multiple artifacts; name the exact "
            f"file in your response or select its artifact first: {names}"
        )

    def _followup_revision_context(
        self,
        session: Session,
        directive: str,
        artifact_id: Optional[str],
        latest_contract: OutcomeContract,
        current_contract: OutcomeContract,
    ) -> tuple[Session, bool, list[dict]]:
        """Find the nearest durable output in the conversation/goal lineage.

        A failed or answer-only follow-up has no artifacts of its own.  The
        next user correction must still revise the released bytes it was
        discussing, while remaining a child of the latest conversational turn.
        """
        candidates: list[Session] = []
        seen: set[str] = set()
        cursor: Optional[Session] = session
        while cursor is not None and cursor.session_id not in seen:
            candidates.append(cursor)
            seen.add(cursor.session_id)
            cursor = (
                self.manager.load(cursor.parent_session_id)
                if cursor.parent_session_id else None
            )

        goal = self.goals.get(session.goal_id) if session.goal_id else None
        if (
            goal
            and goal.release_session_id
            and goal.release_session_id not in seen
        ):
            released = self.manager.load(goal.release_session_id)
            if released is not None:
                candidates.append(released)

        output_context_seen = False
        for candidate in candidates:
            records = self._followup_artifact_records(candidate)
            output_context_seen = output_context_seen or bool(
                records
                or candidate.required_files
                or candidate.release_verified_hashes
                or candidate.verified_output_hashes
            )
            # Do not let an unsuccessful revision with only required-file
            # metadata shadow the actual verified release farther up-chain.
            if not records:
                continue
            if artifact_id and not any(
                item.get("artifact_id") == artifact_id for item in records
            ):
                continue
            try:
                source_contract = OutcomeContract.model_validate(
                    candidate.outcome_contract
                )
            except (TypeError, ValueError):
                source_contract = current_contract
            corrective, selected = self._followup_revision_records(
                candidate,
                directive,
                artifact_id,
                latest_contract,
                source_contract,
            )
            if corrective:
                return candidate, True, selected

        if artifact_id:
            raise ValueError(
                "the selected artifact is no longer available in this "
                "conversation"
            )
        if (
            output_context_seen
            and bool(self._CORRECTIVE_FOLLOWUP_RE.search(directive or ""))
        ):
            raise ValueError(
                "this looks like a correction, but the conversation has no "
                "recorded verified artifact to revise"
            )
        return session, False, []

    @staticmethod
    def _merged_followup_contract(
        current: OutcomeContract,
        latest: OutcomeContract,
        *,
        corrective: bool,
        targets: list[str],
    ) -> OutcomeContract:
        def merged_items(left: list[str], right: list[str]) -> list[str]:
            return list(dict.fromkeys(
                item for item in [*left, *right] if str(item).strip()
            ))

        amended_outcome = current.outcome
        if latest.outcome and latest.outcome != amended_outcome:
            amended_outcome = (
                f"{amended_outcome}\nLatest user amendment: {latest.outcome}"
            ).strip()
        deliverables = merged_items(current.deliverables, latest.deliverables)
        acceptance = merged_items(
            current.acceptance_criteria, latest.acceptance_criteria
        )
        if corrective:
            deliverables = list(dict.fromkeys([
                *targets,
                *deliverables,
            ]))
            acceptance = list(dict.fromkeys([
                f"Apply the requested correction to {name} and preserve all "
                "unrelated behavior."
                for name in targets
            ] + acceptance))
        return current.model_copy(update={
            "outcome": amended_outcome,
            "deliverables": deliverables,
            "acceptance_criteria": acceptance,
            "constraints": merged_items(current.constraints, latest.constraints),
            "exclusions": merged_items(current.exclusions, latest.exclusions),
            "established_root": (
                latest.established_root or current.established_root
            ),
            "delivery_root": latest.delivery_root or current.delivery_root,
            # A terse defect report must not downgrade a code/output contract
            # into an answer-only question.
            "task_type": (
                TaskType.code.value
                if corrective
                else latest.task_type
            ),
            "complexity": (
                Complexity.standard.value
                if corrective
                else latest.complexity
            ),
            "risk": current.risk if corrective else latest.risk,
            "execution_mode": "focused" if corrective else current.execution_mode,
            "execution_profile": (
                "focused" if corrective else current.execution_profile
            ),
            "budgets": (
                config.budgets_for(Complexity.standard)
                if corrective else current.budgets
            ),
            "has_attachments": (
                current.has_attachments or latest.has_attachments
            ),
            "rationale": (
                f"{current.rationale}; amended by a user follow-up"
                + (
                    "; exact-artifact corrective revision"
                    if corrective else ""
                )
            ).strip("; "),
        })

    def _continue_as_child(
        self,
        parent: Session,
        directive_turn: str,
        turn_text: str,
        attachments: list[str],
        contract: OutcomeContract,
        revision_records: list[dict],
        background: bool,
        revision_source: Optional[Session] = None,
    ) -> Session:
        """Open a clean child so released evidence remains immutable."""
        corrective = bool(revision_records)
        routing = {
            "policy_version": "followup-router.v1",
            "requested_profile": "focused",
            "selected_route": "focused",
            "recommended_profile": "focused",
            "reason": (
                "exact-artifact corrective follow-up"
                if corrective else
                "post-release conversational follow-up"
            ),
            "task_type": contract.task_type,
            "complexity": contract.complexity,
            "risk": contract.risk,
            "candidates": [],
            "alternatives": [],
        }
        child = self._open(
            directive_turn or "(see attached)",
            "followup",
            None,
            attachments=attachments,
            outcome_contract=contract.model_dump(),
            execution_profile="focused",
            routing_decision=routing,
            playbook_id=parent.playbook_id,
            parent_session_id=parent.session_id,
            approval_policy=parent.approval_policy,
        )
        history = list(parent.turns)
        if not history:
            history.append({"role": "user", "text": parent.task.text})
            if parent.final:
                history.append(
                    {"role": "council", "text": parent.final.answer}
                )
        child.turns = [*history, {"role": "user", "text": turn_text}]
        child.goal_id = parent.goal_id
        child.goal_epoch = parent.goal_epoch
        child.goal_milestone = None
        child.goal_release = False
        child.goal_background = False
        child.collaboration_mode = "tournament"
        child.delivery_mode = "immediate"
        child.work_package_id = ""
        child.work_package_owner = ""
        artifact_context = (
            revision_source if corrective and revision_source else parent
        )
        child.workspace_root = artifact_context.workspace_root
        child.established_root = artifact_context.established_root
        child.delivery_root = artifact_context.delivery_root
        child.established_asked = artifact_context.established_asked
        child.acceptance_commands = list(artifact_context.acceptance_commands)
        if corrective:
            targets: list[str] = []
            base_hashes: dict[str, str] = {}
            source_spaces: dict[str, str] = {}
            for record in revision_records:
                name = str(record.get("relative_path") or "").replace("\\", "/")
                if not name or name in targets:
                    continue
                targets.append(name)
                base_hashes[name] = str(
                    record.get("sha256") or record.get("hash") or ""
                )
                source_spaces[name] = str(record.get("space") or "")
            child.required_files = targets
            child.revision_targets = targets
            child.revision_base_hashes = base_hashes
            child.revision_source_spaces = source_spaces
            child.runtime_dependencies = []
            child.dependency_hashes = {}
            child.assembly_mode = ""
            child.assembly_template = ""
            child.assembly_result = {}
        self.store.log_event(
            parent.session_id,
            "followup_child_created",
            {
                "child_session_id": child.session_id,
                "corrective": corrective,
                "targets": list(child.revision_targets),
            },
        )
        self.store.log_event(
            child.session_id,
            "conversation_continued",
            {
                "parent_session_id": parent.session_id,
                "turn": len(child.turns),
                "corrective": corrective,
                "targets": list(child.revision_targets),
            },
        )
        self.store.save_session(child)
        return self._run_owned(
            child, self._run_full, background=background
        )

    def continue_session(self, session_id: str, text: str, background: bool = True,
                         attachments: Optional[list[str]] = None,
                         artifact_id: Optional[str] = None) -> Session:
        """Continue the conversation: the human responds to the council's
        conclusion and the council deliberates AGAIN with the full thread as
        context without starting over. Actionable responses run in a focused
        child so the settled session remains immutable.
        Responses are multi-modal like the original task: document/PDF text is
        folded into the turn, and image attachments join session.attachments so
        vision-capable agents see them on every subsequent call."""
        if not (text or "").strip() and not attachments:
            raise ValueError("response text or an attachment required")
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(f"session {session_id} not found")
        if session.status != SessionStatus.done:
            raise ValueError(f"cannot continue a session in status '{session.status.value}'")
        if self.is_terminal_acknowledgement(
            text,
            attachments=attachments,
            artifact_id=artifact_id,
        ):
            # A completed result has nothing left to approve. Record the human
            # signal for the audit trail, but do not mutate the conversation,
            # reopen the contract, or inherit the prior execution strategy.
            self.store.log_event(
                session_id,
                "result_acknowledged",
                {"intent": "accept_completed_result"},
            )
            return session
        self._ensure_adapters(session)
        # seed turn-one history for sessions created before the conversation feature
        if not session.turns:
            session.turns.append({"role": "user", "text": session.task.text})
            if session.final:
                session.turns.append({"role": "council", "text": session.final.answer})
        directive_turn = (text or "").strip() or "(see attached)"
        turn_text = directive_turn + attachment_context(
            self.uploads, attachments or []
        )
        # A follow-up is an explicit human amendment to the definition of done.
        # Preserve the original contract for auditability while folding the new
        # outcome, checks, and boundaries into what every remaining seat sees.
        latest_contract = self._outcome_contract(
            directive_turn, has_attachments=bool(attachments)
        )
        try:
            current_contract = OutcomeContract.model_validate(
                session.outcome_contract
            )
        except (TypeError, ValueError):
            current_contract = self._outcome_contract(session.task.text)

        revision_source, corrective, revision_records = (
            self._followup_revision_context(
                session,
                directive_turn,
                artifact_id,
                latest_contract,
                current_contract,
            )
        )
        targets = [
            str(item.get("relative_path") or "").replace("\\", "/")
            for item in revision_records
            if item.get("relative_path")
        ]
        amended_contract = self._merged_followup_contract(
            current_contract,
            latest_contract,
            corrective=corrective,
            targets=targets,
        )
        # A completed result is immutable audit evidence. Every actionable
        # response continues in a focused child: cancelling or failing that
        # follow-up can never erase the result it was responding to, and a
        # question cannot accidentally inherit a prior Best-of-all fan-out.
        return self._continue_as_child(
            session,
            directive_turn,
            turn_text,
            list(attachments or []),
            amended_contract,
            revision_records,
            background,
            revision_source=revision_source,
        )
