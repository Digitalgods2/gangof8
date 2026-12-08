"""Which models can take part: seats switched on or off, their roles and model pins, API
keys, and the lists of models each provider offers."""

from __future__ import annotations

from typing import Optional

from . import config
from .adapters.cli import agy_models, cli_available
from .adapters.openrouter import OpenRouterAdapter
from .models import Role
from .roles import resolve_frontier_authors, separate_authoring_from_lead
from .secrets import SecretStore


class SeatSetup:
    def _disabled_cli_seats(self) -> set[str]:
        """Local CLI seats the user turned OFF in Settings (absent ⇒ enabled)."""
        ce = self.settings.cli_enabled or {}
        return {s for s in ("claude", "codex", "gemini") if ce.get(s, True) is False}

    def _seat_enabled(self, seat: str) -> bool:
        """Whether a known user-toggleable seat is enabled.

        Unknown/custom adapter names stay enabled for embedder compatibility.
        Availability/authentication is separate: this enforces the user's
        switch, not whether a CLI happens to be on PATH.
        """
        if seat in ("claude", "codex", "gemini"):
            return bool((self.settings.cli_enabled or {}).get(seat, True))
        if seat in config.OPENROUTER_SEATS:
            return bool((self.settings.openrouter_enabled or {}).get(seat, False))
        return True

    def _openrouter_fallbacks(self) -> list[str]:
        """Enabled OpenRouter seats (with a resolvable slug), in a stable order —
        the pool a disabled CLI seat's roles fall back to."""
        enabled = self.settings.openrouter_enabled or {}
        return [n for n in config.OPENROUTER_SEATS
                if enabled.get(n) and self._openrouter_slug(n)]

    def _enabled_role_fallbacks(self) -> list[str]:
        """All enabled seats in stable council order for role inheritance."""
        local = [seat for seat in ("claude", "codex", "gemini")
                 if self._seat_enabled(seat)]
        return local + self._openrouter_fallbacks()

    def _frontier_seats(self) -> list[str]:
        """Frontier-class seats for the CURRENTLY enabled roster.

        Reads through ``resolve_frontier_authors`` rather than
        ``config.FRONTIER_AUTHOR_SEATS`` directly so that disabling claude and
        codex re-points the privileged author/verifier role at the models that
        remain, instead of leaving it unfilled and silently skipping the work
        it guards.
        """
        return resolve_frontier_authors(self._enabled_role_fallbacks())

    def _apply_seat_disables(self, base: dict) -> dict:
        """Move roles from disabled seats onto the enabled roster round-robin,
        then keep the inherited authoring roles off the lead's own seat.

        If every seat is disabled there is intentionally no invented fallback:
        disabled adapters remain unregistered and task submission fails clearly
        until the user enables at least one model.

        The round-robin alone divides roles EVENLY but not USEFULLY: it can put
        the lead and the authoring talent on the same seat, and a lead that
        delegates to itself is one model doing the whole run. See
        ``roles.separate_authoring_from_lead``.
        """
        disabled = {agent for agent in set(base.values()) if not self._seat_enabled(agent)}
        if not disabled:
            return dict(base)
        pool = self._enabled_role_fallbacks()
        if not pool:
            return dict(base)
        out = dict(base)
        inherited = set()
        i = 0
        for role, agent in base.items():
            if agent in disabled:
                out[role] = pool[i % len(pool)]
                inherited.add(role)
                i += 1
        return separate_authoring_from_lead(out, pool, inherited)

    def _effective_panel(self) -> list[str]:
        """The seats that contribute every round. Explicit ctor arg › settings
        roster › backend default. Degrades gracefully: no OpenRouter key ⇒
        CLI-only; a seat with no registered adapter is dropped.

        The backend default is governed by config.PANEL_MODE
        (ARCHITECTURE-REVIEW.md, Phase 1): "duo" convenes a lead author plus
        one independent frontier reviewer; "council" convenes every
        configured seat plus enabled OpenRouter seats. An explicit
        settings.panel_seats roster is the user's choice and always wins.

        Turning a frontier CLI off HANDS ITS SEAT OVER to an enabled OpenRouter
        model — it does not shrink the council. Role assignment already
        inherits this way (``_apply_seat_disables``); without the same backfill
        here the two disagreed: disabling claude and codex left a role map
        spanning five models but a panel of one, so every round ran solo on the
        last frontier seat standing while four enabled, registered, paid-for
        OpenRouter seats sat idle. Disabling every CLI must leave a working
        council, not an empty one.
        """
        if self._explicit_panel is not None:
            # trusted as-is: the caller (tests, embedders) registers its own
            # adapters, possibly after construction
            return list(self._explicit_panel)
        if self.settings.panel_seats:
            disabled_cli = self._disabled_cli_seats() if self.backend == "cli" else set()
            return [
                seat for seat in self.settings.panel_seats
                if (seat in self.registry.names()
                    and seat not in disabled_cli
                    and (seat not in config.OPENROUTER_SEATS
                         or bool((self.settings.openrouter_enabled or {}).get(seat))))
            ]
        seats = list(config.PANEL_SEATS_BY_BACKEND.get(self.backend, ["mock"]))
        if self.backend == "cli":
            disabled = self._disabled_cli_seats()
            seats = [s for s in seats if cli_available(s) and s not in disabled]
            if config.PANEL_MODE == "council" and self.secrets.has("openrouter"):
                seats += sorted(
                    n for n, on in (self.settings.openrouter_enabled or {}).items()
                    if on and self._openrouter_slug(n)
                )
            elif self.secrets.has("openrouter"):
                # DUO_PANEL_SIZE is the single dial for how many seats a duo
                # convenes and therefore for what it costs. Backfill fills the
                # gap up to it and the trim below caps at the same number, so
                # the two can never disagree: a full frontier roster is
                # untouched at the default, and raising the dial adds OpenRouter
                # seats rather than silently doing nothing.
                for seat in self._openrouter_fallbacks():
                    if len(seats) >= config.DUO_PANEL_SIZE:
                        break
                    if seat not in seats:
                        seats.append(seat)
        seats = [s for s in seats if s in self.registry.names()]
        if config.PANEL_MODE != "council":
            seats = self._duo_panel(seats)
        return seats

    def _duo_panel(self, seats: list[str]) -> list[str]:
        """The duo: the lead seat plus reviewers taken in ROTATION.

        Duo used to keep the first DUO_PANEL_SIZE entries of a fixed list, so
        with claude, codex, gemini configured gemini was never convened on an
        ordinary task, whatever its health or the lead. Position is not a
        reason. The lead's seat stays; hard-unavailable seats are skipped;
        the remaining places rotate one step per new run (``_duo_turn``)."""
        size = config.DUO_PANEL_SIZE
        if len(seats) <= size:
            return seats
        health = getattr(self, "seat_health", None)
        usable = [s for s in seats
                  if not (health and health.is_unavailable(s))] or seats
        lead = self.role_agents.get(Role.lead)
        first = [lead] if lead in usable else []
        others = [s for s in usable if s not in first]
        if others:
            turn = getattr(self, "_duo_turn", 0) % len(others)
            others = others[turn:] + others[:turn]
        return (first + others)[:size]

    def _council_panel(self) -> list[str]:
        """The Council profile convenes every enabled seat, as documented.

        It used to copy the duo, so choosing Council on a two-seat duo ran two
        seats. An explicit Settings panel roster is still the user's choice."""
        if self._explicit_panel is not None or self.settings.panel_seats:
            return list(self.panel)
        roster = [s for s in self._effective_resource_roster() if s != "system"]
        return roster or list(self.panel)

    def _default_build_roster(self) -> list[str]:
        """Frontier seats author goals by default (ARCHITECTURE-REVIEW.md P2).

        Measured across two build goals, the budget OpenRouter seats
        introduced most seam defects while the frontier seats spent their
        calls detecting, attributing, and repairing them — capability
        converted into supervision burden. Budget seats join a goal only via
        GANGOF8_GOAL_FULL_ROSTER=1 or an explicit per-goal roster.
        """
        if config.GOAL_FULL_ROSTER:
            roster = list(self.panel)
        else:
            frontier = [
                seat for seat in self.panel
                if seat not in config.OPENROUTER_SEATS
            ]
            roster = frontier or list(self.panel)

        # The Settings role map is an ownership preference, not merely the
        # model used if a planner happens to delegate to CODE GENERATOR. Put
        # that enabled seat first so the architect sees the same priority the
        # deterministic normalizer enforces below. Keep every other seat in
        # its existing order for additional packages and failover.
        preferred_coder = self.role_agents.get(Role.code_generator)
        if preferred_coder in roster:
            roster = [preferred_coder, *(
                seat for seat in roster if seat != preferred_coder
            )]
        return roster

    def _effective_resource_roster(self) -> list[str]:
        """Every enabled, registered model available to collaborate on goals.

        This is intentionally independent of both ``panel_seats`` and role
        mappings. An enabled resource such as DeepSeek must not disappear just
        because no specialist role currently points at it, and duo mode must
        not silently turn a seven-model installation into a two-model build.
        The roster is frozen onto each goal so settings changes cannot alter a
        run halfway through it.
        """
        preferred_coder = self.role_agents.get(Role.code_generator)
        candidates = [
            preferred_coder,
            *config.PANEL_SEATS_BY_BACKEND.get(self.backend, []),
            *config.OPENROUTER_SEATS,
            *self.panel,
            *self.role_agents.values(),
        ]
        registered = set(self.registry.names())
        return list(dict.fromkeys(
            seat for seat in candidates
            if seat and seat in registered and self._seat_enabled(seat)
        ))

    def _openrouter_slug(self, seat: str) -> Optional[str]:
        """Effective model slug for a seat: a user override (settings) wins over
        the built-in default in config.OPENROUTER_SEATS."""
        override = (self.settings.openrouter_models or {}).get(seat)
        if override and override.strip():
            return override.strip()
        spec = config.OPENROUTER_SEATS.get(seat)
        return spec["model_slug"] if spec else None

    def _register_openrouter(self, seat: str) -> None:
        slug = self._openrouter_slug(seat)
        if not slug:
            return
        self.registry.register(OpenRouterAdapter(
            name=seat, model_slug=slug,
            api_key_getter=lambda: self.secrets.get("openrouter"),
            endpoint=config.OPENROUTER_ENDPOINT,
            data_collection=config.OPENROUTER_DATA_COLLECTION,
            role_models=self._role_pins_for(seat),
        ))

    def _role_pins_for(self, agent: str) -> dict[str, str]:
        """The per-role model pins that apply to THIS seat: a pin follows its
        role only while the role is mapped to the seat, so a model id can
        never leak to a different vendor's CLI (pinning code_generator to
        opus must not pass '--model opus' to gemini after a remap)."""
        out: dict[str, str] = {}
        for role_name, model in (self.settings.role_models or {}).items():
            if not (model or "").strip():
                continue
            try:
                role = Role(role_name)
            except ValueError:
                continue  # a stale pin for a role that no longer exists
            if (self.role_agents.get(role) == agent
                    and self.configured_role_agents.get(role) == agent):
                out[role_name] = model.strip()
        return out

    def resolved_model(self, role: str, agent: str) -> Optional[str]:
        """The model a (role, agent) pair actually runs, by the SAME precedence
        the adapters use — role pin › seat pin › the seat's own default (None ⇒
        the CLI/vendor default). The council roster is labelled with this so a
        seat that fills two roles shows each role's real model: the claude LEAD
        runs sonnet via its role pin while the claude PANELIST runs the opus seat
        pin, and a per-agent label can't show both (it showed whichever call
        reported last, mislabelling the other)."""
        if not agent:
            return None
        pin = self._role_pins_for(agent).get(role)
        if pin:
            return pin
        if agent in config.OPENROUTER_SEATS:
            return self._openrouter_slug(agent)
        return (self.settings.cli_models or {}).get(agent) or None

    def annotate_council_models(self, data: Optional[dict]) -> Optional[dict]:
        """Enrich a serialized session's council members with the model each will
        run (resolved_model). Mutates + returns the dict. Deliberately kept OUT of
        stored session state — it's a live view of the CURRENT settings, recomputed
        per request, so re-pinning a model relabels the roster without a rerun."""
        members = ((data or {}).get("council") or {}).get("members") or []
        for m in members:
            if isinstance(m, dict) and m.get("agent") and not m.get("model"):
                m["model"] = self.resolved_model(m.get("role") or "", m["agent"])
        return data

    # API keys the app knows how to use. "openrouter" unlocks the OpenRouter
    # seats; "gemini" is OPTIONAL and upgrades the gemini seat (SDK path),
    # Google's own model list in the Settings dropdown, image vision, and
    # web_search grounding. Nothing else needs a key — the CLIs auth
    # themselves and the model dropdown's public catalog is key-free.
    KNOWN_API_KEYS = ("openrouter", "gemini")

    def api_key_status(self, name: str) -> dict:
        """Masked status of a stored/env API key — never returns the full key."""
        if name not in self.KNOWN_API_KEYS:
            raise KeyError(f"unknown API key {name!r}")
        return {
            "name": name,
            "present": self.secrets.has(name),
            "source": self.secrets.source(name),  # 'env' | 'stored' | None
            "masked": SecretStore.mask(self.secrets.get(name)),
        }

    def reveal_api_key(self, name: str) -> dict:
        """The FULL stored/env key, for the dashboard's explicit eye-reveal.
        The dashboard binds to localhost and a stored key already lives in
        plaintext in data/secrets.json owned by the same user — this adds
        convenience, not exposure. Status calls stay masked; the full value
        ships only on this explicit request and is never embedded in the
        rendered settings page."""
        if name not in self.KNOWN_API_KEYS:
            raise KeyError(f"unknown API key {name!r}")
        return {
            "name": name,
            "present": self.secrets.has(name),
            "value": self.secrets.get(name) or "",
            "source": self.secrets.source(name),
        }

    def set_api_key(self, name: str, value: str) -> dict:
        if name not in self.KNOWN_API_KEYS:
            raise KeyError(f"unknown API key {name!r}")
        self.secrets.set(name, value or "")
        self._model_catalog_cache = None  # a new key may unlock a better catalog
        self._or_catalog_cache = None
        self._jev_cache.clear()
        return self.api_key_status(name)

    def clear_api_key(self, name: str) -> dict:
        if name not in self.KNOWN_API_KEYS:
            raise KeyError(f"unknown API key {name!r}")
        self.secrets.clear(name)
        self._model_catalog_cache = None
        self._or_catalog_cache = None
        self._jev_cache.clear()
        return self.api_key_status(name)

    # back-compat wrappers (older callers/tests)
    def set_openrouter_key(self, value: str) -> dict:
        return self.set_api_key("openrouter", value)

    def clear_openrouter_key(self) -> dict:
        return self.clear_api_key("openrouter")

    def openrouter_key_status(self) -> dict:
        return self.api_key_status("openrouter")

    # ---- CLI seats (settings panel) ------------------------------------------

    # vendor prefix in the public catalog → our CLI seat name
    _CATALOG_VENDORS = {"anthropic": "claude", "openai": "codex", "google": "gemini"}

    # non-reasoning model families that don't belong in a council-seat dropdown
    _CATALOG_EXCLUDE = ("embed", "whisper", "tts", "dall-e", "audio", "image",
                        "moderation", "realtime", "transcribe", "veo", "imagen",
                        "aqa", "robotics", "live-translate", "computer-use")

    def cli_model_catalog(self, refresh: bool = False) -> dict[str, list[str]]:
        """Dropdown choices per local CLI seat, fetched LIVE so a model released
        yesterday appears without a code change: OpenRouter's public no-key
        /models catalog grouped by vendor (newest first), plus the gemini SDK's
        own list when a key is present (authoritative for the SDK path the
        gemini seat actually uses). Cached MODEL_CATALOG_TTL seconds; any
        failure or WEB off falls back to the static list, so Settings never
        breaks offline."""
        import time as _time

        now = _time.monotonic()
        if (not refresh and self._model_catalog_cache
                and now - self._model_catalog_cache[0] < config.MODEL_CATALOG_TTL):
            return self._model_catalog_cache[1]
        catalog = {k: list(v) for k, v in config.CLI_MODEL_CATALOG.items()}
        if config.WEB_ENABLED:
            fetched = self._fetch_public_catalog()
            for seat, models in fetched.items():
                if models:
                    # keep the tier aliases (opus/sonnet/haiku) on top — the CLI
                    # resolves them to its current best, so they never go stale
                    aliases = [m for m in catalog.get(seat, []) if "-" not in m]
                    catalog[seat] = aliases + [m for m in models if m not in aliases]
            sdk = self._gemini_sdk_models()
            if sdk:
                catalog["gemini"] = sdk
            # The gemini seat runs on the Antigravity CLI first, and it
            # refuses ids it does not list, so its own ids lead the dropdown.
            # The API fallback strips their effort suffix (gemini-3.1-pro-high).
            agy = agy_models()
            if agy:
                catalog["gemini"] = agy + [
                    m for m in catalog.get("gemini", []) if m not in agy]
        # The claude CLI's ids use DASHES, but OpenRouter's public catalog lists
        # Anthropic models with DOTS (claude-opus-4.8) — offering those verbatim
        # made the claude seat fail. Normalize claude ids to the CLI form, curated
        # known-good ids first, deduped. (codex/gemini ids legitimately use dots,
        # so this is claude-only.)
        if "claude" in catalog:
            norm, seen = [], set()
            for m in config.CLI_MODEL_CATALOG["claude"] + catalog["claude"]:
                cli = m.replace(".", "-") if m.startswith("claude-") else m
                if cli not in seen:
                    seen.add(cli)
                    norm.append(cli)
            catalog["claude"] = norm
        self._model_catalog_cache = (now, catalog)
        return catalog

    def _fetch_catalog_raw(self) -> list:
        """The raw OpenRouter /models list (best-effort: [] on any failure).
        Shared by the CLI-seat catalog and the OpenRouter vendor catalog."""
        import httpx

        try:
            resp = httpx.get(config.MODEL_CATALOG_URL, timeout=config.MODEL_CATALOG_TIMEOUT)
            if resp.status_code != 200:
                return []
            return (resp.json() or {}).get("data") or []
        except Exception:  # noqa: BLE001 — offline/misbehaving catalog ⇒ fallback
            return []

    def openrouter_vendor_catalog(self, refresh: bool = False) -> dict:
        """Per OpenRouter SEAT, that vendor's live models with capability flags —
        {seat: [{id, name, vision, reasoning, tools, ctx}], …}, newest first.
        Powers the model dropdown for each generic vendor seat. Cached; {} of
        empty lists offline (the seat still runs on its default/custom slug)."""
        import time as _time

        now = _time.monotonic()
        if (not refresh and self._or_catalog_cache
                and now - self._or_catalog_cache[0] < config.MODEL_CATALOG_TTL):
            return self._or_catalog_cache[1]
        out: dict[str, list] = {seat: [] for seat in config.OPENROUTER_SEATS}
        if config.WEB_ENABLED:
            v2s = {spec.get("vendor"): seat for seat, spec in config.OPENROUTER_SEATS.items()}
            per: dict[str, dict[str, dict]] = {}
            for m in self._fetch_catalog_raw():
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("id") or "")
                seat = v2s.get(mid.split("/", 1)[0])
                base = mid.split(":")[0]  # collapse :free/:extended routing variants
                if not seat or not base or any(x in base.lower() for x in self._CATALOG_EXCLUDE):
                    continue
                arch = m.get("architecture") or {}
                mods = arch.get("input_modalities") or []
                if isinstance(mods, str):
                    mods = mods.replace("+", ",").split(",")
                sup = [str(x).lower() for x in (m.get("supported_parameters") or [])]
                per.setdefault(seat, {}).setdefault(base, {
                    "id": base,
                    "name": str(m.get("name") or base).split(":")[0].strip(),
                    "vision": any("image" in str(x).lower() for x in mods),
                    "reasoning": ("reasoning" in sup or "include_reasoning" in sup),
                    "tools": ("tools" in sup),
                    "ctx": int(m.get("context_length") or 0),
                    "_created": float(m.get("created") or 0),
                })
            for seat, d in per.items():
                ms = sorted(d.values(), key=lambda x: (x["_created"], x["ctx"]), reverse=True)
                out[seat] = [{k: v for k, v in mm.items() if not k.startswith("_")} for mm in ms[:24]]
        self._or_catalog_cache = (now, out)
        return out

    def _fetch_public_catalog(self) -> dict[str, list[str]]:
        """Vendor → model ids from the public catalog, newest release first.
        ':free'/':extended' routing variants collapse to the base id (that is
        what the vendor CLIs accept). Best-effort: {} on any failure."""
        data = self._fetch_catalog_raw()
        if not data:
            return {}
        per: dict[str, list[tuple[float, str]]] = {}
        for m in data:
            if not isinstance(m, dict):
                continue
            vendor, _, tail = str(m.get("id") or "").partition("/")
            seat = self._CATALOG_VENDORS.get(vendor)
            tail = tail.split(":")[0]
            if not seat or not tail or any(x in tail.lower() for x in self._CATALOG_EXCLUDE):
                continue
            per.setdefault(seat, []).append((float(m.get("created") or 0), tail))
        out: dict[str, list[str]] = {}
        for seat, items in per.items():
            seen: set[str] = set()
            ordered: list[str] = []
            for _, tail in sorted(items, key=lambda t: t[0], reverse=True):
                if tail not in seen:
                    seen.add(tail)
                    ordered.append(tail)
            out[seat] = ordered[:12]
        return out

    def _gemini_sdk_models(self) -> list[str]:
        """Google's own model list via the google-genai SDK — exactly what the
        gemini seat can run, since its calls go through that SDK when a key is
        present (env var OR stored in Settings → API keys). Best-effort: []
        without a key or on any failure."""
        key = self.secrets.get("gemini")
        if not key:
            return []
        try:
            from google import genai

            client = genai.Client(api_key=key)
            names = []
            for m in client.models.list():
                tail = str(getattr(m, "name", "")).split("/")[-1]
                if tail.startswith("gemini") and not any(
                        x in tail.lower() for x in self._CATALOG_EXCLUDE):
                    names.append(tail)
            return sorted(set(names), reverse=True)[:12]
        except Exception:  # noqa: BLE001 — SDK/network trouble ⇒ public catalog wins
            return []

    def seats_not_set_up(self) -> dict[str, str]:
        """Seats that cannot answer whatever their switch says, and what they need."""
        missing = {a: "not installed" for a in ("claude", "codex", "gemini")
                   if not cli_available(a)}
        if "gemini" in missing and self.secrets.has("gemini"):
            del missing["gemini"]  # runs on the API key alone
        if not self.secrets.has("openrouter"):
            missing.update(dict.fromkeys(config.OPENROUTER_SEATS, "needs a key"))
        return missing

    def seats(self, refresh: bool = False) -> dict:
        """All seats the council can use, with availability — used to populate the
        role→agent dropdowns. CLI seats are available when on PATH; OpenRouter
        seats when enabled AND an API key is present."""
        catalog = self.cli_model_catalog(refresh=refresh)
        ce = self.settings.cli_enabled or {}
        cli = [
            {"name": a, "available": cli_available(a), "kind": "cli", "label": a,
             "enabled": ce.get(a, True),
             "model": (self.settings.cli_models or {}).get(a) or None,
             "models": catalog.get(a, [])}
            for a in ("claude", "codex", "gemini")
        ]
        key_present = self.secrets.has("openrouter")
        enabled = self.settings.openrouter_enabled or {}
        or_catalog = self.openrouter_vendor_catalog(refresh=refresh)
        openrouter = [
            {"name": name, "kind": "openrouter", "label": spec["label"],
             "vendor": spec.get("vendor"),
             "model_slug": self._openrouter_slug(name),
             "default_slug": spec["model_slug"],
             "models": or_catalog.get(name, []),
             "enabled": bool(enabled.get(name)),
             "available": bool(enabled.get(name)) and key_present}
            for name, spec in config.OPENROUTER_SEATS.items()
        ]
        return {"seats": cli + openrouter, "openrouter_key": key_present}
