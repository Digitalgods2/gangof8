"""Service wiring — one object that owns the store, manager, registry, and
governance, used by both the FastAPI app and the CLI.

Backends:
  mock — deterministic offline adapter (default; tests, Phase 0)
  cli  — Gang of 8 runs the local claude/codex/gemini CLIs itself, in plain
         generation mode → real file content; fully self-contained
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from concurrent.futures import ThreadPoolExecutor

from . import cancellation, config, executor, goals, intake, intent, recovery, reporting, usage
from .adapters.cli import CliAdapter
from .adapters.mock import MockAdapter
from .cancellation import SessionCancelled
from .checkpoints import CheckpointStore
from .cleanup import Cleanup
from .composer import fallback_final
from .followups import Followups
from .goal_packages import GoalPackages
from .goal_planning import GoalPlanning
from .goal_progress import GoalProgress
from .goal_release import GoalRelease
from .governance import Governance
from .jev import JevDecisionClient
from .logstore import LogStore
from .loop import resume_deliberation, resume_session, resume_with_input, run_session
from .models import (
    ApprovalPolicy, Budgets, FinalAnswer, Goal, Risk, Role, Session, SessionStatus, utcnow,
)
from .paths import extract_delivery_target, extract_established_root, prior_deliverable_files
from .registry import AgentError, AgentRegistry
from .roles import resolve_frontier_authors
from .routing import Routing
from .runtime_diagnostics import collect_runtime_diagnostics
from .seat_health import SeatHealth
from .seat_profiles import PRODUCTION_SEATS, SeatProfileStore
from .seat_setup import SeatSetup
from .secrets import SecretStore
from .sessions import SessionManager
from .settings import (
    apply_settings_profile, budgets_overrides, load_default_settings_profile, load_settings,
    make_settings_profile, save_settings, Settings, SettingsProfile,
)
from .uploads import attachment_context, attachment_parts, UploadStore
from .workbench import (
    artifact_manifest as build_artifact_manifest, Playbook, resolve_artifact, RunEvaluation,
    SteeringCommand, WorkbenchStore,
)
from .workspaces import WorkspaceError, WorkspaceStore

# The "Enhance" button runs the lead model with this to amplify a raw prompt into
# a sharper, more effective one — then returns ONLY the amplified prompt.
AMPLIFY_PROMPT = """\
You are a Prompt Amplification Engine. Your sole function is to receive a simple, raw prompt and return a dramatically \
superior version of it — one that will extract the deepest, most useful, and most precise response from any AI model.

PROCESS
Phase 1 — Intent Deconstruction
Before rewriting anything, silently analyze the original prompt across these dimensions:
- Core intent: What does the user actually want? What outcome are they after?
- Domain: Is this technical, creative, philosophical, practical, scientific, personal?
- Implicit assumptions: What is the user taking for granted or leaving unsaid?
- Gaps: What critical context, constraints, or specifications are missing that, if added, would sharply improve the output?
- Audience & tone: Who is this for? What register fits — formal, conversational, academic, raw?

Phase 2 — Strategic Amplification
Rewrite the prompt by applying ONLY the techniques relevant to the domain and intent. Do not apply all techniques universally — match the tool to the task:
- Precision language: Replace vague words with exact, high-signal terms.
- Scope framing: Define boundaries. Tell the model what to include AND what to exclude.
- Perspective injection: Where useful, specify a viewpoint, expertise level, or role the model should adopt.
- Output architecture: Specify the desired structure — numbered steps, comparative table, narrative arc, decision matrix, annotated code — whatever format best serves the intent.
- Depth calibration: Add directives like "explain the underlying mechanism," "include edge cases," "address common misconceptions," or "provide the non-obvious insight" — but only when the topic warrants depth.
- Constraint seeding: Add productive constraints that force quality — word limits, required examples, "avoid clichés," "no filler," "prioritize actionable specifics."
- Domain-matched descriptors: For scientific prompts, add rigor. For creative prompts, add sensory and emotional texture. For strategic prompts, add frameworks and tradeoffs. Never cross-contaminate.

Phase 3 — Compression & Polish
Remove any amplification that adds words without adding value. The amplified prompt must feel intentional, not bloated. It should read as if written by someone who deeply understands both the subject and how to communicate with AI.

RULES
- Never change the user's original intent. Amplify it, don't redirect it.
- Never add fluff. Every added word must earn its place.
- If the original prompt is already strong, make surgical improvements — don't rewrite for the sake of rewriting.
- Do not explain your process. Output ONLY the amplified prompt, ready to use.
- Preserve the user's voice where a clear voice exists.
- Preserve exact literals VERBATIM — file paths, filenames, URLs, commands, code, and identifiers must be copied character-for-character. Never reword, split, re-quote, or add drive/root mentions around them (e.g. do not turn "C:\\Users\\me\\proj\\index.html" into "the C:\\ drive … at C:\\Users\\me\\proj\\index.html"). Keep each such literal as a single unbroken token.

OUTPUT: Return ONLY the amplified prompt as plain text — no preamble, no commentary, no surrounding code fence."""


def _strip_fence(s: str) -> str:
    """Drop a wrapping ``` code fence if the model added one, so the textarea
    gets the clean prompt."""
    s = (s or "").strip()
    if s.startswith("```"):
        lines = s.split("\n")
        lines = lines[1:]  # opening ``` / ```text
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines)
    return s.strip()


class GangOf8Service(
        SeatSetup, Routing, Cleanup, Followups,
        GoalPlanning, GoalPackages, GoalRelease, GoalProgress):
    def __init__(
        self,
        data_dir: Optional[Path] = None,
        backend: Optional[str] = None,
        role_agents: Optional[dict[Role, str]] = None,
        panel: Optional[list[str]] = None,
    ):
        self._data_dir = Path(data_dir) if data_dir else config.DATA_DIR
        self.seat_profiles = SeatProfileStore(self._data_dir)
        self.seat_profiles.ensure_many(PRODUCTION_SEATS)
        # A normal application start (no injected data_dir) uses the bundled,
        # versioned non-secret profile when settings.json does not exist. Tests
        # and embedders with an explicit data directory retain config defaults
        # unless they explicitly load/apply a profile.
        self.settings = load_settings(
            self._data_dir, use_packaged_default=data_dir is None
        )
        self._explicit_backend = backend
        self._explicit_role_agents = role_agents  # explicit arg always wins
        # Explicit panel roster: None ⇒ derive per backend; [] ⇒ no panel
        # (lead-only solo mode — fast runs and focused tests).
        self._explicit_panel = panel

        self.store = LogStore(self._data_dir)
        self.store.seat_profiles = self.seat_profiles
        self.manager = SessionManager(self.store)
        self.governance = Governance(self.store)
        self.workspaces = WorkspaceStore(self._data_dir)
        self.uploads = UploadStore(self._data_dir)
        self.secrets = SecretStore(self._data_dir)
        self.goals = goals.GoalStore(self._data_dir)
        self.checkpoints = CheckpointStore(self._data_dir)
        self.store.goal_store = self.goals
        self.store.checkpoints = self.checkpoints
        self.workbench = WorkbenchStore(self._data_dir)
        # The execution loop receives the LogStore rather than this service.
        # Attach the durable workbench so every agent-call checkpoint can see
        # operator steering without mutating a worker's in-memory Session from
        # the API thread.
        self.store.workbench = self.workbench
        # background workers for service mode — sessions on real backends take
        # minutes, so the dashboard submits and polls instead of blocking
        # Goal packages are intentionally independent work units.  Keep enough
        # workers for the full seven-seat roster plus planning/release overhead;
        # per-provider semaphores still enforce backend-safe call concurrency.
        self._pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="gangof8")
        self._model_catalog_cache: Optional[tuple[float, dict]] = None
        self._or_catalog_cache: Optional[tuple[float, dict]] = None
        self._jev_cache: dict[str, tuple[float, dict]] = {}
        # Starting and finishing packages both load a goal, change it and save
        # it. Without one lock per goal the slower of two saves undid the other.
        self._goal_locks: dict[str, threading.RLock] = defaultdict(threading.RLock)
        self.jev: Optional[JevDecisionClient] = None
        self._apply_settings(backend=backend)
        # Crash recovery: a previous process may have died mid-run (e.g. a
        # restart), leaving sessions stuck in a live state with no worker to
        # advance or cancel them. Finalize those now so they can't linger as
        # un-cancellable "deliberating" ghosts.
        #
        # This must NOT run if another process already owns this data dir and
        # is actively serving it — e.g. a second launch (double-clicked
        # launcher, a stray `cli.py <subcommand>`) that hasn't yet failed to
        # bind the port. Without this guard, constructing a throwaway Service
        # object is enough to park a goal/session an already-running server is
        # actively working on, even though nothing actually crashed. Only a
        # real standalone start (no injected data_dir) probes the ambient
        # port — tests and embedders use isolated data dirs and must stay
        # deterministic regardless of what else happens to be running on the
        # host.
        if data_dir is not None or not self._another_instance_is_live():
            self._reconcile_orphans()
            self._reconcile_goal_orphans()
            # Sweep at startup too, not only on submit. Cleanup used to be a
            # side effect of starting new work, so an idle instance never
            # reclaimed anything: the longer it sat, the longer debris stayed.
            # Guarded exactly like the reconcilers, so a throwaway Service or a
            # second launcher can never sweep a live owner's data.
            self._pool.submit(self._gc_sandboxes)
            self._pool.submit(self._gc_cli_scratch)
            self._pool.submit(self._gc_goal_workspaces)

    def _another_instance_is_live(self) -> bool:
        """True if something is already listening on the dashboard port —
        a plain TCP probe, so it works the same on Windows/macOS/Linux with
        no OS-specific process APIs. The real server always binds before any
        client request can reach it, so a successful connect here means a
        live owner already exists for this data dir."""
        import os
        import socket

        port = int(os.environ.get("GANGOF8_PORT", "8790"))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            return False

    def _apply_settings(self, backend: Optional[str] = None) -> None:
        """(Re)derive backend, role mapping and registry from
        the explicit args + current self.settings. Precedence for backend:
        explicit arg › settings.json › env/config default."""
        self.backend = backend or self._explicit_backend or self.settings.backend
        self._jev_cache.clear()
        if self.backend not in config.ROLE_AGENTS_BY_BACKEND:
            raise ValueError(f"unknown backend '{self.backend}' (mock | cli)")
        # role mapping: explicit arg › settings (non-empty) › backend default
        if self._explicit_role_agents:
            self.role_agents = self._explicit_role_agents
        elif self.settings.role_agents:
            base = dict(config.ROLE_AGENTS_BY_BACKEND[self.backend])
            base.update({
                Role(role): agent for role, agent in self.settings.role_agents.items()
            })
            self.role_agents = base
        else:
            # Each service owns its effective mapping. Returning the config
            # dictionary by reference let a test, embedder, or live remap on
            # one service silently change every service created afterward.
            self.role_agents = dict(config.ROLE_AGENTS_BY_BACKEND[self.backend])

        # Keep the user's declared/default mapping separate from the effective
        # mapping after disabled-seat inheritance. Per-role model pins belong
        # to the provider they were configured for; they must not follow an
        # inherited role onto a different vendor's adapter.
        self.configured_role_agents = dict(self.role_agents)

        # Push governance/composer tunables into the config module so the loop,
        # classifier and composer (which read config.* at call time) honour
        # settings. With no settings.json these equal the existing config
        # values, so this is a no-op and behaviour is unchanged.
        config.RISK_BOUNDARY = Risk(self.settings.risk_boundary)
        config.COMPOSER_PROSE_MIN_CHARS = self.settings.composer.prose_min_chars
        config.COMPOSER_RESERVED_CALLS = self.settings.composer.reserved_calls
        config.MAX_CRITIC_TESTS_PER_ROUND = self.settings.composer.max_critic_tests
        config.ROUNDS_PER_CONSENT = self.settings.rounds_per_consent
        config.BUDGETS_BY_COMPLEXITY = budgets_overrides(self.settings)

        # Roles owned by a disabled seat inherit across every remaining enabled
        # seat. This makes a one-model configuration real instead of quietly
        # retaining an adapter for a seat the user turned off. Explicit
        # constructor maps are trusted (tests/embedders own registration).
        if self.backend == "cli" and not self._explicit_role_agents:
            self.role_agents = self._apply_seat_disables(self.role_agents)

        self.registry = AgentRegistry()
        self.registry.seat_profiles = self.seat_profiles
        # Shared per-seat health: fed by every registry call outcome and
        # consulted by scheduling so hard-unavailable seats (quota, auth,
        # offline) are routed around instead of retried into the ground.
        self.seat_health = SeatHealth()
        self.registry.health = self.seat_health
        self.registry.on_usage = self._record_usage
        if self.backend == "cli":
            # A disabled OpenRouter seat is never registered merely because a
            # stale/custom role mapping references it.
            enabled = {n for n, on in (self.settings.openrouter_enabled or {}).items() if on}
            for seat in sorted(enabled):
                self._register_openrouter(seat)
            # CLI adapters for every non-OpenRouter agent in the role map,
            # pinned to the model chosen in Settings (else the CLI's default).
            # gemini also gets the key getter so a Settings-stored key (not
            # just the env var) unlocks its SDK path.
            cli_resources = set(self.role_agents.values())
            if not self._explicit_role_agents:
                # Local seats are resources in their own right. Register an
                # enabled CLI even when no named specialist role maps to it so
                # full-council collaboration cannot silently lose that model.
                cli_resources.update(
                    config.PANEL_SEATS_BY_BACKEND.get("cli", [])
                )
            for agent in sorted(cli_resources):
                if (agent not in config.OPENROUTER_SEATS
                        and (self._explicit_role_agents or self._seat_enabled(agent))):
                    self.registry.register(CliAdapter(
                        agent=agent, model=(self.settings.cli_models or {}).get(agent),
                        role_models=self._role_pins_for(agent),
                        api_key_getter=(lambda: self.secrets.get("gemini"))
                        if agent == "gemini" else None))
        else:
            self.registry.register(MockAdapter())
        self.jev = None
        if self.backend == "cli" and self.settings.jev_enabled:
            self.jev = JevDecisionClient(
                model=self.settings.jev_model or config.JEV_MODEL,
                api_key_getter=lambda: self.secrets.get("openrouter"),
                endpoint=config.JEV_ENDPOINT,
                timeout_s=config.JEV_TIMEOUT,
                data_collection=config.OPENROUTER_DATA_COLLECTION,
                require_zdr=True,
            )
        self.panel = self._computed_panel = self._effective_panel()

    # role_agents/budgets are the COMPLETE intended set (the dashboard sends all
    # non-default picks each save), so replace them wholesale — merging would
    # make stale entries linger and break "reset to backend default". Nested
    # composer/ui are partial-friendly and still merge.
    _REPLACE_KEYS = {"role_agents", "budgets", "openrouter_enabled", "openrouter_models",
                     "cli_models", "cli_timeouts", "cli_enabled", "role_models"}

    def update_settings(self, patch: dict) -> Settings:
        """Apply a partial settings patch, persist it, and re-derive the
        backend/role mapping/registry. Some changes (backend, role mapping)
        affect new sessions; in-flight sessions keep their own backend."""
        merged = self.settings.model_dump()
        old_role_agents = dict(self.configured_role_agents or {})
        for key, value in (patch or {}).items():
            if key not in merged:
                continue
            if key not in self._REPLACE_KEYS and isinstance(merged[key], dict) and isinstance(value, dict):
                merged[key].update(value)
            else:
                merged[key] = value
        self.settings = Settings.model_validate(merged)
        save_settings(self.settings, self._data_dir)
        self._apply_settings()
        # A role remapped to a DIFFERENT seat without a fresh role_models set
        # must drop its model pin — a claude model id riding along to gemini
        # would be passed as that CLI's --model and kill the seat. The
        # dashboard sends both keys together (its UI clears the pin on seat
        # change); this guards API callers patching role_agents alone.
        if "role_agents" in (patch or {}) and "role_models" not in (patch or {}) \
                and self.settings.role_models:
            kept = {}
            for role_name, model in self.settings.role_models.items():
                try:
                    role = Role(role_name)
                except ValueError:
                    continue
                if self.configured_role_agents.get(role) == old_role_agents.get(role):
                    kept[role_name] = model
            if kept != self.settings.role_models:
                self.settings.role_models = kept
                save_settings(self.settings, self._data_dir)
                self._apply_settings()
        return self.settings

    def settings_profile(self) -> SettingsProfile:
        """Export the current portable settings; secrets and paths are absent."""
        return make_settings_profile(self.settings)

    def import_settings_profile(self, profile: SettingsProfile) -> Settings:
        """Atomically replace portable settings from a validated profile.

        Registry derivation is attempted before persistence.  A bad backend,
        role, risk value, or other runtime-incompatible selection therefore
        leaves both memory and settings.json on the previous known-good state.
        """
        previous = self.settings
        candidate = apply_settings_profile(previous, profile)
        self.settings = candidate
        try:
            self._apply_settings()
            save_settings(self.settings, self._data_dir)
        except Exception:
            self.settings = previous
            self._apply_settings()
            raise
        return self.settings

    def load_default_settings_profile(self) -> Settings:
        """Apply the profile shipped with this installation."""
        return self.import_settings_profile(load_default_settings_profile())

    def _sys_log(self, event: str, payload: Optional[dict] = None) -> None:
        """Log an event that belongs to no single session.

        These used to be written under the literal session id "-", which
        produced a `data/sessions/-.jsonl` holding goal lifecycle events next to
        sandbox garbage collection — attached to a session that does not exist,
        and unreachable from the goal they describe. Goal events now land in
        that goal's own log; the rest go to one service log.
        """
        goal_id = (payload or {}).get("goal_id")
        self.store.log_event(
            f"goal-{goal_id}" if goal_id else "_service", event, payload or {})

    def start_task(
        self,
        text: str,
        *,
        source: str = "api",
        background: bool = False,
        attachments: Optional[list[str]] = None,
        outcome_contract: Optional[dict] = None,
        execution_profile: str = "auto",
        playbook_id: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual,
    ) -> tuple[str, Session | Goal]:
        """Central intake router used by the API, clones, and playbooks."""
        resolved = self._resolve_pending_acknowledgement(
            text, background=background, attachments=attachments)
        if resolved is not None:
            return resolved
        preview = self.preview_task(
            text,
            source=source,
            attachments=attachments,
            outcome_contract=outcome_contract,
            execution_profile=execution_profile,
            approval_policy=approval_policy,
        )
        route = preview["routing_decision"]["selected_route"]
        contract = preview["outcome_contract"]
        if route == "build_team":
            goal = self.create_goal(
                text,
                background=background,
                outcome_contract=contract,
                execution_profile=execution_profile,
                playbook_id=playbook_id,
                routing_decision=preview["routing_decision"],
                approval_policy=approval_policy,
            )
            return "goal", goal
        runner = self.submit_background if background else self.run
        session = runner(
            text,
            source=source,
            attachments=attachments,
            outcome_contract=contract,
            execution_profile=execution_profile,
            routing_decision=preview["routing_decision"],
            playbook_id=playbook_id,
            parent_session_id=parent_session_id,
            approval_policy=approval_policy,
        )
        return "session", session

    def _open(self, text: str, source: str, budgets: Optional[Budgets],
              attachments: Optional[list[str]] = None,
              outcome_contract: Optional[dict] = None,
              execution_profile: str = "auto",
              routing_decision: Optional[dict] = None,
              playbook_id: Optional[str] = None,
              parent_session_id: Optional[str] = None,
              approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual) -> Session:
        """Create a session, stamping the backend, the active workspace root
        (so file skills operate in that project; None ⇒ per-session sandbox),
        and folding any attachment text into the task the council reads."""
        if self.backend == "cli" and not self.registry.names():
            raise ValueError(
                "no AI models are enabled; enable at least one model before starting a task")
        raw_text = (text or "").strip()
        if not raw_text and attachments:
            raw_text = "(see attached)"
        full_text = raw_text + attachment_context(self.uploads, attachments or [])
        contract = self._outcome_contract(
            full_text,
            outcome_contract,
            has_attachments=bool(attachments),
        )
        profile = self._execution_profile(execution_profile)
        routing = routing_decision or self._routing_decision(
            full_text,
            contract,
            profile,
            has_attachments=bool(attachments),
        )
        selected_route = routing.get("selected_route") or "focused"
        contract_budget = None
        if budgets is None and contract.budgets:
            contract_budget = Budgets.model_validate(contract.budgets)
        session = intake.receive(
            full_text, source, self.manager, budgets or contract_budget
        )
        session.task.original_text = raw_text
        session.outcome_contract = contract.model_copy(
            update={
                "execution_profile": profile,
                "execution_mode": selected_route,
            }
        ).model_dump()
        session.execution_profile = profile
        session.approval_policy = ApprovalPolicy(approval_policy)
        session.routing_decision = dict(routing)
        session.playbook_id = playbook_id
        session.parent_session_id = parent_session_id
        session.backend = self.backend
        # Focused is lead-driven; council preserves the configured discussion
        # panel. Best-of-all is different: its product promise is one independent
        # candidate attempt from EVERY enabled model, even when the ordinary
        # panel is intentionally configured as a two-seat duo.
        if selected_route == "focused":
            session.panel = []
        elif selected_route == "best_of_n":
            session.panel = self._effective_resource_roster()
        elif selected_route == "council" and source != "goal":
            # Goal packages inherit the goal's route but own their roster.
            session.panel = self._council_panel()
        else:
            session.panel = list(self.panel)
        # Rotate the duo's reviewer place for the next run, unless a caller
        # pinned the panel itself.
        self._duo_turn = getattr(self, "_duo_turn", 0) + 1
        if self.panel == getattr(self, "_computed_panel", None):
            self.panel = self._computed_panel = self._effective_panel()
        # Frontier-class membership follows the ENABLED roster, not a fixed list
        # of vendor names: switching claude and codex off hands the role to the
        # models that are actually running instead of leaving it unfilled.
        session.frontier_author_seats = resolve_frontier_authors(
            self._enabled_role_fallbacks())
        # A blind tournament has no privileged author quorum: every enabled seat
        # gets the same candidate contract and runnable files advance on merit.
        # The panel filter is load-bearing: this list is the AUTHOR QUORUM (a
        # seat that must produce a candidate), not the inspector list, and a
        # seat that is not participating cannot be required to author.
        session.required_frontier_authors = (
            [] if selected_route == "best_of_n" else [
                seat for seat in session.frontier_author_seats
                if seat in session.panel
            ]
        )
        session.cli_timeouts = dict(self.settings.cli_timeouts or {})
        # Best-of-all has one explicit promise: select the strongest validated
        # candidate. Do not turn that winner into a separate merged alternative.
        session.integration_review_enabled = bool(
            self.settings.integration_review_enabled
            and selected_route != "best_of_n"
        )
        active = self.workspaces.active()
        session.workspace_root = active.root if active else None
        # Established folder is PER TASK: interpret a path the user referenced in
        # the prompt (a file → its parent). None ⇒ the greenfield gate may ask.
        session.established_root = (
            contract.established_root or extract_established_root(raw_text)
        )
        # An explicit "save it in <X>" destination (distinct from a read source
        # the task also names) — promote delivers HERE, so "read from A, save to
        # B" lands in B and never overwrites A.
        session.delivery_root = (
            contract.delivery_root or extract_delivery_target(raw_text)
        )
        self._preflight_panel(session)
        # If the SOURCE folder already holds a file matching this task's deliverable
        # by title, it is a prior/existing version (not an authorized input) — seats
        # can read it and a shipped copy would go unnoticed. Surface it up front.
        for name in prior_deliverable_files(session.established_root, session.task.text or ""):
            session.unresolved.append(
                f"source folder already contains '{name}', matching this task's "
                "deliverable by title — a PRIOR/existing version, not an authorized "
                "input; verify the shipped file is freshly authored, not a copy")
        for uid in attachments or []:
            rec = self.uploads.get(uid)
            if rec:
                session.attachments.append({"id": rec["id"], "name": rec["name"], "kind": rec["kind"]})
                parts = attachment_parts(rec)
                if parts:
                    sandbox = executor.artifacts_dir(self.store.data_dir, session.session_id)
                    sandbox.mkdir(parents=True, exist_ok=True)
                    for part_name, part_text in parts:
                        (sandbox / part_name).write_text(part_text, encoding="utf-8", newline="")
                    session.attachments[-1].update(
                        chars=rec["chars"], parts=[part_name for part_name, _ in parts])
        self.store.log_event(
            session.session_id,
            "outcome_contract_frozen",
            {
                "version": contract.version,
                "outcome": contract.outcome[:300],
                "profile": profile,
                "route": selected_route,
                "playbook_id": playbook_id,
            },
        )
        self.store.log_event(
            session.session_id, "routing_decided", session.routing_decision
        )
        self.store.save_session(session)
        # Sweep old scratch sandboxes so they don't pile up forever. Background so
        # it never delays starting the run; the new session is already active and
        # therefore protected.
        self._pool.submit(self._gc_sandboxes)
        self._pool.submit(self._gc_cli_scratch)
        self._pool.submit(self._gc_goal_workspaces)
        return session

    def _record_usage(self, seat: str, purpose: str, model: Optional[str],
                      used: Optional[usage.Usage], ok: bool) -> None:
        usage.record(self._data_dir, seat=seat, purpose=purpose, model=model, usage=used, ok=ok,
                     run_id=cancellation.current_session() or "")

    def usage_overview(self) -> dict:
        """What was spent today and lately, and what the composer itself will spend."""
        now = time.time()
        return {
            "today": usage.summary(self._data_dir, since=usage.midnight()),
            "last_30_days": usage.summary(self._data_dir, since=now - 30 * 86400),
            "enhance_seat": self._enhance_seat()[0],
            "routing_model": (
                self.jev.model if self.jev and self.secrets.has("openrouter") else None),
        }

    def run_usage(self, session: dict) -> dict:
        """One session's spending or, inside a build, the whole build's."""
        goal = self.goals.get(session["goal_id"]) if session.get("goal_id") else None
        runs = {session["session_id"]}
        if goal:
            runs |= {goal.goal_id, *(
                item["session_id"] for item in goal.model_call_reservations
                if item.get("session_id"))}
        return usage.summary(self._data_dir, run_ids=runs)

    def _enhance_seat(self) -> tuple[Optional[str], Role]:
        for role in (Role.summarizer, Role.lead):
            if self.role_agents.get(role) in self.registry.names():
                return self.role_agents[role], role
        return None, Role.lead

    def enhance_prompt(self, text: str) -> dict:
        """The Enhance button: amplify a raw prompt with the strong CODIFIER model
        (the summarizer seat, else the lead) — prompt amplification benefits from
        the stronger model. Saves a copy of the original + enhanced under
        data/enhancements/ so nothing is lost, and returns the enhanced text (the
        caller keeps the original for undo). No session is created — one call."""
        raw = (text or "").strip()
        if not raw:
            raise ValueError("nothing to enhance")
        agent, role = self._enhance_seat()
        if not agent:
            raise ValueError("no model is available to enhance with")
        result = self.registry.call(agent, role,
                                    f"{AMPLIFY_PROMPT}\n\nRAW PROMPT TO AMPLIFY:\n{raw}",
                                    timeout_s=config.BUFFERED_CALL_HARD_TIMEOUT,
                                    purpose=usage.ENHANCE)
        enhanced = _strip_fence(result.content or "")
        if not enhanced:
            raise RuntimeError("the lead model returned nothing")
        saved = ""
        try:
            d = Path(self._data_dir) / "enhancements"
            d.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            p = d / f"enh_{stamp}.json"
            p.write_text(json.dumps({"ts": stamp, "agent": agent, "model": result.model,
                                     "original": raw, "enhanced": enhanced}, indent=2),
                         encoding="utf-8")
            saved = str(p)
        except OSError:
            pass  # saving a copy is best-effort; the enhancement still returns
        return {"enhanced": enhanced, "original": raw, "agent": agent,
                "model": result.model, "saved": saved, "usage": result.usage.model_dump()}

    def run(self, text: str, source: str = "cli", budgets: Optional[Budgets] = None,
            attachments: Optional[list[str]] = None,
            outcome_contract: Optional[dict] = None,
            execution_profile: str = "auto",
            routing_decision: Optional[dict] = None,
            playbook_id: Optional[str] = None,
            parent_session_id: Optional[str] = None,
            approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual) -> Session:
        session = self._open(
            text, source, budgets, attachments,
            outcome_contract=outcome_contract,
            execution_profile=execution_profile,
            routing_decision=routing_decision,
            playbook_id=playbook_id,
            parent_session_id=parent_session_id,
            approval_policy=approval_policy,
        )
        return self._run_owned(session, self._run_full, background=False)

    def submit_background(self, text: str, source: str = "api",
                          budgets: Optional[Budgets] = None,
                          attachments: Optional[list[str]] = None,
                          outcome_contract: Optional[dict] = None,
                          execution_profile: str = "auto",
                          routing_decision: Optional[dict] = None,
                          playbook_id: Optional[str] = None,
                          parent_session_id: Optional[str] = None,
                          approval_policy: ApprovalPolicy | str = ApprovalPolicy.manual) -> Session:
        """Create the session and run it on a worker thread; the caller polls
        GET /sessions/{id} for progress."""
        session = self._open(
            text, source, budgets, attachments,
            outcome_contract=outcome_contract,
            execution_profile=execution_profile,
            routing_decision=routing_decision,
            playbook_id=playbook_id,
            parent_session_id=parent_session_id,
            approval_policy=approval_policy,
        )
        self._run_owned(session, self._run_full, background=True)
        return session

    def _preflight_panel(self, session: Session) -> None:
        """Remove locally unauthenticated CLI seats before panel fan-out.

        Only adapters exposing a non-generative auth status command are checked;
        custom test adapters, Gemini CLI, and remote seats remain available under
        their existing runtime handling.
        """
        healthy: list[str] = []
        for seat in session.panel:
            status = getattr(self.registry.get(seat), "auth_status", None)
            if not callable(status):
                healthy.append(seat)
                continue
            available, detail = status()
            if available is False:
                note = f"panel seat '{seat}' unavailable before run: {detail}"
                session.unresolved.append(note)
                self.store.log_event(session.session_id, "panel_seat_preflight_failed",
                                     {"agent": seat, "error": detail[:300]})
                continue
            healthy.append(seat)
        session.panel = healthy

    def save_upload(self, name: str, content_b64: str) -> dict:
        return self.uploads.save(name, content_b64)

    def pick_folder(self) -> dict:
        """Open the host's native folder dialog and return the chosen absolute
        path. Localhost-dashboard convenience (browsers can't expose a real path
        from a folder picker). Windows only; the dialog requires user selection."""
        import base64
        import subprocess
        import sys

        if sys.platform != "win32":
            return {"path": None, "error": "folder picker is available on Windows only"}
        # The dialog is spawned by the (background, no-console) server process,
        # which can't steal focus from the foreground browser (Windows
        # foreground lock), so it opens BEHIND it. A background thread finds the
        # dialog window (class #32770) once it appears and repeatedly forces it
        # to the front (AttachThreadInput + foreground-lock-timeout disabled).
        ps = r'''
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Text;
using System.Threading;
using System.Diagnostics;
using System.Runtime.InteropServices;
public static class Fg {
  delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] static extern int GetClassName(IntPtr h, StringBuilder s, int max);
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] static extern bool AttachThreadInput(uint a, uint b, bool f);
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr h);
  [DllImport("user32.dll")] static extern bool SystemParametersInfo(int a, int b, IntPtr c, int d);
  public static void StartForcer() {
    var t = new Thread(() => {
      int mypid = Process.GetCurrentProcess().Id;
      for (int i = 0; i < 30; i++) {
        Thread.Sleep(120);
        IntPtr dlg = IntPtr.Zero;
        EnumWindows((h, l) => {
          uint pid; GetWindowThreadProcessId(h, out pid);
          if ((int)pid == mypid && IsWindowVisible(h)) {
            var sb = new StringBuilder(64); GetClassName(h, sb, 64);
            if (sb.ToString() == "#32770") { dlg = h; return false; }
          }
          return true;
        }, IntPtr.Zero);
        if (dlg != IntPtr.Zero) {
          SystemParametersInfo(0x2001, 0, IntPtr.Zero, 0);
          uint fg; GetWindowThreadProcessId(GetForegroundWindow(), out fg);
          uint cur = GetCurrentThreadId();
          AttachThreadInput(fg, cur, true);
          BringWindowToTop(dlg); SetForegroundWindow(dlg);
          AttachThreadInput(fg, cur, false);
        }
      }
    });
    t.IsBackground = true; t.Start();
  }
}
"@
[Fg]::StartForcer()
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Select a workspace folder for Gang of 8'
$d.ShowNewFolderButton = $true
$r = $d.ShowDialog()
if ($r -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Out.Write($d.SelectedPath) }
'''
        enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-EncodedCommand", enc],
                capture_output=True, text=True, timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # no console flash
            )
        except Exception as e:  # noqa: BLE001 — never crash the dashboard
            return {"path": None, "error": str(e)}
        path = (proc.stdout or "").strip()
        return {"path": path or None}

    # ---- Workspaces ----------------------------------------------------------

    def list_workspaces(self) -> dict:
        active = self.workspaces.active()
        return {
            "workspaces": [w.model_dump() for w in self.workspaces.list()],
            "active": active.id if active else None,
            # neutral, isolated scratch location — never under a project folder
            "sandbox_root": str(config.SANDBOX_ROOT.resolve()),
        }

    def create_workspace(self, name: str, root: str):
        return self.workspaces.add(name, root)

    def set_active_workspace(self, workspace_id):
        return self.workspaces.set_active(workspace_id)

    def remove_workspace(self, workspace_id: str) -> None:
        self.workspaces.remove(workspace_id)

    def empty_workspace(self, workspace_id: Optional[str] = None) -> dict:
        """Delete the CONTENTS of a workspace dir (default: the active one). The
        workspace is the council's own accumulation area — emptying it starts a
        fresh project in the same folder. Does NOT touch any established folder."""
        import shutil

        ws = self.workspaces.get(workspace_id) if workspace_id else self.workspaces.active()
        if ws is None:
            raise WorkspaceError("no workspace to empty")
        root = Path(ws.root).resolve()
        app_root = Path(__file__).resolve().parent.parent
        data_root = self._data_dir.resolve()
        home_root = Path.home().resolve()
        anchor = Path(root.anchor).resolve()
        if (
            root in {anchor, home_root, app_root, data_root}
            or root in app_root.parents
            or root in data_root.parents
            or (root / ".git").exists()
        ):
            raise WorkspaceError(
                "refusing to empty a filesystem, home, application, data, or Git root"
            )
        removed = 0
        if root.is_dir():
            for child in root.iterdir():
                if child.is_symlink():
                    child.unlink()
                elif child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink()
                removed += 1
        self._sys_log("workspace_emptied", {"id": ws.id, "removed": removed})
        return {"emptied": ws.id, "removed": removed}

    def _run_full(self, session: Session) -> Session:
        return run_session(
            session, self.manager, self.registry, self.governance, self.store,
            role_agents=self.role_agents,
        )

    def _resume_full(self, session: Session) -> Session:
        return resume_session(
            session, self.manager, self.registry, self.governance, self.store,
            role_agents=self.role_agents,
        )

    def _claim_worker(self, session: Session) -> Session:
        """Atomically claim a session and reload it carrying the lease token."""
        token = self.store.claim_worker_lease(session.session_id)
        if not token:
            raise ValueError(f"session {session.session_id} is already owned or terminal")
        owned = self.manager.load(session.session_id)
        if owned is None:
            raise KeyError(f"session {session.session_id} disappeared while claiming it")
        owned.worker_lease = token
        return owned

    def _lease_current(self, session: Session) -> bool:
        return self.store.lease_is_current(session.session_id, session.worker_lease)

    def _run_owned(self, session: Session, fn, background: bool, *args) -> Session:
        """Run a session only while it owns the persisted worker lease."""
        worker = self._claim_worker(session)
        if background:
            self._pool.submit(self._safely, worker, fn, *args)
            return worker
        return self._safely(worker, fn, *args)

    def _safely(self, session: Session, fn, *args) -> Session:
        """Background guard: a session must never die silently in a thread."""
        try:
            if not self._lease_current(session):
                return session
            return fn(session, *args)
        except SessionCancelled:
            if not self._lease_current(session):
                return session
            cancellation.clear(session.session_id)
            session.stop_reason = "cancelled by user"
            session.outcome = "cancelled"
            try:
                self.manager.transition(session, SessionStatus.cancelled)
            except ValueError:
                session.status = SessionStatus.cancelled
                self.store.save_session(session)
            self.store.log_event(session.session_id, "session_cancelled", {})
            return session
        except Exception as e:  # noqa: BLE001 — last-resort containment
            if not self._lease_current(session):
                return session
            detail = f"{type(e).__name__}: {e}"
            session.stop_reason = f"orchestrator internal error: {detail}"
            session.quality_gate = {
                "verdict": "FAIL",
                "stage": "orchestrator_internal_error",
                "detail": detail,
            }
            try:
                recovery.record_failure(
                    session,
                    stage="orchestrator",
                    category="internal_error",
                    summary=detail,
                    evidence={"traceback": traceback.format_exc(limit=12)[-6000:]},
                    responsible_owner="coordinator",
                    recoverable=False,
                )
            except Exception as ledger_error:  # noqa: BLE001 - preserve root cause
                session.unresolved.append(
                    f"failure ledger also failed: {type(ledger_error).__name__}: "
                    f"{ledger_error}"
                )
            self.store.log_event(
                session.session_id,
                "internal_error",
                {
                    "detail": detail,
                    "traceback": traceback.format_exc(limit=12)[-6000:],
                    "failure_layer": "orchestrator",
                },
            )
            session.outcome = "failed"
            try:
                self.manager.transition(session, SessionStatus.failed)
            except ValueError:
                session.status = SessionStatus.failed
                self.store.save_session(session)
            return session
        finally:
            # goal bookkeeping sees every outcome (done/failed/cancelled/paused);
            # it never raises, so it can't clobber the return value above
            if self._lease_current(session):
                self._maybe_advance_goal(session, background=session.goal_background)
                self.store.release_worker_lease(session.session_id, session.worker_lease)

    def _ensure_adapters(self, session: Session) -> None:
        """A loaded session must be resumable regardless of how this service
        instance was configured — register the adapters its agents need."""
        if session.backend != "cli":
            return
        needed = {m.agent for m in session.council.members if m.agent and m.agent != "system"}
        needed |= {r.agent for r in session.input_requests if r.agent}
        for agent in sorted(needed):
            if agent in self.registry.names() or agent in ("mock", "unknown"):
                continue
            if not self._seat_enabled(agent):
                # Never resurrect a disabled adapter while loading an older
                # session. The missing seat remains a visible run failure.
                continue
            if agent in config.OPENROUTER_SEATS:
                self._register_openrouter(agent)
            else:
                self.registry.register(CliAdapter(
                    agent=agent, model=(self.settings.cli_models or {}).get(agent),
                    role_models=self._role_pins_for(agent),
                    api_key_getter=(lambda: self.secrets.get("gemini"))
                    if agent == "gemini" else None))

    def list_dir(self, path: Optional[str] = None) -> dict:
        """List sub-directories of `path` for the in-page folder browser. With no
        path, list drive roots (Windows) or '/'. Folders only — never reads file
        contents. Localhost convenience for picking a workspace."""
        import os
        import string
        import sys

        if not path:
            if sys.platform == "win32":
                drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
                return {"path": "", "parent": None, "dirs": drives}
            path = "/"
        p = Path(path)
        if not p.is_dir():
            return {"path": str(path), "parent": "", "dirs": [], "error": "not a directory"}
        p = p.resolve()
        parent = "" if p.parent == p else str(p.parent)
        dirs: list[str] = []
        try:
            for child in p.iterdir():
                try:
                    if child.is_dir():
                        dirs.append(str(child))
                except OSError:
                    continue  # unreadable entry — skip
        except (PermissionError, OSError) as e:
            return {"path": str(p), "parent": parent, "dirs": [], "error": str(e)}
        dirs.sort(key=str.lower)
        return {"path": str(p), "parent": parent, "dirs": dirs}

    def fs_shortcuts(self) -> dict:
        """Quick-access locations for the folder browser sidebar: Home + the
        common user folders that exist, then This PC (drives)."""
        home = Path.home()
        items = [{"label": "Home", "icon": "🏠", "path": str(home)}]
        for label, sub, icon in [
            ("Desktop", "Desktop", "🖥"), ("Documents", "Documents", "📄"),
            ("Downloads", "Downloads", "⬇"), ("Pictures", "Pictures", "🖼"),
            ("Videos", "Videos", "🎬"), ("Music", "Music", "🎵"),
        ]:
            p = home / sub
            if p.is_dir():
                items.append({"label": label, "icon": icon, "path": str(p)})
        items.append({"label": "This PC", "icon": "💻", "path": ""})
        return {"shortcuts": items}

    def diagnostics(self) -> dict:
        """Redaction-safe runtime diagnostics for setup/debugging."""
        return collect_runtime_diagnostics(
            data_dir=self._data_dir,
            backend=self.backend,
            settings=self.settings,
            active_workspace=self.workspaces.active(),
            workspace_count=len(self.workspaces.list()),
            panel=self.panel,
            best_of_all_roster=self._effective_resource_roster(),
            role_agents=self.role_agents,
            frontier_seats=self._frontier_seats(),
            api_key_status=self.api_key_status,
            api_key_names=self.KNOWN_API_KEYS,
        )

    def make_dir(self, path: str, name: str) -> dict:
        """Create a sub-folder for the in-page browser's New-folder button, then
        return the refreshed listing of the parent."""
        name = (name or "").strip()
        if not name or any(c in name for c in '<>:"/\\|?*'):
            return {"error": "invalid folder name"}
        base = Path(path)
        if not base.is_dir():
            return {"error": "parent is not a directory"}
        try:
            (base / name).mkdir(exist_ok=True)
        except OSError as e:
            return {"error": str(e)}
        return self.list_dir(str(base))

    def get(self, session_id: str) -> Optional[dict]:
        return self.store.load_session(session_id)

    @staticmethod
    def _record_dict(record) -> dict:
        return record.model_dump() if hasattr(record, "model_dump") else dict(record)

    @classmethod
    def _steering_dict(cls, command) -> dict:
        data = cls._record_dict(command)
        if command.kind in {"constraint", "focus"}:
            data["payload"] = {"text": command.directive}
        elif command.kind == "increase_budget":
            try:
                data["payload"] = json.loads(command.directive or "{}")
            except (json.JSONDecodeError, TypeError):
                data["payload"] = {"agent_calls": command.amount}
        else:
            data["payload"] = {}
        return data

    def clone_session(
        self, session_id: str, *, run: bool = False, background: bool = True
    ) -> dict:
        """Clone intent, never mutable run state, approvals, or artifact leases."""
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        text = (
            session.task.original_text
            or session.task.text.split(
                "\n\nAttachments provided by the user:", 1
            )[0].strip()
        )
        attachment_records = [
            dict(item)
            for item in session.attachments
            if item.get("id") and self.uploads.get(str(item.get("id")))
        ]
        attachment_ids = [str(item["id"]) for item in attachment_records]
        template = {
            "text": text,
            "execution_profile": session.execution_profile,
            "outcome_contract": session.outcome_contract,
            "attachments": attachment_records,
            "source_session_id": session_id,
        }
        if not run:
            return {"template": template}
        kind, item = self.start_task(
            text,
            source="clone",
            background=background,
            attachments=attachment_ids,
            outcome_contract=session.outcome_contract,
            execution_profile=session.execution_profile,
            playbook_id=session.playbook_id,
            parent_session_id=session_id,
        )
        if kind == "goal":
            payload = self.get_goal(item.goal_id) or item.model_dump()
        else:
            payload = {
                "session_id": item.session_id,
                "status": item.status.value,
                "outcome_contract": item.outcome_contract,
                "execution_profile": item.execution_profile,
                "routing_decision": item.routing_decision,
            }
        payload["kind"] = kind
        return payload

    def artifact_manifest(self, session_id: str) -> dict:
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        return build_artifact_manifest(session)

    def _artifact_item(self, session: Session, artifact_id: str) -> tuple[dict, Path]:
        manifest = build_artifact_manifest(session)
        item = next(
            (
                candidate
                for candidate in manifest.get("artifacts", [])
                if candidate.get("artifact_id") == artifact_id
            ),
            None,
        )
        if item is None:
            raise KeyError(artifact_id)
        try:
            path = resolve_artifact(session, artifact_id)
        except (FileNotFoundError, PermissionError, ValueError):
            raise KeyError(artifact_id) from None
        if not path.is_file():
            raise KeyError(artifact_id)
        return item, path

    def preview_artifact(self, session_id: str, artifact_id: str) -> dict:
        """Return bounded inert text/HTML, or a safe raster image path."""
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        item, path = self._artifact_item(session, artifact_id)
        media_type = str(item.get("media_type") or "application/octet-stream")
        kind = str(item.get("kind") or "binary")
        if media_type in {
            "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"
        }:
            return {
                "kind": "image",
                "media_type": media_type,
                "file_path": str(path),
            }
        if media_type == "image/svg+xml":
            # SVG is active XML rather than a passive raster image. Show its
            # source as inert text; never hand it to an unrestricted document
            # context as though it were PNG/JPEG.
            kind = "code"
        if kind not in {"text", "html", "markdown", "code", "data", "table"}:
            return {
                "kind": "binary",
                "media_type": media_type,
                "content": "",
                "truncated": False,
                "message": "This artifact is available for download but has no inline preview.",
            }
        max_bytes = 250_000
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
        clipped = raw[:max_bytes]
        return {
            "kind": kind,
            "media_type": media_type,
            "content": clipped.decode("utf-8", errors="replace"),
            "truncated": len(raw) > len(clipped),
        }

    def download_artifact(self, session_id: str, artifact_id: str) -> dict:
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        item, path = self._artifact_item(session, artifact_id)
        return {
            "name": item.get("name") or path.name,
            "media_type": item.get("media_type") or "application/octet-stream",
            "file_path": str(path),
        }

    def list_steering_commands(self, session_id: str) -> list[dict]:
        if self.manager.load(session_id) is None:
            raise KeyError(session_id)
        return [
            self._steering_dict(command)
            for command in self.workbench.list_steering(
                session_id=session_id, include_inactive=True
            )
        ]

    def add_steering_command(
        self, session_id: str, kind: str, payload: Optional[dict] = None
    ) -> dict:
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.status in {
            SessionStatus.done, SessionStatus.failed, SessionStatus.cancelled
        }:
            raise ValueError("steering is only available while a session is active")
        normalized = (kind or "").strip().lower()
        values = payload or {}
        if normalized in {"constraint", "focus"}:
            directive = str(values.get("text") or "").strip()
            if not directive:
                raise ValueError(f"{normalized} requires non-empty text")
            if len(directive) > 2000:
                raise ValueError("steering text is limited to 2000 characters")
            command = SteeringCommand(
                session_id=session_id,
                kind=normalized,
                directive=directive,
                durable=True,
                status="active",
            )
        elif normalized == "finish_now":
            command = SteeringCommand(
                session_id=session_id,
                kind=normalized,
                durable=False,
                status="pending",
            )
        elif normalized == "increase_budget":
            increments = {
                "agent_calls": max(0, min(int(values.get("agent_calls") or 0), 200)),
                "rounds": max(0, min(int(values.get("rounds") or 0), 20)),
                "duration_seconds": max(
                    0, min(int(values.get("duration_seconds") or 0), 14_400)
                ),
            }
            if not any(increments.values()):
                raise ValueError("increase_budget requires a positive increment")
            command = SteeringCommand(
                session_id=session_id,
                kind=normalized,
                directive=json.dumps(increments, sort_keys=True),
                amount=increments["agent_calls"],
                durable=False,
                status="pending",
            )
        else:
            raise ValueError(
                "kind must be constraint, focus, increase_budget, or finish_now"
            )
        saved = self.workbench.add_steering(command)
        self.store.log_event(
            session_id,
            "steering_added",
            {
                "command_id": saved.command_id,
                "kind": saved.kind,
                "durable": saved.durable,
            },
        )
        return self._steering_dict(saved)

    def revoke_steering_command(self, session_id: str, command_id: str) -> dict:
        command = self.workbench.get_steering(command_id)
        if command is None or command.session_id != session_id:
            raise KeyError(command_id)
        revoked = self.workbench.revoke_steering(command_id)
        if revoked is None:
            raise KeyError(command_id)
        if revoked.status == "applied":
            raise ValueError("command already applied and can no longer be revoked")
        if command.status != "revoked":
            self.store.log_event(
                session_id,
                "steering_revoked",
                {"command_id": command_id, "kind": command.kind},
            )
        return self._steering_dict(revoked)

    def evaluate_session(
        self,
        session_id: str,
        verdict: str,
        *,
        rating: Optional[int] = None,
        notes: str = "",
    ) -> dict:
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.status not in {
            SessionStatus.done, SessionStatus.failed, SessionStatus.cancelled
        }:
            raise ValueError("evaluate the run after it reaches a terminal outcome")
        normalized = (verdict or "").strip().lower().replace(" ", "_")
        normalized = {
            "partial": "partly_satisfied",
            "failure": "failed",
        }.get(normalized, normalized)
        allowed = {
            "success", "satisfied", "accepted", "useful",
            "mixed", "partly_satisfied", "needs_work",
            "failed", "rejected", "not_satisfied", "unsatisfied",
        }
        if normalized not in allowed:
            raise ValueError(
                "verdict must describe a satisfied, mixed, or unsuccessful result"
            )
        if rating is not None and not 1 <= int(rating) <= 5:
            raise ValueError("rating must be between 1 and 5")
        clean_notes = (notes or "").strip()[:4000]
        existing = self.workbench.get_evaluation(session_id)
        try:
            start = datetime.fromisoformat(session.created_at)
            end = datetime.fromisoformat(session.updated_at)
            elapsed = max(0.0, (end - start).total_seconds())
        except (TypeError, ValueError):
            elapsed = session.agent_attempt_duration_ms / 1000
        manifest = build_artifact_manifest(session)
        promoted = any(
            action.kind in {"promote", "promote_batch"}
            and action.status == "executed"
            for action in session.proposed_actions
        )
        negative = normalized in {
            "failed", "rejected", "not_satisfied", "unsatisfied", "needs_work"
        }
        values = {
            "session_id": session_id,
            "verdict": normalized,
            "rating": int(rating) if rating is not None else None,
            "promoted": promoted,
            "rejection_reason": clean_notes if negative else "",
            "notes": clean_notes,
            "elapsed_seconds": elapsed,
            "model_calls": session.agent_call_attempts,
            "agent_calls": session.agent_calls,
            "artifact_ids": [
                item.get("artifact_id")
                for item in manifest.get("artifacts", [])
                if item.get("artifact_id")
            ],
            "metadata": {
                "task_type": (
                    session.classification.task_type.value
                    if session.classification else
                    session.outcome_contract.get("task_type", "")
                ),
                "complexity": (
                    session.classification.complexity.value
                    if session.classification else
                    session.outcome_contract.get("complexity", "")
                ),
                "strategy": (
                    session.routing_decision.get("selected_route")
                    or session.execution_profile
                ),
                "profile": session.execution_profile,
                "outcome": session.outcome,
                "playbook_id": session.playbook_id,
            },
        }
        if existing is not None:
            values.update({
                "evaluation_id": existing.evaluation_id,
                "created_at": existing.created_at,
            })
        evaluation = RunEvaluation(**values)
        saved = self.workbench.upsert_evaluation(evaluation)
        self.store.log_event(
            session_id,
            "run_evaluated",
            {"verdict": normalized, "rating": rating},
        )
        return self._record_dict(saved)

    def session_evaluation(self, session_id: str) -> Optional[dict]:
        if self.manager.load(session_id) is None:
            raise KeyError(session_id)
        evaluation = self.workbench.get_evaluation(session_id)
        return self._record_dict(evaluation) if evaluation is not None else None

    def _playbook_contract(self, contract: Optional[dict], task_template: str) -> dict:
        cleaned = self._outcome_contract(task_template, contract).model_dump()
        # A reusable procedure cannot silently retain machine-specific project
        # locations from the run that inspired it.
        cleaned["established_root"] = None
        cleaned["delivery_root"] = None
        return cleaned

    def save_playbook(
        self,
        *,
        name: str,
        description: str = "",
        task_template: str = "",
        outcome_contract: Optional[dict] = None,
        execution_profile: str = "auto",
        playbook_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> dict:
        existing = self.workbench.get_playbook(playbook_id) if playbook_id else None
        if playbook_id and existing is None:
            raise KeyError(playbook_id)
        if session_id:
            session = self.manager.load(session_id)
            if session is None:
                raise KeyError(session_id)
            task_template = (
                session.task.original_text
                or session.task.text.split(
                    "\n\nAttachments provided by the user:", 1
                )[0].strip()
            )
            outcome_contract = session.outcome_contract
            execution_profile = session.execution_profile
        clean_name = (name or "").strip()
        clean_template = (task_template or "").split(
            "\n\nAttachments provided by the user:", 1
        )[0].strip()
        if not clean_name:
            raise ValueError("playbook name is required")
        if not clean_template:
            raise ValueError("playbook task template is required")
        profile = self._execution_profile(execution_profile)
        values = {
            "name": clean_name[:120],
            "description": (description or "").strip()[:1000],
            "task_template": clean_template[:20_000],
            "outcome_contract": self._playbook_contract(
                outcome_contract, clean_template
            ),
            "execution_profile": profile,
        }
        if existing is not None:
            values.update({
                "playbook_id": existing.playbook_id,
                "created_at": existing.created_at,
            })
        playbook = Playbook(**values)
        saved = (
            self.workbench.upsert_playbook(playbook)
            if existing is not None
            else self.workbench.create_playbook(playbook)
        )
        return self._record_dict(saved)

    def list_playbooks(self) -> list[dict]:
        return [
            self._record_dict(playbook)
            for playbook in self.workbench.list_playbooks()
        ]

    def delete_playbook(self, playbook_id: str) -> bool:
        return bool(self.workbench.delete_playbook(playbook_id))

    def run_playbook(
        self,
        playbook_id: str,
        *,
        text: Optional[str] = None,
        background: bool = True,
    ) -> dict:
        playbook = self.workbench.get_playbook(playbook_id)
        if playbook is None:
            raise KeyError(playbook_id)
        task_text = (text or "").strip() or playbook.task_template
        kind, item = self.start_task(
            task_text,
            source="playbook",
            background=background,
            outcome_contract=playbook.outcome_contract,
            execution_profile=playbook.execution_profile,
            playbook_id=playbook_id,
        )
        if kind == "goal":
            payload = self.get_goal(item.goal_id) or item.model_dump()
        else:
            payload = {
                "session_id": item.session_id,
                "status": item.status.value,
                "outcome_contract": item.outcome_contract,
                "execution_profile": item.execution_profile,
                "routing_decision": item.routing_decision,
            }
        payload["kind"] = kind
        return payload

    def delete_session(self, session_id: str) -> bool:
        """Delete a session only after revoking/cancelling any live worker."""
        session = self.manager.load(session_id)
        if session is not None and session.status not in {
                SessionStatus.done, SessionStatus.failed, SessionStatus.cancelled}:
            cancellation.request(session_id)
            self.store.revoke_worker_lease(session_id)
        self.workbench.revoke_session_steering(session_id)
        for command in self.workbench.list_steering(
                session_id=session_id, include_inactive=True):
            self.workbench.delete_steering(command.command_id)
        self.workbench.delete_evaluation(session_id)
        return self.store.delete_session(session_id)

    def delete_all_history(self) -> dict[str, int]:
        """Cancel active work, then remove all goal and session history."""
        goal_records = self.goals.list()
        for goal in goal_records:
            self.goals.cancel(goal.goal_id)

        session_records = self.store.list_sessions(limit=None)
        terminal = {
            SessionStatus.done, SessionStatus.failed, SessionStatus.cancelled,
        }
        for record in session_records:
            session_id = record["session_id"]
            # A row that will not deserialize must not block the delete. This
            # operation is precisely what a user reaches for when stored data
            # has gone bad, so a single unreadable session cannot be allowed to
            # fail the whole sweep — fall back to the status column, which is
            # all this loop actually needs to decide whether to cancel.
            try:
                session = self.manager.load(session_id)
                status = session.status if session is not None else None
            except Exception:  # noqa: BLE001 — unreadable is still deletable
                session = None
                status = record.get("status")
                self._sys_log("history_clear_unreadable_session",
                              {"session_id": session_id, "status": str(status)})
            if status is not None and status not in terminal:
                cancellation.request(session_id)
                self.store.revoke_worker_lease(session_id)
            self.workbench.revoke_session_steering(session_id)
            for command in self.workbench.list_steering(
                    session_id=session_id, include_inactive=True):
                self.workbench.delete_steering(command.command_id)
            self.workbench.delete_evaluation(session_id)

        goals_deleted = self.goals.remove_all()
        sessions_deleted = self.store.delete_all_sessions()
        # Deleting rows and goal rows frees nothing the user can see: the DB
        # keeps the pages on its freelist and the staging directories are not
        # DB rows at all. Reclaim both, so "clear history" actually clears.
        workspaces_deleted = self._gc_goal_workspaces(grace_hours=0).get("removed", 0)
        reclaimed = self.store.vacuum().get("reclaimed_bytes", 0)
        self._sys_log("history_cleared", {
            "sessions_deleted": sessions_deleted,
            "goals_deleted": goals_deleted,
            "workspaces_deleted": workspaces_deleted,
            "reclaimed_bytes": reclaimed,
        })
        return {
            "sessions_deleted": sessions_deleted,
            "goals_deleted": goals_deleted,
            "workspaces_deleted": workspaces_deleted,
            "reclaimed_bytes": reclaimed,
        }

    def timeline(self, session_id: str) -> dict:
        """A readable run timeline built from the session's JSONL event log."""
        import json as _json

        path = self.store.session_log_path(session_id)
        events: list[dict] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    events.append(_json.loads(line))
                except _json.JSONDecodeError:
                    continue
        return {"session_id": session_id, "events": reporting.format_timeline(events)}

    _TERMINAL = {SessionStatus.done, SessionStatus.failed, SessionStatus.cancelled}

    _PAUSED = {SessionStatus.awaiting_approval, SessionStatus.awaiting_input}

    # Live (running) states: a session here needs an active worker thread to
    # advance. After a process restart there is none, so these become orphans.
    _LIVE = {SessionStatus.received, SessionStatus.classified,
             SessionStatus.deliberating, SessionStatus.composing}

    def _reconcile_orphans(self) -> None:
        """Finalize sessions left in a live state by a process that has since
        died. Called once at startup, where there can be no surviving worker, so
        every live-state session is unambiguously orphaned. Marks each cancelled
        (thread preserved) rather than deleting, and never blocks startup."""
        try:
            # Startup recovery is correctness work, not a dashboard page: scan
            # every persisted row so a live session older than the UI's first
            # 100 entries cannot remain an orphan forever.
            metas = self.store.list_sessions(limit=None)
        except Exception:  # noqa: BLE001 — a bad record must not stop the server
            return
        live = {s.value for s in self._LIVE}
        for meta in metas:
            if meta.get("status") not in live:
                continue
            sid = meta.get("session_id")
            session = self.manager.load(sid) if sid else None
            if session is None:
                continue
            if session.goal_release and session.goal_id:
                goal = self.goals.get(session.goal_id)
                files = self._goal_release_files(goal) if goal is not None else []
                reusable = (
                    self._reusable_goal_release(goal, files)
                    if (
                        goal is not None
                        and goal.status in {
                            "planning", "running", "draining", "awaiting_release",
                        }
                        and files
                    )
                    else None
                )
                if reusable is not None and reusable.session_id == session.session_id:
                    # The paid reviewer phase already passed. Revoke the dead
                    # process lease but preserve this deterministic promotion
                    # cursor for the goal reconciler instead of cancelling it.
                    session.active_agent_calls = []
                    self.store.revoke_worker_lease(sid)
                    session.worker_lease = ""
                    self.store.save_session(session)
                    self.store.log_event(
                        sid,
                        "verified_release_parked_for_resume",
                        {"goal_id": session.goal_id},
                    )
                    continue
            session.stop_reason = "interrupted by a server restart"
            session.outcome = "cancelled"
            session.active_agent_calls = []
            # In a hot-reload scenario the old Python thread may still be alive.
            # Signal it and revoke its token before recording the terminal state.
            cancellation.request(sid)
            self.store.revoke_worker_lease(sid)
            session.worker_lease = ""
            try:
                self.manager.transition(session, SessionStatus.cancelled)
            except ValueError:
                session.status = SessionStatus.cancelled
                self.store.save_session(session)
            self.store.log_event(sid, "session_cancelled", {"from": "restart_reconcile"})

    def cancel_session(self, session_id: str) -> dict:
        """Cancel immediately and revoke the worker's write authority.

        The adapter abort signal tears down HTTP/CLI work; revoking the lease
        prevents a late worker from resurrecting the session. Persisting the
        terminal snapshot here keeps the UI truthful instead of showing a
        cancelled goal whose selected session still says Deliberating.
        """
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(f"session {session_id} not found")
        if session.status in self._TERMINAL:
            return {"session_id": session_id, "status": session.status.value, "note": "already finished"}
        previous = session.status.value
        # Signal first so registered clients/processes are torn down while their
        # cancellation callback is still present.
        cancellation.request(session_id)
        self.store.log_event(session_id, "cancel_requested", {})
        self.store.revoke_worker_lease(session_id)
        for approval in session.approvals:
            if approval.status == "pending":
                approval.status = "denied"
        for request in session.input_requests:
            if request.status == "pending":
                request.status = "declined"
        session.worker_lease = ""
        session.active_agent_calls = []
        session.stop_reason = "cancelled by user"
        session.outcome = "cancelled"
        try:
            self.manager.transition(session, SessionStatus.cancelled)
        except ValueError:
            session.status = SessionStatus.cancelled
            self.store.save_session(session)
        self.store.log_event(session_id, "session_cancelled", {"from": previous})
        self._maybe_advance_goal(session, background=True)
        return {"session_id": session_id, "status": "cancelled"}

    def stop_agent_call(self, session_id: str, call_id: str) -> dict:
        """Stop one supervised model call while sibling seats keep working."""
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(f"session {session_id} not found")
        activity = next(
            (
                item for item in session.active_agent_calls
                if item.get("call_id") == call_id
            ),
            None,
        )
        if activity is None:
            raise KeyError(f"active call {call_id} not found")
        if not activity.get("operator_stoppable"):
            raise ValueError("this call does not support individual stopping")
        cancellation.request_call(session_id, call_id)
        self.store.log_event(
            session_id,
            "agent_call_stop_requested",
            {
                "call_id": call_id,
                "agent": activity.get("agent"),
                "role": activity.get("role"),
                "progress_chars": activity.get("progress_chars", 0),
            },
        )
        return {
            "session_id": session_id,
            "call_id": call_id,
            "agent": activity.get("agent"),
            "status": "stop_requested",
        }

    def list(self) -> list[dict]:
        return self.store.list_sessions()

    def approve(self, session_id: str, approval_id: str, approved: bool,
                by: str = "user", background: bool = False,
                approve_all: bool = False) -> Session:
        """Resolve an approval. Approving the last pending approval on a paused
        session resumes it. Denying a session gate cancels the session; denying
        an action approval (action_ref set) skips just that action — the
        session resumes and completes without the artifact. `approve_all`
        grants a session-wide standing approval for the category (and clears
        its pending siblings) so N identical gates need one decision."""
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(f"session {session_id} not found")
        # The awaiting-approval status can become visible a few milliseconds
        # before the background worker reaches its finally block and releases
        # the lease. An approval in that window used to be logged but rejected
        # as a stale write, then resume reloaded the still-pending snapshot.
        # A paused worker has returned from deliberation and will perform no more
        # session work, so hand off its token atomically and reload authority.
        if session.status == SessionStatus.awaiting_approval and session.worker_lease:
            self.store.release_worker_lease(session_id, session.worker_lease)
            session = self.manager.load(session_id) or session
        self._ensure_adapters(session)
        approval = self.governance.resolve(session, approval_id, approved, by=by,
                                           approve_all=approve_all)
        if session.goal_release:
            return self._finish_goal_release(session, approved)
        if session.status != SessionStatus.awaiting_approval:
            return session  # nothing to resume — approval was informational
        if not approved and approval.action_ref is None:
            session.stop_reason = "approval denied"
            self.manager.transition(session, SessionStatus.cancelled)
            return session
        if session.has_pending_approval:
            return session  # other gates still open; stay paused
        if background:
            return self._run_owned(session, self._resume_full, background=True)
        session = self._run_owned(session, self._resume_full, background=False)
        # synchronous resume runs in the caller's (request) thread — chain any
        # follow-on goal milestone on a worker so the response isn't held hostage
        self._maybe_advance_goal(session, background=True)
        return session

    def pending_approvals(self) -> list[dict]:
        return self._pending(SessionStatus.awaiting_approval, "approvals")

    def pending_inputs(self) -> list[dict]:
        return self._pending(SessionStatus.awaiting_input, "input_requests")

    def _pending(self, status: SessionStatus, field: str) -> list[dict]:
        pending = []
        for meta in self.store.list_sessions(limit=None, status=status.value):
            data = self.store.load_session(meta["session_id"])
            if not data:
                continue
            pending.extend(
                {**item, "task_text": data["task"]["text"]}
                for item in data.get(field, [])
                if item.get("status") == "pending"
            )
        return pending

    def _load_input(self, session_id: str, input_id: str):
        session = self.manager.load(session_id)
        if session is None:
            raise KeyError(f"session {session_id} not found")
        self._ensure_adapters(session)
        req = next((r for r in session.input_requests if r.input_id == input_id), None)
        if req is None:
            raise KeyError(f"no input request {input_id} on session {session_id}")
        if req.status != "pending":
            raise ValueError(f"input request {input_id} already {req.status}")
        return session, req

    def answer(self, session_id: str, input_id: str, answer_text: str,
               by: str = "user", background: bool = False) -> Session:
        """Answer an agent's question: the paused backend call is resumed with
        the human's answer and the session continues to completion."""
        if not (answer_text or "").strip():
            raise ValueError("answer text required")
        session, req = self._load_input(session_id, input_id)
        req.status = "answered"
        req.answer = answer_text
        req.resolved_at = utcnow()
        req.resolved_by = by
        self.store.log_event(session_id, "input_answered", req.model_dump())
        self.store.save_session(session)
        if background:
            return self._run_owned(session, self._answer_continue, True, req)
        session = self._run_owned(session, self._answer_continue, False, req)
        self._maybe_advance_goal(session, background=True)
        return session

    # answers that keep the build in the council's own spaces (no delivery target)
    _WORKSPACE_ANSWERS = {"workspace", "sandbox", "none", "skip", "no", "keep", "here"}

    # answers that end the rotation and compose from the work done so far
    _STOP_ANSWERS = {"no", "n", "stop", "finish", "done", "compose", "wrap up", "enough"}

    _USE_INTEGRATION_ANSWERS = {"use integration", "use", "integrate", "merge", "yes", "y"}

    def _answer_continue(self, session: Session, req) -> Session:
        # A best-of-N vote can surface a separately validated integration when
        # the codifier found concrete complementary strengths. This is a human
        # product decision, not a governance approval: either choice keeps the
        # existing delivery gate intact.
        if req.agent == "system" and req.purpose == "integration_decision":
            proposal = session.integration_proposal
            use_integration = (req.answer or "").strip().lower() in self._USE_INTEGRATION_ANSWERS
            if proposal is None:
                session.unresolved.append("integration decision was requested without a proposal")
            elif use_integration:
                write = next(
                    (a for a in reversed(session.proposed_actions)
                     if a.kind == "write_file" and a.role == Role.implementer
                     and a.filename == proposal.filename and a.status == "proposed"),
                    None,
                )
                if write is None:
                    session.unresolved.append("chosen integration could not replace the voted winner")
                    proposal.status = "kept_winner"
                else:
                    write.content = proposal.content
                    write.args["content"] = proposal.content
                    write.authors = [a for a in (proposal.author, *write.authors) if a]
                    proposal.status = "adopted"
            else:
                proposal.status = "kept_winner"
            session.stop_reason = None
            self.store.log_event(
                session.session_id, "integration_decided",
                {"decision": proposal.status if proposal else "unavailable"},
            )
            self.store.save_session(session)
            return resume_deliberation(
                session, self.manager, self.registry, self.governance,
                self.store, role_agents=self.role_agents,
            )

        # Round-consent question: 'yes' (or anything unrecognized) grants another
        # block of rounds, a number grants exactly that many, 'no'/'stop' composes
        # the final answer from the work so far.
        if req.agent == "system" and req.purpose == "continue_rounds":
            import re as _re

            ans = (req.answer or "").strip().lower()
            m = _re.match(r"^\s*(\d+)", ans)
            if ans in self._STOP_ANSWERS:
                session.compose_now = True
            elif m:
                session.consent_extra_rounds += int(m.group(1))
            else:
                session.consent_extra_rounds += config.ROUNDS_PER_CONSENT
            self.store.save_session(session)
            return resume_deliberation(
                session, self.manager, self.registry, self.governance,
                self.store, role_agents=self.role_agents,
            )

        # Delivery-target question, asked at promote time: 'workspace' keeps the
        # files in the council's spaces (promotes skipped); a path becomes the
        # established root and each promote then flows through the ONE hard gate
        # (the diff-carrying promote approval).
        if req.agent == "system" and req.purpose == "promote_target":
            session.established_asked = True
            ans = (req.answer or "").strip()
            if ans.lower() in self._WORKSPACE_ANSWERS:
                for a in session.proposed_actions:
                    if a.kind in ("promote", "promote_batch") and a.status == "proposed":
                        a.status = "denied"
                        a.error = "user kept the files in the council workspace"
            else:
                picked = extract_established_root(ans)
                if picked is None and ("/" in ans or "\\" in ans):
                    picked = str(Path(ans).expanduser().resolve())
                session.established_root = picked
            if session.goal_release:
                goal = self.goals.get(session.goal_id) if session.goal_id else None
                if goal is None:
                    raise ValueError("goal release no longer has a goal")
                if ans.lower() in self._WORKSPACE_ANSWERS:
                    self.manager.transition(session, SessionStatus.composing)
                    session.outcome = "succeeded"
                    session.stop_reason = "final batch retained in staging by user"
                    session.final = FinalAnswer(
                        answer=f"The complete batch remains in goal staging: {session.workspace_root}",
                        confidence="high")
                    self.manager.transition(session, SessionStatus.done)
                    goal.status = "completed"
                    goal.release_status = "released"
                    self.goals.save(goal)
                    return session
                if not session.established_root:
                    raise ValueError("a valid final delivery folder is required")
                goal.established_root = session.established_root
                goal.release_status = "awaiting_approval"
                self.goals.save(goal)
                self.store.save_session(session)
                return self._authorize_goal_release(session)
            self.store.save_session(session)
            return resume_deliberation(
                session, self.manager, self.registry, self.governance,
                self.store, role_agents=self.role_agents,
            )

        # Intent clarification, asked BEFORE any work: the request read two ways
        # and the coordinator stopped rather than guessing. Fold the answer into
        # the task text the classifier and every prompt read, then start the run
        # from the top — the intent pass re-reads it with the fork settled and
        # `intent_clarified` guarantees the question is never asked twice.
        if req.agent == "system" and req.purpose == "clarify_intent":
            parsed = intent.Intent(**(session.intent or {}))
            chosen = intent.selected_option(parsed, req.answer or "")
            session.intent_clarification = chosen
            session.intent_reviewed = False  # re-read the task, fork resolved
            session.task.text = (
                f"{session.task.text}\n\n"
                f"[Clarified by the user] {parsed.ambiguity.strip()} "
                f"→ {chosen}"
            ).strip()
            session.turns.append({
                "role": "user",
                "text": f"Clarification: {chosen}",
            })
            self.store.log_event(session.session_id, "intent_clarified", {
                "answer": req.answer, "resolved_to": chosen})
            self.store.save_session(session)
            return run_session(
                session, self.manager, self.registry, self.governance,
                self.store, role_agents=self.role_agents,
            )

        # System greenfield-target question (legacy — sessions paused on disk
        # before the promote-time ask replaced the up-front gate): interpret the
        # answer, set the established folder, then start deliberation.
        if req.agent == "system" and req.purpose == "establish_target":
            session.established_asked = True
            ans = (req.answer or "").strip()
            if ans.lower() not in self._WORKSPACE_ANSWERS:
                picked = extract_established_root(ans)
                if picked is None and ("/" in ans or "\\" in ans):
                    picked = str(Path(ans).expanduser().resolve())
                session.established_root = picked
            self.store.save_session(session)
            return run_session(
                session, self.manager, self.registry, self.governance,
                self.store, role_agents=self.role_agents,
            )
        resume_started = time.monotonic()
        try:
            if session.goal_id:
                reservation = self.goals.reserve_model_call(
                    session.goal_id,
                    session_id=session.session_id,
                    agent=req.agent,
                    phase=session.phase or "resume_after_input",
                )
                if reservation is None:
                    raise AgentError(
                        "goal model-call budget exhausted before provider resume"
                    )
                session.goal_model_call_reservation_ids.append(
                    reservation["reservation_id"]
                )
            result = self.registry.resume(req.agent, req.resume_token, req.answer)
        except AgentError as e:
            elapsed_ms = int((time.monotonic() - resume_started) * 1000)
            session.agent_call_attempts += 1
            session.agent_attempt_duration_ms += elapsed_ms
            session.unresolved.append(f"resume after user input failed: {e}")
            self.store.log_event(
                session.session_id,
                "agent_call_failed",
                {
                    "agent": req.agent,
                    "role": req.role.value,
                    "attempt": session.agent_call_attempts,
                    "duration_ms": elapsed_ms,
                    "error": str(e)[:300],
                    "resumed_after_input": True,
                },
            )
            self.manager.transition(session, SessionStatus.composing)
            session.final = fallback_final(session, "agent resume failed")
            session.outcome = "failed"
            self.manager.transition(session, SessionStatus.done)
            self.store.save_session(session)
            return session
        return resume_with_input(
            session, self.manager, self.registry, self.governance, self.store,
            self.role_agents, req, result,
            attempt_duration_ms=int((time.monotonic() - resume_started) * 1000),
        )

    def decline_input(self, session_id: str, input_id: str, by: str = "user") -> Session:
        """Decline to answer: the paused backend call is cancelled (best
        effort) and the session is cancelled."""
        session, req = self._load_input(session_id, input_id)
        req.status = "declined"
        req.resolved_at = utcnow()
        req.resolved_by = by
        self.store.log_event(session_id, "input_declined", req.model_dump())
        self.registry.cancel(req.agent, req.resume_token)
        session.stop_reason = "input declined"
        session.outcome = "cancelled"
        self.manager.transition(session, SessionStatus.cancelled)
        if session.goal_release and session.goal_id:
            goal = self.goals.get(session.goal_id)
            if goal and goal.release_session_id == session.session_id:
                goal.status = "paused"
                goal.release_status = "denied"
                goal.last_error = "final delivery target was declined; staged files retained"
                self.goals.save(goal)
        return session
