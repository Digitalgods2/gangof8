"""Choosing how a request is run, before any model works on it: the outcome contract, the
optional JEV opinion, the route and what it is expected to cost."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Optional

from . import classifier, config, goals, usage
from .jev import JevError
from .models import ApprovalPolicy, Goal, GoalMilestone, Risk, TaskType
from .paths import extract_delivery_target, extract_established_root
from .uploads import attachment_context
from .workbench import execution_text, infer_outcome_contract, OutcomeContract, RunEvaluation


class Routing:
    _EXECUTION_PROFILES = {
        "auto", "focused", "council", "best_of_n", "build_team",
    }

    _ROUTING_POLICY_VERSION = "outcome-router.v4-jev-negative-signals"

    def _execution_profile(self, value: Optional[str]) -> str:
        """Resolve a requested profile, falling back to the configured default.

        An unspecified profile used to mean "auto" unconditionally, and auto
        scores `focused` above `council` for any request under 60 words — so a
        multi-model installation ran single-model on nearly everything without
        anyone choosing that. ``settings.default_execution_profile`` makes it a
        decision. An explicit per-task profile still wins.
        """
        cls = type(self)
        requested = (value or "").strip()
        if not requested or requested.lower() == "auto":
            requested = getattr(
                self.settings, "default_execution_profile", "auto") or "auto"
        profile = requested.strip().lower().replace("-", "_")
        aliases = {
            "full_council": "council",
            "parallel_candidates": "best_of_n",
            "best_of_all": "best_of_n",
            "tournament": "best_of_n",
            "team": "build_team",
            "build": "build_team",
        }
        profile = aliases.get(profile, profile)
        if profile not in cls._EXECUTION_PROFILES:
            raise ValueError(
                "execution_profile must be auto, focused, council, best_of_n, "
                "or build_team"
            )
        return profile

    def _outcome_contract(
        self,
        text: str,
        supplied: Optional[dict] = None,
        *,
        has_attachments: bool = False,
    ) -> OutcomeContract:
        """Merge an edited contract over deterministic intake inference.

        The preview is editable, so callers may send either the complete object
        they received or a small patch. Unknown keys are rejected by the
        Pydantic contract model instead of silently becoming prompt content.
        """
        inferred = infer_outcome_contract(
            text,
            role_agents=self.role_agents,
            has_attachments=has_attachments,
        ).model_dump()
        if supplied:
            unknown = sorted(set(supplied) - set(OutcomeContract.model_fields))
            if unknown:
                raise ValueError(
                    "unknown outcome contract field(s): " + ", ".join(unknown)
                )
            inferred.update(supplied)
        contract = OutcomeContract.model_validate(inferred)
        if not contract.outcome.strip():
            raise ValueError("outcome contract requires a concrete outcome")
        return contract

    def _evaluation_routing_evidence(self, task_type: str) -> dict[str, dict]:
        """Summarize only statistically useful, explicit user evaluations."""
        grouped: dict[str, list[RunEvaluation]] = {}
        try:
            evaluations = self.workbench.list_evaluations(limit=200)
        except Exception:  # best-effort recommendation; intake must still work
            return {}
        for evaluation in evaluations:
            metadata = evaluation.metadata or {}
            if metadata.get("task_type") != task_type:
                continue
            strategy = str(metadata.get("strategy") or "").strip()
            if strategy not in {
                "focused", "council", "best_of_n", "build_team",
            }:
                continue
            grouped.setdefault(strategy, []).append(evaluation)
        evidence: dict[str, dict] = {}
        for strategy, rows in grouped.items():
            if len(rows) < 3:
                continue
            positive = 0
            ratings: list[int] = []
            for row in rows:
                verdict = (row.verdict or "").strip().lower()
                row_positive = verdict in {
                    "success", "satisfied", "accepted", "useful"
                }
                if row.rating is not None:
                    ratings.append(int(row.rating))
                    if int(row.rating) >= 4 and verdict not in {
                        "failed", "rejected", "unsatisfied"
                    }:
                        row_positive = True
                if row_positive:
                    positive += 1
            success_rate = positive / len(rows)
            average_rating = (
                round(sum(ratings) / len(ratings), 2) if ratings else None
            )
            evidence[strategy] = {
                "sample_size": len(rows),
                "success_rate": round(success_rate, 3),
                "average_rating": average_rating,
                "score_adjustment": round((success_rate - 0.5) * 20, 2),
            }
        return evidence

    @staticmethod
    def _jev_noul(answers: dict, name: str) -> float:
        answer = answers.get(name) or {}
        try:
            value = float(answer.get("noul"))
        except (TypeError, ValueError):
            raise JevError(f"invalid Noul answer for {name!r}") from None
        if not 0.0 <= value <= 1.0:
            raise JevError(f"out-of-range Noul answer for {name!r}")
        return value

    def _jev_routing_review(
        self,
        text: str,
        contract: OutcomeContract,
        classification,
        *,
        has_attachments: bool,
    ) -> Optional[dict]:
        """Return typed semantic routing signals, or None on any outage.

        The request deliberately excludes extracted attachment bodies.  File
        presence is supplied as a boolean and deterministic attachment policy
        remains in Python; an intake classifier does not need to ingest an
        entire source tree merely to choose a workflow.
        """
        if self.jev is None or not self.secrets.has("openrouter"):
            return None
        directive = (text or "").split(
            "\n\nAttachments provided by the user:", 1
        )[0].strip()
        contract_data = contract.model_dump()
        state = {
            "user_request": directive,
            "rule_based_classification": {
                "task_type": classification.task_type.value,
                "complexity": classification.complexity.value,
                "risk": classification.risk.value,
                "produces_output": classification.produces_output,
            },
            "outcome_contract": {
                key: contract_data.get(key)
                for key in (
                    "outcome", "deliverables", "acceptance_criteria",
                    "constraints", "exclusions",
                )
                if contract_data.get(key)
            },
            "has_attachments": bool(has_attachments),
        }
        # Preserve the contract/rubric and trim only the raw request if an
        # unusually large directive approaches JEV's useful-state ceiling.
        encoded = json.dumps(state, ensure_ascii=False, sort_keys=True)
        if len(encoded) > config.JEV_STATE_MAX_CHARS:
            overflow = len(encoded) - config.JEV_STATE_MAX_CHARS
            keep = max(1000, len(directive) - overflow - 100)
            state["user_request"] = directive[:keep] + "\n[request truncated for routing]"

        task_options = {
            "question": "The user wants a direct answer or explanation, not external research or a file.",
            "research": "The user wants investigation, comparison, evidence gathering, or a report.",
            "design": "The user wants an architecture, specification, plan, or design deliverable.",
            "code": "The finished outcome is source code or a working software change.",
            "content": "The finished outcome is prose, a document, media, or another non-code artifact.",
            "action": "The primary outcome is an external action rather than information or an artifact.",
            "unclear": "The primary requested outcome is genuinely unclear from the request.",
        }
        questions = {
            "task_type": {
                "type": "choice",
                "instructions": (
                    "What is the primary type of finished outcome requested in "
                    "`user_request`? Classify the user's outcome, not incidental "
                    "tools or implementation steps."
                ),
                "criteria": task_options,
            },
            "output_required": {
                "type": "noul",
                "instructions": (
                    "Does success require creating or changing a file/artifact, "
                    "rather than only returning an answer in chat?"
                ),
                "criteria": {
                    "true": "A file, project change, document, media item, or other persisted artifact is required.",
                    "false": "A chat answer alone satisfies the request.",
                },
            },
            "parallel_perspectives": {
                "type": "noul",
                "instructions": (
                    "Would independent competing perspectives materially improve "
                    "the answer enough to justify convening several models?"
                ),
                "criteria": {
                    "true": "The task is ambiguous, consequential, research-heavy, or benefits from adversarial comparison.",
                    "false": "One capable lead with an independent check is sufficient.",
                },
            },
            "decomposable_build": {
                "type": "noul",
                "instructions": (
                    "Does the requested artifact naturally split into multiple "
                    "independently owned work packages with explicit dependencies?"
                ),
                "criteria": {
                    "true": "Several cohesive components can be built independently and assembled.",
                    "false": "The work is one cohesive output or does not produce an artifact.",
                },
            },
            "competing_candidates": {
                "type": "noul",
                "instructions": (
                    "Would several complete independent versions of the same "
                    "artifact be more useful than dividing the work into components?"
                ),
                "criteria": {
                    "true": "Whole-solution diversity and blind comparison are valuable.",
                    "false": "A single accountable implementation or component build is preferable.",
                },
            },
            "substantial_build": {
                "type": "noul",
                "instructions": (
                    "Is this a substantial multi-surface build rather than a small "
                    "change, one-file artifact, or informational task?"
                ),
                "criteria": {
                    "true": "The outcome spans several components, interfaces, or deliverables.",
                    "false": "The outcome is compact, cohesive, or informational.",
                },
            },
            "genuine_ambiguity": {
                "type": "noul",
                "instructions": (
                    "Does `user_request` have two plausible readings that would "
                    "produce materially different outcomes?"
                ),
                "criteria": {
                    "true": "A clarification is needed before choosing what to produce.",
                    "false": "Reasonable defaults resolve omitted details without changing the outcome.",
                },
            },
            "elevated_risk": {
                "type": "noul",
                "instructions": (
                    "Does the request involve a meaningful chance of destructive, "
                    "irreversible, private-data, financial, publishing, or external-account impact?"
                ),
                "criteria": {
                    "true": "The task has consequential external or destructive effects.",
                    "false": "The task is informational or limited to reversible council workspace changes.",
                },
            },
        }
        cache_key = hashlib.sha256(json.dumps(
            {
                "model": self.jev.model,
                "state": state,
                "questions": questions,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")).hexdigest()
        cached = self._jev_cache.get(cache_key)
        if cached and time.monotonic() - cached[0] <= config.JEV_CACHE_TTL:
            return {**cached[1], "cached": True}
        try:
            result = None
            try:
                result = self.jev.evaluate(state=state, questions=questions)
            finally:
                usage.record(
                    self._data_dir, seat="JEV", purpose=usage.ROUTING,
                    model=self.jev.model, ok=result is not None,
                    usage=usage.Usage(
                        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                        cost_usd=result.cost_usd, billed=True) if result else None)
            task_answer = result.answers.get("task_type") or {}
            choice = str(task_answer.get("choice") or "")
            probabilities = task_answer.get("probabilities") or {}
            confidence = float(task_answer.get("confidence") or 0.0)
            if choice not in task_options or not isinstance(probabilities, dict):
                raise JevError("invalid task_type Choice answer")
            review = {
                "status": "ok",
                "model": result.model,
                "duration_ms": result.duration_ms,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cost_usd": result.cost_usd,
                "task_type": choice,
                "task_type_confidence": min(1.0, max(0.0, confidence)),
                "task_type_probabilities": probabilities,
                "output_required": self._jev_noul(result.answers, "output_required"),
                "parallel_perspectives": self._jev_noul(result.answers, "parallel_perspectives"),
                "decomposable_build": self._jev_noul(result.answers, "decomposable_build"),
                "competing_candidates": self._jev_noul(result.answers, "competing_candidates"),
                "substantial_build": self._jev_noul(result.answers, "substantial_build"),
                "genuine_ambiguity": self._jev_noul(result.answers, "genuine_ambiguity"),
                "elevated_risk": self._jev_noul(result.answers, "elevated_risk"),
                "shadow_mode": bool(self.settings.jev_shadow_mode),
                "cached": False,
            }
        except Exception as exc:  # noqa: BLE001 - intake must fail open
            self.store.log_event(
                "_service",
                "jev_routing_failed",
                {"detail": str(exc)[:300], "model": self.jev.model},
            )
            return None
        self._jev_cache[cache_key] = (time.monotonic(), review)
        return review

    def _routing_decision(
        self,
        text: str,
        contract: OutcomeContract,
        execution_profile: str,
        *,
        has_attachments: bool,
        require_eligible: bool = True,
    ) -> dict:
        profile = self._execution_profile(execution_profile)
        classification = classifier.classify(text, self.role_agents)
        substantial_build = goals.should_auto_route(
            text, has_attachments=has_attachments
        )
        portfolio_review = self._portfolio_review_request(text)
        jev_review = None
        if profile == "auto":
            jev_review = self._jev_routing_review(
                text,
                contract,
                classification,
                has_attachments=has_attachments,
            )
        jev_applied = bool(
            jev_review and not self.settings.jev_shadow_mode
        )
        if jev_applied:
            semantic_type = jev_review.get("task_type")
            type_confidence = float(
                jev_review.get("task_type_confidence") or 0.0
            )
            type_probability = float(
                (jev_review.get("task_type_probabilities") or {}).get(
                    semantic_type, 0.0
                )
            )
            routing_confidence = max(type_confidence, type_probability)
            new_type = None
            if (semantic_type and semantic_type != "unclear"
                    and routing_confidence >= config.JEV_CONFIDENCE_THRESHOLD):
                try:
                    new_type = TaskType(semantic_type)
                except ValueError:
                    new_type = None
            output_probability = float(
                jev_review.get("output_required") or 0.0
            )
            produces_output = None
            if output_probability >= 0.65:
                produces_output = True
            elif output_probability <= 0.35:
                produces_output = False
            if new_type is not None or produces_output is not None:
                classification = classifier.with_intent(
                    classification,
                    task_type=new_type,
                    produces_output=produces_output,
                    note=(
                        "JEV intake routing "
                        f"({jev_review.get('model')}, routing confidence "
                        f"{routing_confidence:.2f})"
                    ),
                )
            # JEV may only raise the semantic risk floor.  It can never lower a
            # deterministic risk classification or bypass governance.
            if (float(jev_review.get("elevated_risk") or 0.0) >= 0.85
                    and classification.risk == Risk.none):
                classification = classification.model_copy(update={
                    "risk": Risk.low,
                    "quality_matters": True,
                    "rationale": (
                        f"{classification.rationale}; JEV raised the semantic "
                        "risk floor to low"
                    ),
                })
        candidates = {
            "focused": {
                "route": "focused",
                "eligible": True,
                "score": 55.0,
                "rationale": [
                    "one lead with specialists pulled in only when needed"
                ],
            },
            "council": {
                "route": "council",
                "eligible": True,
                "score": 48.0,
                "rationale": [
                    "independent model perspectives and explicit synthesis"
                ],
            },
            "best_of_n": {
                "route": "best_of_n",
                "eligible": bool(classification.produces_output),
                "score": 32.0,
                "rationale": [
                    "every enabled model attempts one complete candidate; "
                    "runnable candidates are compared blindly"
                ],
            },
            "build_team": {
                "route": "build_team",
                "eligible": bool(
                    classification.produces_output and not has_attachments
                ),
                "score": 20.0,
                "rationale": [
                    "owned parallel packages with one verified final release"
                ],
            },
        }
        if classification.complexity.value == "trivial" or goals.asks_about_text(text):
            candidates["focused"]["score"] += 30
            candidates["focused"]["rationale"].append(
                "the request is compact enough for a lean path"
            )
        elif classification.complexity.value == "complex":
            candidates["council"]["score"] += 24
            candidates["council"]["rationale"].append(
                "complexity benefits from independent challenge"
            )
        else:
            candidates["focused"]["score"] += 8
            candidates["council"]["score"] += 8
        if classification.risk.value in {"medium", "high"}:
            candidates["council"]["score"] += 12
            candidates["council"]["rationale"].append(
                "risk benefits from adversarial review"
            )
        if substantial_build:
            candidates["build_team"]["score"] += 78
            candidates["build_team"]["rationale"].append(
                "the brief spans a substantial multi-surface build"
            )
        if portfolio_review and classification.produces_output and not has_attachments:
            candidates["build_team"]["score"] += 65
            candidates["build_team"]["rationale"].append(
                "the brief names independent top-level review units that can "
                "produce bounded evidence dossiers for one report owner"
            )
        if has_attachments:
            candidates["build_team"]["rationale"].append(
                "attached source stays in a single contract-aware session"
            )

        if jev_applied:
            decomposable = float(jev_review.get("decomposable_build") or 0.0)
            substantial = float(jev_review.get("substantial_build") or 0.0)
            semantic_type = str(jev_review.get("task_type") or "")
            semantic_probability = float(
                (jev_review.get("task_type_probabilities") or {}).get(
                    semantic_type, 0.0
                )
            )
            semantic_confidence = max(
                float(jev_review.get("task_type_confidence") or 0.0),
                semantic_probability,
            )
            # JEV is an intake coprocessor, not merely a route booster.  When
            # it identifies informational/content work and explicitly rejects
            # both substantial-build and decomposability signals, an Auto run
            # may not enter build_team just because a long brief names a file.
            if (
                semantic_type in {"question", "research", "content"}
                and semantic_confidence >= 0.50
                and decomposable <= 0.45
                and substantial <= 0.45
                and not portfolio_review
            ):
                candidates["build_team"]["eligible"] = False
                candidates["build_team"]["score"] -= 100
                candidates["build_team"]["rationale"].append(
                    "JEV found neither a substantial build nor independently "
                    "ownable build packages"
                )
            if float(jev_review.get("parallel_perspectives") or 0.0) >= 0.70:
                candidates["council"]["score"] += 22
                candidates["council"]["rationale"].append(
                    "JEV found material value in independent perspectives"
                )
            if (classification.produces_output
                    and decomposable >= 0.70):
                candidates["build_team"]["score"] += 45
                candidates["build_team"]["rationale"].append(
                    "JEV found independently ownable work packages"
                )
            if (classification.produces_output
                    and substantial >= 0.70):
                candidates["build_team"]["score"] += 35
                candidates["build_team"]["rationale"].append(
                    "JEV classified the outcome as a substantial multi-surface build"
                )
            if (classification.produces_output
                    and float(jev_review.get("competing_candidates") or 0.0) >= 0.70):
                candidates["best_of_n"]["score"] += 38
                candidates["best_of_n"]["rationale"].append(
                    "JEV found whole-solution candidate diversity valuable"
                )
            if float(jev_review.get("elevated_risk") or 0.0) >= 0.85:
                candidates["council"]["score"] += 8
                candidates["council"]["rationale"].append(
                    "JEV raised a consequential-impact review signal"
                )

        evidence = self._evaluation_routing_evidence(
            classification.task_type.value
        )
        for route, historical in evidence.items():
            candidates[route]["score"] += historical["score_adjustment"]
            candidates[route]["rationale"].append(
                f"{historical['sample_size']} comparable rated runs informed "
                "the recommendation"
            )

        if profile != "auto":
            if not candidates[profile]["eligible"] and require_eligible:
                if profile == "build_team" and has_attachments:
                    raise ValueError(
                        "Planned build cannot read attached files. Choose another mode, "
                        "or put the files in the project folder and name them in the task."
                    )
                raise ValueError(
                    f"execution profile '{profile}' is not available for this task"
                )
            selected = profile
            if candidates[profile]["eligible"]:
                reason = "selected explicitly by the user"
            else:
                # The caller owns this route by construction (a /goal build is a
                # build team whatever the classifier makes of the brief). Keep
                # the route but record that scoring would not have offered it.
                candidates[profile]["rationale"].append(
                    "route fixed by the caller; scoring did not rank it eligible"
                )
                reason = "fixed by the caller despite scoring it ineligible"
        else:
            selected = max(
                (
                    item for item in candidates.values()
                    if item["eligible"]
                ),
                key=lambda item: (item["score"], item["route"]),
            )["route"]
            reason = "; ".join(candidates[selected]["rationale"])
        ordered_candidates = sorted(
            candidates.values(), key=lambda item: item["score"], reverse=True
        )
        decision = {
            "policy_version": self._ROUTING_POLICY_VERSION,
            "requested_profile": profile,
            "selected_route": selected,
            "recommended_profile": selected,
            "reason": reason,
            "task_type": classification.task_type.value,
            "complexity": classification.complexity.value,
            "risk": classification.risk.value,
            "historical_evidence": evidence,
            "candidates": ordered_candidates,
            "alternatives": [
                {
                    "route": item["route"],
                    "eligible": item["eligible"],
                    "score": round(item["score"], 2),
                    "reason": "; ".join(item["rationale"]),
                }
                for item in ordered_candidates
                if item["route"] != selected
            ],
        }
        if jev_review:
            decision["jev"] = {
                **jev_review,
                "applied": jev_applied,
            }
        return decision

    def preview_task(
        self,
        text: str,
        *,
        source: str = "api",
        attachments: Optional[list[str]] = None,
        outcome_contract: Optional[dict] = None,
        execution_profile: str = "auto",
        approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual,
    ) -> dict:
        """Return the editable contract and explainable route before council work.

        Auto routing may make one cached JEV decision call.  No council model is
        convened and no user-visible side effect is performed by preview.
        """
        raw = (text or "").strip()
        if not raw and not attachments:
            raise ValueError("task text or an attachment is required")
        raw = raw or "(see attached)"
        attachment_ids = attachments or []
        full_text = raw + attachment_context(self.uploads, attachment_ids)
        contract = self._outcome_contract(
            full_text,
            outcome_contract,
            has_attachments=bool(attachment_ids),
        )
        profile = self._execution_profile(execution_profile)
        routing = self._routing_decision(
            full_text,
            contract,
            profile,
            has_attachments=bool(attachment_ids),
        )
        contract = contract.model_copy(
            update={
                "execution_profile": profile,
                "execution_mode": routing["selected_route"],
                "auto_routed": (
                    profile == "auto"
                    and routing["selected_route"] == "build_team"
                ),
            }
        )
        execution_preflight = self._execution_preflight(
            full_text, contract, routing,
        )
        return {
            "source": source,
            "outcome_contract": contract.model_dump(),
            "execution_profile": profile,
            "approval_policy": ApprovalPolicy(approval_policy).value,
            "recommended_profile": routing["selected_route"],
            "routing_decision": routing,
            "classification": {
                "task_type": routing["task_type"],
                "complexity": routing["complexity"],
                "risk": routing["risk"],
            },
            "execution_preflight": execution_preflight,
        }

    def _portfolio_call_projection(
        self, packages: list[GoalMilestone], *, resource_count: int,
        participation_mode: str,
    ) -> dict:
        """Return an inspectable call projection and a hard portfolio ceiling."""
        research = sum(
            1 for package in packages
            if package.package_id.startswith("portfolio_research_")
        )
        resources = max(1, int(resource_count))
        minimum = research + 2
        if participation_mode == "full_council":
            expected = (research * 2) + resources + 3
        elif participation_mode == "adaptive":
            expected = (research * 2) + min(resources, 3) + 3
        else:
            expected = (research * 2) + 3
        limits = [value for value in (
            config.PORTFOLIO_MAX_MODEL_CALLS,
            config.GOAL_MAX_MODEL_CALLS,
        ) if value > 0]
        hard_limit = min(limits) if limits else 0
        planned = expected + 2
        ceiling = min(hard_limit, planned) if hard_limit > 0 else planned
        return {
            "minimum": minimum,
            "expected": expected,
            "ceiling": ceiling,
            "repair_headroom": max(0, ceiling - expected),
            "basis": (
                f"{research} focused evidence dossiers, one {participation_mode} "
                "report package, deterministic coverage checks, and one "
                "independent release review"
            ),
        }

    def _execution_preflight(
        self, text: str, contract: OutcomeContract, routing: dict,
    ) -> dict:
        """Describe route, package graph, spend bound, and gates read-only."""
        route = str(routing.get("selected_route") or "focused")
        result: dict = {
            "route": route,
            "packages": [],
            "package_count": 0,
            "estimated_model_calls": None,
            "gates": [
                {"name": "outcome_contract", "phase": "intake"},
                {"name": "independent_deliverable_review", "phase": "production"},
            ],
        }
        if route != "build_team":
            return result
        established = contract.established_root or extract_established_root(text)
        if not established:
            active = self.workspaces.active()
            established = active.root if active else None
        mode = self.settings.participation_mode
        probe = Goal(
            text=text,
            outcome_contract=contract.model_dump(),
            execution_profile="build_team",
            routing_decision=routing,
            collaboration_mode="build_team",
            delivery_mode="final_batch",
            build_roster=self._default_build_roster(),
            resource_roster=self._effective_resource_roster(),
            participation_mode=mode,
            established_root=established,
            delivery_root=(contract.delivery_root or extract_delivery_target(text)),
        )
        contract_text = execution_text(text, contract.model_dump())
        packages, rationale = self._portfolio_review_plan(probe, contract_text)
        if not packages:
            packages, rationale = self._obvious_single_artifact_plan(
                probe, contract_text,
            )
        result["plan_rationale"] = rationale or (
            "package graph requires one bounded planner call"
        )
        result["packages"] = [
            {
                "package_id": package.package_id or f"package_{package.index + 1}",
                "title": package.title,
                "owner": package.owner,
                "depends_on": list(package.depends_on),
                "outputs": list(package.required_files),
                "release_files": list(package.release_files),
                "participation": (
                    "focused"
                    if package.package_id.startswith("portfolio_research_")
                    else mode
                ),
            }
            for package in packages
        ]
        result["package_count"] = len(packages)
        if packages and any(
            package.package_id.startswith("portfolio_research_")
            for package in packages
        ):
            result["estimated_model_calls"] = self._portfolio_call_projection(
                packages,
                resource_count=len(probe.resource_roster),
                participation_mode=mode,
            )
            result["gates"].extend([
                {"name": "per_folder_evidence_coverage", "phase": "package"},
                {"name": "complete_ranked_portfolio_coverage", "phase": "assembly"},
            ])
        result["gates"].extend([
            {"name": "deterministic_output_validation", "phase": "release"},
            {"name": "independent_semantic_verification", "phase": "release"},
            {"name": "single_batch_approval", "phase": "delivery"},
        ])
        return result
