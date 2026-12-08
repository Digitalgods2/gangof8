"""Planned builds, part 1: turning a goal into packages that each have one owner, and
starting every package whose inputs are ready."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from . import assembly, cancellation, classifier, config, goals, skills
from .cancellation import SessionCancelled
from .models import (
    ApprovalPolicy, BuildRecipe, Goal, GoalMilestone, MaterializationMode, MaterializationPlan,
    Role, utcnow,
)
from .paths import extract_delivery_target, extract_established_root
from .registry import AgentCallStopped, AgentError
from .workbench import execution_text


class GoalPlanning:
    def _goal_staging_path(
        self, goal_id: str, established_root: Optional[str],
    ) -> Path:
        """Choose a stage that cannot recurse into its established source."""
        local = (
            self._data_dir / "goal-workspaces" / goal_id / "stage"
        ).resolve()
        if not established_root:
            return local
        source = Path(established_root).resolve()
        if local != source and source not in local.parents:
            return local
        external = (
            config.GOAL_WORKSPACE_ROOT / goal_id / "stage"
        ).resolve()
        if external == source or source in external.parents:
            raise ValueError(
                "goal staging workspace must be outside the established project; "
                "set GANGOF8_GOAL_WORKSPACE_ROOT to a neutral folder"
            )
        return external

    # ---- Goals (/goal): long-horizon objectives, milestone by milestone -------

    def create_goal(
        self, text: str, background: bool = False,
        participation_mode: Optional[str] = None,
        outcome_contract: Optional[dict] = None,
        execution_profile: str = "build_team",
        playbook_id: Optional[str] = None,
        parent_goal_id: Optional[str] = None,
        routing_decision: Optional[dict] = None,
        approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual,
    ) -> Goal:
        """Open a goal: the architect decomposes it into milestone-sized
        deliverables, repairing a rejected contract when necessary, then the
        ready package wave runs as normal sessions. With
        background=True the planning + first milestone run on a worker and the
        caller polls GET /goals/{id}."""
        raw = (text or "").strip()
        if raw.lower().startswith("/goal"):
            raw = raw[5:].strip()
        if not raw:
            raise ValueError("goal text is empty")
        profile = self._execution_profile(execution_profile)
        contract = self._outcome_contract(raw, outcome_contract)
        routing = routing_decision or self._routing_decision(
            raw, contract, "build_team", has_attachments=False,
            require_eligible=False,
        )
        contract = contract.model_copy(
            update={
                "execution_profile": profile,
                "execution_mode": "build_team",
                "auto_routed": profile == "auto",
            }
        )
        established = contract.established_root or extract_established_root(raw)
        delivery = contract.delivery_root or extract_delivery_target(raw)
        active = self.workspaces.active()
        if not established and active:
            established = active.root
        mode = participation_mode or self.settings.participation_mode
        if mode not in {"focused", "adaptive", "full_council"}:
            raise ValueError(
                "participation_mode must be focused, adaptive, or full_council"
            )
        goal = Goal(
            text=raw,
            outcome_contract=contract.model_dump(),
            execution_profile=profile,
            approval_policy=ApprovalPolicy(approval_policy),
            routing_decision=routing,
            playbook_id=playbook_id,
            parent_goal_id=parent_goal_id,
            collaboration_mode="build_team",
            delivery_mode="final_batch",
            background=background,
            build_roster=self._default_build_roster(),
            resource_roster=self._effective_resource_roster(),
            participation_mode=mode,
            established_root=established,
            delivery_root=delivery,
        )
        goal.staging_root = str(self._goal_staging_path(
            goal.goal_id, established,
        ))
        self.goals.save(goal)
        self._sys_log("goal_created",
                             {"goal_id": goal.goal_id, "chars": len(raw),
                              "profile": profile, "route": "build_team",
                              "playbook_id": playbook_id})
        if background:
            self._pool.submit(self._plan_and_start_safely, goal.goal_id)
            return goal
        return self._plan_and_start(goal.goal_id)

    def clone_goal(
        self, goal_id: str, *, run: bool = False, background: bool = True
    ) -> dict:
        """Copy a goal's durable intent into a fresh, independently planned run."""
        goal = self.goals.get(goal_id)
        if goal is None:
            raise KeyError(goal_id)
        template = {
            "text": goal.text,
            "execution_profile": goal.execution_profile,
            "outcome_contract": goal.outcome_contract,
            "participation_mode": goal.participation_mode,
            "source_goal_id": goal_id,
        }
        if not run:
            return {"template": template}
        cloned = self.create_goal(
            goal.text,
            background=background,
            participation_mode=goal.participation_mode,
            outcome_contract=goal.outcome_contract,
            execution_profile=goal.execution_profile,
            playbook_id=goal.playbook_id,
            parent_goal_id=goal_id,
            routing_decision=goal.routing_decision,
        )
        payload = self.get_goal(cloned.goal_id) or cloned.model_dump()
        payload["kind"] = "goal"
        return payload

    def _plan_and_start_safely(self, goal_id: str) -> None:
        """Worker guard — a goal must never die silently in a thread."""
        try:
            self._plan_and_start(goal_id)
        except Exception as e:  # noqa: BLE001 — last-resort containment
            self._sys_log("goal_error", {"goal_id": goal_id, "detail": str(e)})
            goal = self.goals.claim_worker_lease(goal_id, {"planning"})
            if goal is not None:
                goal.status = "failed"
                goal.last_error = str(e)[:300]
                self.goals.save_owned(goal, goal.worker_lease)
                self.goals.release_worker_lease(goal.goal_id, goal.worker_lease)

    def _goal_planner(self) -> tuple[Optional[str], Role]:
        """The seat that authors the plan: architect › summarizer › lead —
        first one that maps to a registered adapter."""
        for role in (Role.architect, Role.summarizer, Role.lead):
            agent = self.role_agents.get(role)
            if agent and agent in self.registry.names():
                return agent, role
        return None, Role.architect

    def _obvious_single_artifact_plan(
        self, goal: Goal, goal_contract_text: str,
    ) -> tuple[list[GoalMilestone], str]:
        """Skip the planning model when intake already proves one file exists.

        Only an explicit, safe relative filename from the deterministic outcome
        contract qualifies. Descriptions such as "a polished report" are not
        guessed into paths, and multiple named files still require a dependency
        plan. One named artifact has no package graph to discover: its complete
        authorship and materialization belong to one accountable owner.
        """
        raw = list((goal.outcome_contract or {}).get("deliverables") or [])
        if len(raw) != 1:
            return [], ""
        name = str(raw[0] or "").strip().strip("`\"'").replace("\\", "/")
        supported = {
            ".7z", ".c", ".cc", ".cpp", ".cs", ".css", ".csv",
            ".docx", ".gif", ".go", ".h", ".hpp", ".html", ".htm",
            ".java", ".jpeg", ".jpg", ".js", ".json", ".jsx", ".md",
            ".mjs", ".mp3", ".mp4", ".pdf", ".php", ".png", ".pptx",
            ".py", ".rb", ".rs", ".rst", ".svelte", ".svg", ".swift",
            ".tar", ".ts", ".tsv", ".tsx", ".txt", ".vue", ".webp",
            ".xlsx", ".xml", ".yaml", ".yml", ".zip",
        }
        # Intake intentionally uses a human-readable fallback when the user
        # names a format but not a filename ("create a PDF" becomes "The
        # requested polished content artifact").  Treating that description as
        # if no artifact were known sent an obvious one-file job to an LLM
        # planner, which then split 100 recipes into four research packages and
        # an integrator.  The format is already deterministic; give it one safe
        # canonical path and skip the planning call altogether.
        if Path(name).suffix.lower() not in supported:
            inferred = classifier.classify(goal.text, self.role_agents)
            formats = list(dict.fromkeys(
                f".{str(fmt).strip().lower().lstrip('.')}"
                for fmt in inferred.deliverable_formats
                if f".{str(fmt).strip().lower().lstrip('.')}" in supported
            ))
            if inferred.produces_output and len(formats) == 1:
                name = f"deliverable{formats[0]}"
        if (not name or name.startswith(("/", "//"))
                or re.match(r"^[A-Za-z]:", name)
                or any(part in {"", ".", ".."} for part in name.split("/"))):
            return [], ""
        if Path(name).suffix.lower() not in supported:
            return [], ""
        roster = list(dict.fromkeys(goal.build_roster or self.panel))
        preferred = self.role_agents.get(Role.code_generator)
        owner = preferred if preferred in roster else ""
        if not owner:
            owner = next(
                (seat for seat in self._frontier_seats() if seat in roster),
                roster[0] if roster else "",
            )
        package = GoalMilestone(
            index=0,
            title=f"Create {Path(name).name}",
            task_text=goal_contract_text,
            package_id="wp_1",
            owner=owner,
            contract_declared=True,
            requires_delivery=True,
            required_files=[name],
            release_files=[name],
            release_declared=True,
        )
        normalized, errors = self._normalize_work_packages(
            [package], goal_contract_text, roster=roster,
        )
        if errors:
            return [], ""
        return normalized, (
            "deterministic one-artifact plan: intake identifies one safe "
            "release file, so no planning model call was necessary"
        )

    @staticmethod
    def _portfolio_review_request(text: str) -> bool:
        low = (text or "").casefold()
        scope = any(marker in low for marker in (
            "each top-level", "every top-level", "each subfolder",
            "every subfolder", "each app", "every app",
        ))
        analysis = any(marker in low for marker in (
            "evaluate", "review", "assess", "audit", "inspect", "rank",
        ))
        return scope and analysis

    def _portfolio_review_plan(
        self, goal: Goal, goal_contract_text: str,
    ) -> tuple[list[GoalMilestone], str]:
        """Build bounded evidence dossiers before one owner writes a report.

        One output file does not imply one unit of work when the source contains
        dozens of independent apps.  Research packages own disjoint folders and
        emit internal dossiers; a single final owner still controls every byte
        of the user-facing report, so this adds evidence parallelism without
        introducing document-authorship seams.
        """
        if not self._portfolio_review_request(goal.text):
            return [], ""
        raw_deliverables = list(
            (goal.outcome_contract or {}).get("deliverables") or []
        )
        if len(raw_deliverables) != 1 or not goal.established_root:
            return [], ""
        release_name = str(raw_deliverables[0] or "").strip().strip(
            "`\"'"
        ).replace("\\", "/")
        if (
            Path(release_name).suffix.casefold()
            not in {".txt", ".md", ".rst", ".csv"}
            or Path(release_name).name != release_name
        ):
            return [], ""
        root = Path(goal.established_root)
        try:
            app_names = sorted(
                (
                    path.name for path in root.iterdir()
                    if path.is_dir() and not path.is_symlink()
                    and not skills.is_ignored_path((path.name,))
                ),
                key=str.casefold,
            )
        except OSError:
            return [], ""
        if len(app_names) < 4:
            return [], ""

        roster = list(dict.fromkeys(goal.build_roster or self.panel))
        if not roster:
            return [], ""
        max_research = max(1, config.GOAL_MAX_MILESTONES - 1)
        research_count = min(max_research, max(2, (len(app_names) + 4) // 5))
        group_size = (len(app_names) + research_count - 1) // research_count
        groups = [
            app_names[offset:offset + group_size]
            for offset in range(0, len(app_names), group_size)
        ]
        final_owner = next(
            (
                self.role_agents.get(role)
                for role in (Role.summarizer, Role.lead)
                if self.role_agents.get(role) in roster
            ),
            None,
        ) or next(
            (seat for seat in self._frontier_seats() if seat in roster),
            roster[0],
        )
        packages: list[GoalMilestone] = []
        research_outputs: list[str] = []
        # The acceptance gate reads the labels back from these instructions, so a
        # security review is never refused for lacking a MARKET field.
        commercial = bool(re.search(
            r"\b(?:market|moneti[sz]|commercial|revenue|business|opportunit)",
            goal.text.casefold(),
        ))
        fields = (
            "APP, PURPOSE, STACK, DEPENDENCIES, RUN, AUDIENCE, COMPLETENESS, "
            "IMPLEMENTED, EVIDENCE, MARKET, DIFFERENTIATION, MONETIZATION, "
            "DEVELOPMENT DISTANCE, LEVERAGE, VERDICT, NEXT STEPS"
        ) if commercial else "APP, PURPOSE, FINDINGS, EVIDENCE, VERDICT"
        record_rules = (
            "RUN must contain an exact command when the files establish one, "
            "otherwise 'not established by reviewed files'. "
        ) if commercial else (
            f"FINDINGS must answer what was asked: {goal.text.strip()[:2000]}\n"
        )
        for index, names in enumerate(groups):
            output = f".gangof8-research/portfolio-{index + 1:02d}.md"
            research_outputs.append(output)
            quoted = ", ".join(names)
            packages.append(GoalMilestone(
                index=index,
                package_id=f"portfolio_research_{index + 1:02d}",
                title=f"Evidence dossier {index + 1}: {names[0]} through {names[-1]}",
                owner=roster[index % len(roster)],
                task_text=(
                    "Perform a read-only source review of exactly these top-level "
                    f"folders: {quoted}. Inspect each folder's README, manifests, "
                    "entry points, configuration, and enough implementation to "
                    "ground every claim. Do not infer from folder names and do not "
                    "reuse an earlier report as evidence. For every assigned folder "
                    "emit one complete record with these literal labels: "
                    f"{fields}. If it is empty or not an app, say that explicitly "
                    f"and still emit every label. {record_rules}"
                    "EVIDENCE must name concrete relative paths. "
                    f"Write only the evidence dossier to {output}."
                ),
                contract_declared=True,
                requires_delivery=True,
                required_files=[output],
                release_files=[],
                release_declared=True,
                interface_contract=(
                    "portfolio-folders:" + json.dumps(names, ensure_ascii=False)
                ),
            ))
        all_names = ", ".join(app_names)
        packages.append(GoalMilestone(
            index=len(packages),
            package_id="portfolio_report",
            title=f"Assemble complete {release_name}",
            owner=final_owner,
            depends_on=list(range(len(packages))),
            dependencies=list(research_outputs),
            task_text=(
                f"Author the complete user-facing {release_name} from the accepted "
                "evidence dossiers. Cover exactly these top-level folders: "
                f"{all_names}. Do not substitute prior-pass claims or abbreviate "
                "later entries. "
                + ("Include the requested ranked executive summary "
                   "and Top Opportunities section. " if commercial else "")
                + "Every folder section must contain "
                f"the literal labels {fields}; use APP: <exact folder name>. "
                "Preserve explicit uncertainty from the dossiers and give exact "
                "run commands only when evidenced. One accountable owner writes "
                "the entire report end to end."
            ),
            contract_declared=True,
            requires_delivery=True,
            required_files=[release_name],
            release_files=[release_name],
            release_declared=True,
            interface_contract=(
                "portfolio-folders:" + json.dumps(app_names, ensure_ascii=False)
            ),
        ))
        normalized, errors = self._normalize_work_packages(
            packages, goal_contract_text, roster=roster,
        )
        if errors:
            return [], ""
        return normalized, (
            f"deterministic portfolio plan: {len(app_names)} top-level folders "
            f"split into {len(groups)} evidence dossiers and one report owner"
        )

    _READ_ONLY_STAGE_SUFFIXES = {
        ".bat", ".c", ".cc", ".cfg", ".cmd", ".cpp", ".cs", ".css",
        ".csv", ".env.example", ".go", ".h", ".hpp", ".htm", ".html",
        ".ini", ".java", ".js", ".json", ".jsx", ".kt", ".kts", ".md",
        ".mjs", ".php", ".ps1", ".py", ".rb", ".rs", ".rst", ".scss",
        ".sh", ".sql", ".svelte", ".swift", ".toml", ".ts", ".tsx",
        ".txt", ".vue", ".xml", ".yaml", ".yml",
    }

    _READ_ONLY_STAGE_NAMES = {
        "dockerfile", "license", "makefile", "procfile", "readme",
    }

    @classmethod
    def _read_only_goal_source(cls, goal: Goal, path: Path) -> bool:
        contract = goal.outcome_contract or {}
        policy_text = " ".join([
            goal.text,
            *(str(item) for item in contract.get("constraints") or []),
            *(str(item) for item in contract.get("exclusions") or []),
        ]).casefold()
        read_only = (
            "read-only" in policy_text
            or "read only" in policy_text
            or "don't modify" in policy_text
            or "do not modify" in policy_text
        )
        if not read_only:
            return True
        try:
            if path.stat().st_size > 2_000_000:
                return False
        except OSError:
            return False
        name = path.name.casefold()
        return (
            path.suffix.casefold() in cls._READ_ONLY_STAGE_SUFFIXES
            or name in cls._READ_ONLY_STAGE_NAMES
            or name.startswith(("readme.", "license."))
        )

    def _seed_goal_stage(self, goal: Goal) -> None:
        """Create the private overlay used by every package in this goal.

        Existing source is copied once, excluding generated/vendor trees that
        dominate startup time.  The user's project remains read-only until the
        final batch action is approved.
        """
        stage = Path(goal.staging_root).resolve()
        stage.mkdir(parents=True, exist_ok=True)
        if any(stage.iterdir()) or not goal.established_root:
            return
        source = Path(goal.established_root).resolve()
        if not source.is_dir():
            return
        if stage == source or source in stage.parents:
            raise ValueError("goal staging workspace must be outside the established project")
        copied = 0
        for current, directory_names, file_names in os.walk(source):
            current_path = Path(current)
            try:
                current_rel = current_path.relative_to(source)
            except ValueError:
                continue
            directory_names[:] = [
                name for name in directory_names
                if not skills.is_ignored_path((*current_rel.parts, name))
            ]
            for name in file_names:
                rel = current_rel / name
                if skills.is_ignored_path(rel.parts):
                    continue
                path = current_path / name
                if path.is_symlink() or not path.is_file():
                    continue
                if not self._read_only_goal_source(goal, path):
                    continue
                target = stage / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(path, target)
                    copied += 1
                except OSError:
                    continue
        self._sys_log("goal_stage_seeded",
                             {"goal_id": goal.goal_id, "files": copied, "root": str(stage)})

    # Extensions that carry CONTENT rather than behaviour. A research package
    # may only produce these: the moment a package emits code or markup it is
    # authoring part of the artifact, and the single-author rule applies again.
    _RESEARCH_SUFFIXES = (".json", ".md", ".markdown", ".yaml", ".yml",
                          ".csv", ".tsv", ".txt", ".rst")

    _DERIVED_SUFFIXES = {
        ".7z", ".docx", ".gif", ".gz", ".ico", ".jpeg", ".jpg",
        ".mp3", ".mp4", ".pdf", ".png", ".pptx", ".tar", ".webp",
        ".xlsx", ".zip",
    }

    @classmethod
    def _materialization_plan(
        cls, package: GoalMilestone, outcome_contract: Optional[dict] = None,
    ) -> MaterializationPlan:
        """Turn a planner file list into an executable output contract."""
        required = [name.replace("\\", "/") for name in package.required_files]
        dependencies = [name.replace("\\", "/") for name in package.dependencies]
        released = [name.replace("\\", "/") for name in package.release_files]
        assertions = list((outcome_contract or {}).get("acceptance_criteria") or [])
        derived = [name for name in required
                   if Path(name).suffix.lower() in cls._DERIVED_SUFFIXES]
        if derived:
            safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", package.package_id or "output")
            producing_files = [name for name in required if name not in derived]
            runner = next(
                (name for name in producing_files
                 if (Path(name).suffix.lower() in {".py", ".js", ".mjs"}
                     and " " not in name)),
                "",
            )
            if not runner:
                runner = f"_gangof8/build_{safe_id}.py"
                producing_files.append(runner)
            command = (
                f"node {runner}" if Path(runner).suffix.lower() in {".js", ".mjs"}
                else f"python {runner}"
            )
            validators = list(dict.fromkeys(
                f"format:{Path(name).suffix.lower().lstrip('.')}" for name in derived
            ))
            return MaterializationPlan(
                mode=MaterializationMode.build,
                authoritative_inputs=dependencies,
                producing_files=producing_files,
                release_files=released,
                validator_ids=validators,
                contract_assertions=assertions,
                build=BuildRecipe(
                    command=command,
                    inputs=[*dependencies, *producing_files],
                    outputs=derived,
                    validator_ids=validators,
                ),
            )
        mode = MaterializationMode.text
        if package.assembly_mode:
            mode = MaterializationMode.transform
        elif set(required) & set(dependencies):
            mode = MaterializationMode.revision
        return MaterializationPlan(
            mode=mode,
            authoritative_inputs=dependencies,
            producing_files=(required if mode != MaterializationMode.transform else []),
            release_files=released,
            contract_assertions=assertions,
        )

    @staticmethod
    def _is_research_package(package, release_paths: set) -> bool:
        """True when a package only GATHERS content for another package.

        The single-artifact cap exists because splitting authorship of one file
        across owners produced seam defects on every boundary. Gathering the
        content that file will contain is a different activity: two seats
        researching different recipes share no interface, so there is nothing
        for them to disagree about.

        Deliberately structural. A package qualifies only if every output is a
        data file and none of them reaches the user -- so "the CSS half of
        index.html", the case the rule was written for, can never qualify.
        """
        outs = [str(n).replace("\\", "/") for n in (package.required_files or [])]
        if not outs:
            return False
        if any(o in release_paths for o in outs):
            return False
        if package.release_files:
            return False
        return all(
            o.lower().endswith(GoalPlanning._RESEARCH_SUFFIXES) for o in outs)

    def _normalize_work_packages(
        self, milestones: list[GoalMilestone], goal_text: str = "",
        roster: Optional[list[str]] = None,
    ) -> tuple[list[GoalMilestone], list[str]]:
        """Assign owners and normalize hard versus contract dependency edges.

        ``depends_on`` is deliberately conservative: it blocks scheduling until
        verified bytes exist. ``contract_depends_on`` gives an owner the upstream
        interface immediately and never blocks its start.
        """
        seats = list(dict.fromkeys(s for s in (roster if roster is not None else self.panel) if s))
        errors: list[str] = []
        planner_named_owners = any(m.owner for m in milestones)
        for i, package in enumerate(milestones):
            package.index = i
            package.package_id = package.package_id or f"wp_{i + 1}"
            if not package.owner or (seats and package.owner not in seats):
                package.owner = seats[i % len(seats)] if seats else ""
            package.depends_on = list(dict.fromkeys(
                d for d in package.depends_on if 0 <= d < len(milestones) and d != i
            ))
            package.contract_depends_on = list(dict.fromkeys(
                d for d in package.contract_depends_on
                if (0 <= d < len(milestones) and d != i and d not in package.depends_on)
            ))
            # Older/mock planners did not know AFTER. Preserve their historical
            # sequential meaning while new package plans opt into parallelism.
            if not planner_named_owners and i > 0 and not package.depends_on:
                package.depends_on = [i - 1]

            package.assembly_mode, package.assembly_template = self._assembly_contract(package)

        # Frontier seats are valuable because they implement, not because they
        # can return later as judges. Repair a weak planner assignment by moving
        # each enabled frontier seat onto a source-producing package. Swap its
        # prior non-code owner assignment when possible so roster coverage stays
        # broad; prefer the release/integration package for the first frontier.
        code_suffixes = {
            ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx",
            ".jsx", ".py", ".go", ".rs", ".java", ".c", ".cc", ".cpp",
            ".h", ".hpp", ".cs", ".rb", ".php", ".vue", ".svelte", ".swift",
        }
        runtime_interface_suffixes = {
            ".html", ".htm", ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx",
            ".jsx", ".vue", ".svelte",
        }

        # Prose-only parallel contracts are unsafe for coupled runtime files.
        # The provider may choose different method names, clock units, DOM hooks,
        # or coordinate semantics while still satisfying the same vague prose.
        # Promote those edges to hard artifact dependencies and put the actual
        # accepted files in the consumer's runtime context. CONTRACTS remains a
        # non-blocking option for genuinely descriptive/non-runtime work.
        for consumer in milestones:
            consumer_is_runtime = any(
                Path(name).suffix.lower() in runtime_interface_suffixes
                for name in consumer.required_files
            )
            if not consumer_is_runtime:
                continue
            promoted: list[int] = []
            for dependency_index in consumer.contract_depends_on:
                provider = milestones[dependency_index]
                provider_is_runtime = any(
                    Path(name).suffix.lower() in runtime_interface_suffixes
                    for name in provider.required_files
                )
                if not provider_is_runtime:
                    continue
                if dependency_index not in consumer.depends_on:
                    consumer.depends_on.append(dependency_index)
                for output in provider.required_files:
                    if output not in consumer.dependencies:
                        consumer.dependencies.append(output)
                promoted.append(dependency_index)
            if promoted:
                consumer.contract_depends_on = [
                    dependency_index
                    for dependency_index in consumer.contract_depends_on
                    if dependency_index not in promoted
                ]

        code_indices = [
            i for i, package in enumerate(milestones)
            if (not package.assembly_mode
                and any(Path(name).suffix.lower() in code_suffixes
                        for name in package.required_files))
        ]
        frontier = [seat for seat in self._frontier_seats() if seat in seats]
        targets = sorted(
            code_indices,
            key=lambda i: (not bool(milestones[i].release_files), i),
        )

        # A configured CODE GENERATOR must actually own the primary source
        # package. Previously the setting only controlled on-demand specialist
        # calls; the architect's OWNER survived normalization, so a one-file
        # build could be assigned to Claude even when Codex was the selected
        # coder. Prefer the release/integration package, and swap the displaced
        # owner onto the coder's former package when possible to preserve the
        # planner's team coverage. If that seat is absent from the goal roster,
        # retain the existing frontier fallback behavior.
        preferred_coder = self.role_agents.get(Role.code_generator)
        if targets and preferred_coder in seats:
            primary_i = targets[0]
            if milestones[primary_i].owner != preferred_coder:
                displaced = milestones[primary_i].owner
                old_i = next(
                    (i for i, package in enumerate(milestones)
                     if i != primary_i and package.owner == preferred_coder),
                    None,
                )
                milestones[primary_i].owner = preferred_coder
                if old_i is not None and displaced:
                    milestones[old_i].owner = displaced

        for seat in frontier:
            if any(milestones[i].owner == seat for i in code_indices):
                continue
            target_i = next(
                (i for i in targets
                 if milestones[i].owner not in frontier),
                None,
            )
            if target_i is None:
                continue
            displaced = milestones[target_i].owner
            old_i = next(
                (i for i, package in enumerate(milestones)
                 if package.owner == seat and i not in code_indices),
                None,
            )
            milestones[target_i].owner = seat
            if old_i is not None and displaced:
                milestones[old_i].owner = displaced

        # Right-sizing (ARCHITECTURE-REVIEW.md, Phase 1): the deliverable's
        # structure caps the team; the roster never shapes the plan. The old
        # rule here did the opposite — it REJECTED plans that failed to give
        # "every enabled AI a model-authored package", which is how one HTML
        # file became 9 staged files across 8 owners, and every defect in two
        # days of forensics lived on a seam between those owners. A seat left
        # unassigned costs nothing; an unnecessary package costs seams.
        release_paths = {
            name.replace("\\", "/")
            for package in milestones for name in package.release_files
        }
        # Only FILE-AUTHORING packages create seams on the artifact; a prose
        # step with no outputs (a decision, a policy recommendation) is a
        # legitimate separate package even in a single-artifact goal.
        # GANGOF8_GOAL_FULL_ROSTER=1 is an explicit operator choice of team
        # mode and bypasses the cap.
        # A RESEARCH package gathers content the author embeds; it authors no
        # part of the artifact, so it is not a seam on it. Recognised
        # structurally rather than by a label the planner could simply assert:
        # data-only outputs, and nothing it produces is released.
        file_packages = [
            package for package in milestones
            if package.required_files
            and not self._is_research_package(package, release_paths)
        ]
        research_packages = [
            package for package in milestones
            if self._is_research_package(package, release_paths)
        ]
        if (not config.GOAL_FULL_ROSTER
                and len(release_paths) == 1 and len(file_packages) > 1):
            errors.append(
                "right-sizing violation: the deliverable is one artifact "
                f"({next(iter(release_paths))}) but the plan splits its "
                f"authorship across {len(file_packages)} file-producing "
                "packages. A single-artifact deliverable is EXACTLY ONE "
                "file-authoring package whose owner writes the complete file "
                "— no template package, no staged fragments, no assembly step"
            )
        portfolio_review = self._portfolio_review_request(goal_text)
        if (not config.GOAL_FULL_ROSTER
                and len(release_paths) == 1 and len(research_packages) > 1):
            if not portfolio_review:
                errors.append(
                "right-sizing violation: a single-artifact build may have at "
                "most one independently checkpointed research package, but "
                f"the plan created {len(research_packages)}. Do not divide a "
                "document into arbitrary content ranges merely to occupy more "
                "models; keep research with the accountable author unless one "
                "reusable source corpus genuinely needs its own package"
                )

        providers: dict[str, int] = {}
        for i, package in enumerate(milestones):
            for needed in package.dependencies:
                if needed in providers and providers[needed] not in package.depends_on:
                    package.depends_on.append(providers[needed])
            for output in package.required_files:
                if output in providers:
                    previous = providers[output]
                    if previous not in package.depends_on:
                        package.depends_on.append(previous)
                providers[output] = i

        # A physical file requirement always wins over a contract-only hint.
        # Keeping the same edge in both lists would make the API/UI claim it is
        # non-blocking even though the scheduler correctly waits for the file.
        for package in milestones:
            package.contract_depends_on = [
                d for d in package.contract_depends_on if d not in package.depends_on
            ]
            invalid_release = [name for name in package.release_files
                               if name not in package.required_files]
            if invalid_release:
                errors.append(
                    f"{package.package_id} RELEASE is not owned by OUTPUTS: "
                    + ", ".join(invalid_release)
                )
            if package.assembly_mode:
                if package.assembly_mode != assembly.HTML_INLINE:
                    errors.append(
                        f"{package.package_id} has unsupported ASSEMBLY mode: "
                        f"{package.assembly_mode}"
                    )
                    continue
                html_outputs = [
                    name for name in package.required_files
                    if Path(name).suffix.lower() in {".html", ".htm"}
                ]
                if len(package.required_files) != 1 or len(html_outputs) != 1:
                    errors.append(
                        f"{package.package_id} HTML_INLINE assembly must own exactly one HTML output"
                    )
                if not package.dependencies:
                    errors.append(
                        f"{package.package_id} HTML_INLINE assembly declares no staged sources"
                    )
                if (package.assembly_template != assembly.OWNER_TEMPLATE
                        and package.assembly_template not in package.dependencies):
                    errors.append(
                        f"{package.package_id} TEMPLATE must be OWNER or one of REQUIRES"
                    )
                inline_sources = [
                    name for name in package.dependencies
                    if name != package.assembly_template
                ]
                unsupported = [
                    name for name in inline_sources
                    if Path(name).suffix.lower() not in {".css", ".js"}
                ]
                if unsupported:
                    errors.append(
                        f"{package.package_id} HTML_INLINE has unsupported source files: "
                        + ", ".join(unsupported)
                    )
            elif package.assembly_template:
                errors.append(
                    f"{package.package_id} declares TEMPLATE without an ASSEMBLY mode"
                )

        # Concatenation cannot be the only integration stage for a broad runtime
        # graph. Require a real, non-assembly QA/integration owner after multiple
        # producers; that owner receives their accepted bytes via the hard edges
        # normalized above. This catches the old graph where seven incompatible
        # implementations flowed straight into a zero-call HTML assembler.
        integration_markers = ("integration", "integrate", "acceptance", "qa", "quality", "verify")
        for release in milestones:
            if self._assembly_contract(release)[0] != assembly.HTML_INLINE:
                continue
            runtime_upstream = [
                dependency_index for dependency_index in release.depends_on
                if any(
                    Path(name).suffix.lower() in runtime_interface_suffixes
                    for name in milestones[dependency_index].required_files
                )
            ]
            if len(runtime_upstream) < 2:
                continue
            integrators = []
            for dependency_index in runtime_upstream:
                candidate = milestones[dependency_index]
                label = f"{candidate.title} {candidate.task_text}".lower()
                if (not candidate.assembly_mode
                        and len(candidate.depends_on) >= 2
                        and any(marker in label for marker in integration_markers)):
                    integrators.append(candidate)
            if not integrators:
                errors.append(
                    f"{release.package_id} assembly follows multiple runtime producers "
                    "without a hard-after non-assembly integration/QA package"
                )

        # Backward-compatible deterministic inference for a planner that predates
        # RELEASE.  Only sink-package outputs are candidates; for an explicitly
        # single-file HTML goal, prefer its one final HTML artifact and keep build
        # scripts/source modules private.  New planner prompts declare this
        # explicitly, so inference is a safety net rather than the normal path.
        if milestones and not any(p.release_declared for p in milestones):
            consumed = {d for package in milestones for d in package.depends_on}
            sinks = [p for p in milestones if p.index not in consumed]
            sink = sinks[-1] if sinks else milestones[-1]
            candidates = list(sink.required_files)
            text = (goal_text or "").lower()
            single_file = any(phrase in text for phrase in (
                "single-file", "single file", "one file", "one html file",
            ))
            html = [name for name in candidates
                    if Path(name).suffix.lower() in (".html", ".htm")]
            sink.release_files = html if single_file and len(html) == 1 else candidates
            sink.release_declared = True

        if (goal_text and goals.requires_delivery_contract(goal_text)
                and any(p.release_declared for p in milestones)
                and not any(p.release_files for p in milestones)):
            errors.append("build plan declares no final RELEASE files")

        visiting: set[int] = set()
        visited: set[int] = set()

        def visit(i: int) -> None:
            if i in visiting:
                errors.append("work-package dependency graph contains a cycle")
                return
            if i in visited:
                return
            visiting.add(i)
            for dependency in milestones[i].depends_on:
                visit(dependency)
            visiting.remove(i)
            visited.add(i)

        for i in range(len(milestones)):
            visit(i)
        return milestones, list(dict.fromkeys(errors))

    @staticmethod
    def _assembly_contract(package: GoalMilestone) -> tuple[str, str]:
        """Normalize explicit assembly metadata and backfill pre-contract plans."""
        mode = assembly.normalize_mode(package.assembly_mode)
        template = assembly.normalize_template(package.assembly_template)
        if not mode and assembly.infer_html_inline(
                package.required_files, package.dependencies,
                package.release_files, package.task_text):
            mode = assembly.HTML_INLINE
            template = assembly.OWNER_TEMPLATE
        if mode == assembly.HTML_INLINE and not template:
            template = assembly.OWNER_TEMPLATE
        return mode, template

    @staticmethod
    def _package_ready(goal: Goal, index: int) -> bool:
        package = goal.milestones[index]
        return (package.status == "pending"
                and all(goal.milestones[d].status == "done" for d in package.depends_on))

    def _start_ready_packages(self, goal: Goal, background: bool) -> None:
        """Schedule every hard-dependency-ready package; binding is duplicate-safe.

        Contract-only edges are intentionally absent from ``_package_ready``:
        their declared interface is enough for parallel authoring.
        """
        with self._goal_locks[goal.goal_id]:
            current = self.goals.get(goal.goal_id) or goal
            if current.status == "running" and self._pause_goal_over_budget(current):
                self.goals.save(current)
                return
            self._route_around_unavailable_owners(current)
        ready = [i for i in range(len(current.milestones)) if self._package_ready(current, i)]
        if ready:
            self._sys_log("goal_package_wave_started",
                {
                    "goal_id": current.goal_id,
                    "packages": [current.milestones[i].package_id for i in ready],
                    "owners": [current.milestones[i].owner for i in ready],
                },
            )
        for index in ready:
            latest = self.goals.get(goal.goal_id)
            if latest is None or latest.status != "running":
                return
            self._start_milestone(latest, index, background=background)

    # ---- Goal v2: transactional planner/advance ownership -------------------

    def _goal_agent_call(
        self,
        goal: Goal,
        token: str,
        agent: str,
        role: Role,
        prompt: str,
        timeout_s: int = 0,
    ):
        """Run and persist a supervised planning call before a Session exists."""
        reservation = self.goals.reserve_model_call(
            goal.goal_id,
            session_id="",
            agent=agent,
            phase="planning",
        )
        if reservation is None:
            raise AgentError(
                "goal model-call budget exhausted before planning dispatch"
            )
        refreshed = self.goals.get(goal.goal_id)
        if refreshed is not None:
            goal.model_calls_used = refreshed.model_calls_used
            goal.model_calls_by_seat = dict(refreshed.model_calls_by_seat)
            goal.model_call_reservations = list(
                refreshed.model_call_reservations
            )
        adapter = self.registry.get(agent)
        streaming = bool(getattr(adapter, "streams_progress", False))
        hard_timeout = (
            config.OPENROUTER_HARD_TIMEOUT if streaming else
            (int(timeout_s) if int(timeout_s or 0) > 0
             else config.BUFFERED_CALL_HARD_TIMEOUT)
        )
        call_id = f"goalcall_{goal.goal_id}_{time.monotonic_ns()}"
        started_at = utcnow()
        activity = {
            "call_id": call_id,
            "agent": agent,
            "role": role.value,
            "state": "running",
            "started_at": started_at,
            "last_progress_at": started_at,
            "progress_chars": 0,
            "progress_detail": "planning request dispatched",
            "timeout_s": hard_timeout,
            "timeout_policy": (
                "hard_deadline" if hard_timeout > 0 else "operator_supervised"
            ),
            "stall_timeout_s": (
                config.OPENROUTER_OUTPUT_STALL_TIMEOUT if streaming else None
            ),
            "operator_checkin_s": (
                config.MODEL_OPERATOR_CHECKIN_SECONDS
                if hard_timeout == 0 else None
            ),
            "operator_stoppable": True,
        }
        goal.active_agent_calls = [activity]
        if not self.goals.save_owned(goal, token):
            raise SessionCancelled()
        self._sys_log("goal_agent_call_started",
            {"goal_id": goal.goal_id, **activity},
        )
        last_save = [0.0]
        last_chars = [0]

        def _record_progress(chars: int, detail: str, tail: str = "") -> None:
            now = time.monotonic()
            if chars <= last_chars[0] and detail == "output":
                return
            last_chars[0] = max(last_chars[0], int(chars))
            current = next(
                (
                    item for item in goal.active_agent_calls
                    if item.get("call_id") == call_id
                ),
                None,
            )
            if current is None:
                return
            current["last_progress_at"] = utcnow()
            current["progress_chars"] = last_chars[0]
            current["progress_detail"] = str(detail or "output")[:80]
            if tail:
                current["tail"] = str(tail)[-400:]
            if now - last_save[0] >= 2.0:
                last_save[0] = now
                self.goals.save_owned(goal, token)

        cancellation.set_current_session(goal.goal_id)
        cancellation.set_current_call(call_id)
        cancellation.set_call_kind("planning")
        cancellation.register_progress(goal.goal_id, call_id, _record_progress)
        try:
            result = self.registry.call(
                agent, role, prompt, timeout_s=hard_timeout
            )
            if (
                cancellation.is_requested(goal.goal_id)
                or not self.goals.lease_is_current(goal.goal_id, token)
            ):
                raise SessionCancelled()
            self._sys_log("goal_agent_call_finished",
                {
                    "goal_id": goal.goal_id,
                    "call_id": call_id,
                    "agent": agent,
                    "role": role.value,
                    "duration_ms": result.duration_ms,
                },
            )
            return result
        except AgentCallStopped:
            self._sys_log("goal_agent_call_stopped",
                {
                    "goal_id": goal.goal_id,
                    "call_id": call_id,
                    "agent": agent,
                    "role": role.value,
                },
            )
            raise
        finally:
            cancellation.unregister_progress(goal.goal_id, call_id)
            cancellation.clear_call(goal.goal_id, call_id)
            cancellation.set_current_call(None)
            cancellation.set_call_kind(None)
            cancellation.set_current_session(None)
            goal.active_agent_calls = []
            self.goals.save_owned(goal, token)

    def _plan_and_start(self, goal_id: str) -> Goal:
        """Plan only while owning the goal, then bind milestone 1 atomically."""
        goal = self.goals.claim_worker_lease(goal_id, {"planning"})
        if goal is None:
            existing = self.goals.get(goal_id)
            if existing is not None:
                return existing
            raise KeyError(f"goal {goal_id} not found")
        token = goal.worker_lease
        start_epoch: Optional[int] = None
        try:
            goal_contract_text = execution_text(
                goal.text, goal.outcome_contract
            )
            agent, role = self._goal_planner()
            milestones: list[GoalMilestone] = []
            rationale = ""
            validation_errors: list[str] = []
            call_error = ""
            repair_count = 0
            milestones, rationale = self._portfolio_review_plan(
                goal, goal_contract_text,
            )
            if milestones:
                goal.planned_by = "coordinator:deterministic-portfolio"
                projection = self._portfolio_call_projection(
                    milestones,
                    resource_count=len(goal.resource_roster),
                    participation_mode=goal.participation_mode,
                )
                goal.model_calls_budget = projection["ceiling"]
                goal.routing_decision = {
                    **goal.routing_decision,
                    "portfolio_call_projection": projection,
                }
                self._sys_log(
                    "goal_plan_derived",
                    {
                        "goal_id": goal.goal_id,
                        "reason": rationale,
                        "packages": len(milestones),
                        "release_files": list(milestones[-1].release_files),
                        "model_call_projection": projection,
                    },
                )
            else:
                milestones, rationale = self._obvious_single_artifact_plan(
                    goal, goal_contract_text,
                )
            if milestones and not goal.planned_by:
                goal.planned_by = "coordinator:deterministic-single-artifact"
                self._sys_log(
                    "goal_plan_derived",
                    {
                        "goal_id": goal.goal_id,
                        "reason": "one explicit or deterministically inferred artifact",
                        "release_files": list(milestones[0].release_files),
                    },
                )
            elif not milestones and agent:
                prompt = goals.plan_prompt(
                    goal_contract_text, goal.build_roster or self.panel,
                    # Code authorship stays frontier-only; content gathering may
                    # use every enabled seat, because data has no seams.
                    research_seats=self.panel,
                )
                rejected_plan = ""
                for attempt in range(config.GOAL_PLAN_REPAIR_ATTEMPTS + 1):
                    # A model call can outlive a concurrent Cancel. Do not spend
                    # another repair call or save stale state after ownership was
                    # revoked while the adapter was blocked.
                    persisted = self.goals.get(goal.goal_id)
                    if (persisted is None or persisted.status != "planning"
                            or persisted.worker_lease != token
                            or persisted.epoch != goal.epoch):
                        return persisted or goal
                    try:
                        result = self._goal_agent_call(
                            goal,
                            token,
                            agent,
                            role,
                            prompt,
                            timeout_s=config.GOAL_PLAN_TIMEOUT,
                        )
                    except AgentCallStopped:
                        goal.status = "paused"
                        goal.last_error = (
                            f"{agent} planning was stopped by the operator; "
                            "resume when you want to retry planning"
                        )
                        goal.plan_rationale = goal.last_error
                        self.goals.save_owned(goal, token)
                        return self.goals.get(goal.goal_id) or goal
                    except SessionCancelled:
                        return self.goals.get(goal.goal_id) or goal
                    except Exception as e:  # noqa: BLE001
                        label = "plan repair call" if repair_count else "planning call"
                        call_error = f"{label} failed ({str(e)[:200]})"
                        break

                    persisted = self.goals.get(goal.goal_id)
                    if (persisted is None or persisted.status != "planning"
                            or persisted.worker_lease != token
                            or persisted.epoch != goal.epoch):
                        return persisted or goal

                    goal.planned_by = agent
                    rejected_plan = result.content or ""
                    candidate = goals.parse_milestones(rejected_plan)
                    candidate_errors: list[str] = []
                    if not candidate:
                        if goals.requires_delivery_contract(goal_contract_text):
                            candidate_errors.append(
                                "planner did not produce a delivery contract")
                    else:
                        invalid = [
                            package for package in candidate
                            if (not package.contract_declared or package.contract_error
                                or (package.requires_delivery
                                    and not package.required_files))
                        ]
                        for package in invalid:
                            reasons: list[str] = []
                            if not package.contract_declared:
                                reasons.append("missing OUTPUTS declaration")
                            if package.contract_error:
                                reasons.append(package.contract_error)
                            if package.requires_delivery and not package.required_files:
                                reasons.append("delivery contract has no output files")
                            identity = package.package_id or package.title
                            candidate_errors.append(
                                f"{identity} has an incomplete delivery contract: "
                                + "; ".join(reasons)
                            )
                        if not candidate_errors:
                            candidate, candidate_errors = self._normalize_work_packages(
                                candidate, goal_contract_text,
                                roster=goal.build_roster or self.panel,
                            )

                    if not candidate_errors:
                        milestones = candidate
                        if repair_count:
                            rationale = (
                                "planner contract repaired automatically after "
                                f"{repair_count} rejected attempt"
                                f"{'s' if repair_count != 1 else ''}"
                            )
                            self._sys_log("goal_plan_repaired",
                                {"goal_id": goal.goal_id, "attempts": repair_count},
                            )
                        break

                    validation_errors = candidate_errors
                    if attempt >= config.GOAL_PLAN_REPAIR_ATTEMPTS:
                        break
                    repair_count += 1
                    self._sys_log("goal_plan_repair_requested",
                        {
                            "goal_id": goal.goal_id,
                            "attempt": repair_count,
                            "errors": validation_errors,
                        },
                    )
                    prompt = goals.plan_repair_prompt(
                        goal_contract_text,
                        goal.build_roster or self.panel,
                        rejected_plan,
                        validation_errors,
                        repair_count,
                    )
            if not milestones and validation_errors:
                goal.status = "paused"
                detail = "; ".join(validation_errors)
                if call_error:
                    detail = f"{call_error}; prior plan errors: {detail}"
                goal.last_error = detail[:300]
                goal.plan_rationale = detail
                self.goals.save_owned(goal, token)
                return self.goals.get(goal.goal_id) or goal
            if not milestones:
                if goals.requires_delivery_contract(goal_contract_text):
                    goal.status = "paused"
                    goal.last_error = "planner did not produce a delivery contract"
                    goal.plan_rationale = call_error or rationale or goal.last_error
                    self.goals.save_owned(goal, token)
                    return self.goals.get(goal.goal_id) or goal
                milestones = [GoalMilestone(
                    index=0, title=goal.text[:80], task_text=goal_contract_text,
                    contract_declared=True, requires_delivery=False,
                )]
                rationale = (rationale or "plan was not parseable") + " - analysis-only milestone"
            for package in milestones:
                package.materialization_plan = self._materialization_plan(
                    package, goal.outcome_contract)
                if package.materialization_plan.mode == MaterializationMode.build:
                    for producer in package.materialization_plan.producing_files:
                        if producer not in package.required_files:
                            package.required_files.append(producer)
            goal.milestones = milestones
            self._seed_goal_stage(goal)
            goal.plan_rationale = rationale
            goal.current_index = 0
            goal.status = "running"
            goal.epoch += 1
            if not self.goals.save_owned(goal, token):
                return self.goals.get(goal.goal_id) or goal
            start_epoch = goal.epoch
            self._sys_log("goal_planned",
                                 {"goal_id": goal.goal_id, "milestones": len(milestones),
                                  "planned_by": goal.planned_by, "epoch": goal.epoch})
        finally:
            cancellation.clear(goal.goal_id)
            self.goals.release_worker_lease(goal.goal_id, token)
        current = self.goals.get(goal.goal_id)
        if current and current.status == "running" and current.epoch == start_epoch:
            self._start_ready_packages(current, background=current.background)
        return self.goals.get(goal.goal_id) or goal
