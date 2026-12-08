"""Best-of-N: collecting each seat's complete version, judging them blindly, and
delivering, merging or repairing the winner."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Optional

from . import browser_acceptance, config, executor, rounds, smoke
from .agent_calls import (
    _append_proposals, _codifier, _execution_task, _fan_out, _has_proposals, _parse_proposals,
    _record_action_execution_failure, _requested_names_text, _SESSION_LOCK, AgentCall,
    QualityGateFailed,
)
from .artifacts import (
    ARTIFACT_MARKER as _ARTIFACT_MARKER, basename as _basename, clean_artifact_body as
    _clean_artifact_body,
)
from .cancellation import SessionCancelled
from .delegation import _resolve_skill_requests
from .executor import ExecutionError
from .governance import BudgetExceeded, Governance
from .logstore import LogStore
from .models import (
    Council, CouncilMember, IntegrationProposal, MaterializationMode, ProposedAction,
    ReviewStatus, Role, Session,
)
from .peer_review import _frontier_seats
from .registry import AgentError, AgentInputRequired
from .rounds import _GOVERNANCE_CONTEXT, _recent_context
from .run_context import _normalized_paths, _runtime_prelude, _source_digest


def _candidate_artifact_problem(session: Session, filename: str) -> str:
    """Return why a panel ARTIFACT name cannot be a deliverable candidate."""
    normalized = str(filename or "").strip().replace("\\", "/")
    allowed_contract_paths = _normalized_paths(session.required_files)
    if session.materialization_plan:
        allowed_contract_paths.extend(
            name for name in _normalized_paths(session.materialization_plan.producing_files)
            if name not in allowed_contract_paths
        )
    if (session.collaboration_mode == "build_team" and allowed_contract_paths
            and normalized not in allowed_contract_paths):
        return (
            "artifact path does not exactly match the package contract; expected one of: "
            + ", ".join(allowed_contract_paths)
        )
    base = _basename(filename)
    if not base or base in {".", ".."}:
        return "artifact did not name a file"
    if session.delivery_root and base.casefold() == Path(session.delivery_root).name.casefold():
        return "artifact named the delivery folder instead of a file"
    # When the package declares its outputs, THOSE are the contract. Scraping
    # the prose instead reads the package's INPUTS as if they were its output:
    # wp_5 must consume research/*.json to author Escoffier.pdf, so the regex
    # concluded the deliverable had to be .json and rejected the PDF three
    # times, failing the run before the BUILD that produces it could be asked
    # for. The heuristic stays only for tasks that never declared a filename.
    if allowed_contract_paths:
        expected_suffixes = {Path(p).suffix.lower() for p in allowed_contract_paths}
    else:
        task = _execution_task(session)
        named_suffixes = {Path(m.group(1)).suffix.lower() for m in _FILENAME_RE.finditer(task)}
        direct_suffixes = {f".{ext.lower()}" for ext in re.findall(
            r"(?<![\w.])\.([a-z0-9]{1,10})\b", task, re.IGNORECASE)}
        expected_suffixes = named_suffixes | direct_suffixes
    expected_suffixes = {s for s in expected_suffixes if s and s != "."}
    suffix = Path(base).suffix.lower()
    if expected_suffixes and suffix not in expected_suffixes:
        return f"artifact filename does not match requested extension(s): {', '.join(sorted(expected_suffixes))}"
    return ""


def _is_strict_best_of_n(session: Session) -> bool:
    return bool(
        session.execution_profile == "best_of_n"
        or (session.routing_decision or {}).get("selected_route") == "best_of_n"
    )

_LOCAL_CANDIDATE_LINK = re.compile(
    r"\]\(\s*<?((?:[A-Za-z]:[\\/]|/)[^>\r\n)]*)>?\s*\)",
    re.IGNORECASE,
)


def _linked_candidate_envelope(
    session: Session,
    member: CouncilMember,
    content: str,
    call_started_at: float,
    store: LogStore,
) -> str:
    """Recover one freshly tool-written candidate referenced by a model reply.

    Some Codex CLI versions use their filesystem tool despite the explicit
    ARTIFACT contract, then return a Markdown download link. Only a single,
    current-call file inside GangOf8's own sandbox is eligible. This never reads
    arbitrary workspace/user paths and never guesses among multiple outputs.
    """
    roots = [
        (config.SANDBOX_ROOT / "cli-neutral").resolve(),
        (config.SANDBOX_ROOT / session.session_id).resolve(),
    ]
    eligible: list[Path] = []
    for raw in dict.fromkeys(_LOCAL_CANDIDATE_LINK.findall(content or "")):
        try:
            path = Path(raw.strip().strip("\"'")).resolve(strict=True)
            stat = path.stat()
        except (OSError, ValueError):
            continue
        if not path.is_file():
            continue
        if not any(path == root or root in path.parents for root in roots):
            continue
        # Files that predate this call can be leftovers from a different run.
        if stat.st_mtime < call_started_at - 2:
            continue
        if stat.st_size <= 0 or stat.st_size > config.BEST_OF_N_LINKED_CANDIDATE_MAX_BYTES:
            continue
        if _candidate_artifact_problem(session, path.name):
            continue
        eligible.append(path)
    if len(eligible) != 1:
        return ""
    path = eligible[0]
    try:
        body = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    store.log_event(
        session.session_id,
        "candidate_file_recovered",
        {"agent": member.agent, "file": path.name, "chars": len(body)},
    )
    return f"ARTIFACT: {path.name}\n{body}\nEND_ARTIFACT"


def _refresh_candidate_author_metrics(session: Session) -> None:
    """Expose artifact acceptance separately from mere model-call success."""
    if not _is_strict_best_of_n(session):
        return
    actions = [
        action for action in session.proposed_actions
        if action.kind == "write_file"
        and action.role == Role.panelist
        and action.status == "executed"
        and (action.content or "").strip()
    ]
    accepted_agents = list(dict.fromkeys(
        (action.args or {}).get("package_author")
        or (action.filename.split("__", 1)[0] if "__" in action.filename else "")
        for action in actions
    ))
    accepted_agents = [agent for agent in accepted_agents if agent]
    expected_agents = list(dict.fromkeys(seat for seat in session.panel if seat))
    evaluated = bool((session.candidate_metrics or {}).get("runtime_evaluated"))
    session.candidate_metrics = {
        **(session.candidate_metrics or {}),
        "expected": len(expected_agents),
        "authored": len(actions),
        "accepted_agents": accepted_agents,
        "missing_authors": [
            agent for agent in expected_agents if agent not in accepted_agents
        ],
        "runtime_evaluated": evaluated,
        "runnable": (
            (session.candidate_metrics or {}).get("runnable") if evaluated else None
        ),
    }


def _capture_panel_artifacts(
    session: Session, member: CouncilMember, content: str,
    governance: Governance, store: LogStore,
) -> bool:
    """A panel seat that wrote a COMPLETE file gets it saved into the council
    sandbox IMMEDIATELY, namespaced to the seat (codex__index.html) so seven
    parallel takes can never clobber one another or the deliverable. These are
    advisory drafts the lead can read/compare (they appear in its readable
    list) — they never count as the delivery itself (_has_proposals excludes
    the panelist role), so materialization/salvage still guard the pipeline."""
    captured = False
    for a in _parse_proposals(session.session_id, content, role=Role.panelist,
                              author=member.agent):
        if a.kind in {"install_deps", "build_artifact"}:
            plan = session.materialization_plan
            if (session.collaboration_mode != "build_team" or not plan
                    or str(plan.mode.value) != "build"
                    or member.agent != session.work_package_owner):
                continue
            if a.kind == "build_artifact":
                declared = {item.strip().replace("\\", "/") for item in
                            str(a.args.get("produces") or "").split(",") if item.strip()}
                expected = {name.replace("\\", "/") for name in
                            (plan.build.outputs if plan.build else [])}
                if declared != expected:
                    store.log_event(
                        session.session_id, "panel_build_rejected",
                        {"agent": member.agent, "declared": sorted(declared),
                         "expected": sorted(expected)},
                    )
                    continue
            a.role = Role.implementer
            a.args["package_author"] = member.agent or ""
            with _SESSION_LOCK:
                duplicate = any(
                    existing.kind == a.kind and existing.args == a.args
                    for existing in session.proposed_actions
                )
                if not duplicate:
                    session.proposed_actions.append(a)
                    store.log_event(
                        session.session_id, "package_materialization_action_captured",
                        {"agent": member.agent, "kind": a.kind,
                         "command": a.args.get("command", ""),
                         "produces": a.args.get("produces", "")},
                    )
                    store.save_session(session)
            continue
        if a.kind != "write_file":
            continue  # edits/tests/promotes in a panel take are advice, not actions
        problem = _candidate_artifact_problem(session, a.filename)
        if problem:
            store.log_event(session.session_id, "panel_artifact_rejected",
                            {"agent": member.agent, "file": a.filename, "reason": problem})
            continue
        contract_filename = a.filename.replace("\\", "/")
        # Encode the structural path in the advisory filename so two files with
        # the same basename cannot clobber one another in the sandbox.
        namespaced_path = contract_filename.replace("/", "__")
        fn = f"{member.agent}__{namespaced_path}"
        a.filename = fn
        a.args["filename"] = fn
        # Preserve the exact contracted path before namespacing the sandbox
        # draft.  Basename-only adoption was ambiguous for e.g. two index.js
        # files in different folders and could not safely enforce assignments.
        a.args["contract_filename"] = contract_filename
        a.args["package_author"] = member.agent
        # Build-team owner drafts are an internal handoff, not an executable
        # namespaced artifact.  Capture their bytes for exact-path adoption and
        # avoid generating a fake God-mode scope denial for a scratch filename.
        if session.collaboration_mode == "build_team":
            a.status = "captured"
            path = None
            captured = True
        else:
            governance.authorize_action(session, a)
        if session.collaboration_mode != "build_team" and a.status != "denied":
            try:
                if (session.worker_lease
                        and not store.lease_is_current(session.session_id, session.worker_lease)):
                    raise SessionCancelled()
                path = executor.execute(session, a, store.data_dir)
                a.status = "executed"
            except ExecutionError as e:
                _record_action_execution_failure(session, a, e)
                path = None
        elif session.collaboration_mode != "build_team":
            path = None
        with _SESSION_LOCK:
            session.proposed_actions.append(a)
            if a.status == "executed":
                captured = True
                if path and path not in session.files_changed:
                    session.files_changed.append(path)
                store.log_event(session.session_id, "panel_artifact_saved",
                                {"agent": member.agent, "file": fn,
                                 "chars": len(a.content or "")})
            _refresh_candidate_author_metrics(session)
            store.save_session(session)
    return captured

# Filenames mentioned anywhere (main.py, requirements.txt) — used to recover the
# intended file set when the implementer described files instead of emitting them.
_FILENAME_RE = re.compile(
    r"\b([\w\-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb|php|c|cpp|h|hpp|cs|md|txt|"
    r"json|ya?ml|toml|ini|cfg|csv|html|css|scss|sh|bat|ps1|sql))\b",
    re.IGNORECASE,
)


def materialize_prompt(session: Session, filename: str) -> str:
    return (
        f"Task: {_execution_task(session)}\n"
        f"{_GOVERNANCE_CONTEXT}"
        f"Output the COMPLETE contents of the file '{filename}' and NOTHING else: no "
        "explanation, no commentary, no markdown code fences — just the raw file body, "
        "ready to save verbatim, consistent with the agreed design below.\n"
        f"Agreed design / context:\n{_recent_context(session, limit=6)}"
    )


def _intended_filenames(session: Session) -> list[str]:
    """The files this task means to produce: explicit ARTIFACT names first, then
    any filename-like tokens in the lead's draft and the task text. Fallback for
    revision follow-ups: a task like 'slow the ghosts down' names no file and a
    flubbed lead draft may name none either — but the file being revised sits in
    the established folder and the panel discussed it by name all round.
    Established files mentioned in at least two contributions are the intended
    targets (the two-mention bar keeps a stray one-off reference — e.g. a seat
    recalling an earlier run's mistaken artifact — out)."""
    draft = next(
        (c for c in reversed(session.contributions) if c.role in (Role.lead, Role.implementer)),
        None,
    )
    text = "\n".join([
        draft.content if draft else "", _requested_names_text(session),
        *(a["name"] for a in session.attachments if a.get("kind") == "text"),
    ])
    # the coordinator's own copies of a long attachment are never outputs
    seen: set[str] = {p.lower() for a in session.attachments for p in a.get("parts") or []}
    out: list[str] = []
    for m in list(_ARTIFACT_MARKER.finditer(text)) + list(_FILENAME_RE.finditer(text)):
        name = m.group(1).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    if out or not session.established_root:
        return out[: config.MAX_ARTIFACT_FILES]
    try:
        delivered = [p.name for p in Path(session.established_root).iterdir() if p.is_file()]
    except (OSError, ValueError):
        return []
    bodies = [(c.content or "").lower() for c in session.contributions]
    mentioned = [(sum(1 for b in bodies if name.lower() in b), name) for name in delivered]
    return [name for n, name in sorted(mentioned, reverse=True)
            if n >= 2][: config.MAX_ARTIFACT_FILES]

# A panelist pastes the whole file inside a ```fence (they're told NOT to emit
# ARTIFACT blocks — only the lead materializes). This recovers that body.
_FENCE_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)\n?```", re.S)


def _salvage_filename(session: Session, block: str, full_text: str) -> str:
    """Pick a filename for a salvaged panel artifact: an intended name of the
    right type, else a filename the panelist named in prose ('save as X'), else a
    type default."""
    head = block.lstrip()[:400].lower()
    is_html = "<!doctype" in head or "<html" in head
    for n in _intended_filenames(session):
        if not is_html or n.lower().endswith((".html", ".htm")):
            return _basename(n)
    pat = (r"\b([\w.\-/\\]+\.html?)\b" if is_html
           else r"\b([\w.\-/\\]+\.(?:js|mjs|css|py|json|svg|txt|md))\b")
    m = re.search(pat, full_text, re.IGNORECASE)
    if m:
        return _basename(m.group(1))
    return "index.html" if is_html else "output.txt"


def _target_is_html(session: Session) -> bool:
    """Does this task deliver an HTML file? True if an intended name ends in
    .html, the established folder already holds one (a revision), or the task
    explicitly says so. Used to reject non-file snippets during salvage."""
    if any(n.lower().endswith((".html", ".htm")) for n in _intended_filenames(session)):
        return True
    root = session.established_root
    if root:
        try:
            if any(p.suffix.lower() in (".html", ".htm") for p in Path(root).glob("*.htm*")):
                return True
        except OSError:
            pass
    return ".html" in _execution_task(session).lower()


def _is_complete_file(raw: str, want_html: bool) -> bool:
    """A salvageable block must be a WHOLE file, not a patch/snippet. Panelists
    giving revision advice paste fragments ('add this function') — those must
    never be shipped. For an HTML target, require a full document; otherwise
    require a complete-looking HTML doc or a substantial standalone block."""
    low = raw.strip().lower()
    complete_html = ("<!doctype html" in low or "<html" in low) and "</html>" in low
    if want_html:
        return complete_html
    return complete_html or len(raw.strip()) >= 1500


def _best_panel_artifact(session: Session):
    """The largest COMPLETE file any panelist pasted in a code fence, cleaned.
    Snippets/patches are rejected so a lead failure never ships a fragment.
    Returns (agent, filename, body) or None."""
    want_html = _target_is_html(session)
    best = None
    for c in session.contributions:
        if c.role != Role.panelist or not c.content:
            continue
        for m in _FENCE_BLOCK_RE.finditer(c.content):
            raw = m.group(1)
            if not _is_complete_file(raw, want_html):
                continue
            fn = _salvage_filename(session, raw, c.content)
            body = _clean_artifact_body(raw, fn)
            if len(body.strip()) < 800:  # a real single-file deliverable, not a stub
                continue
            if best is None or len(body) > len(best[2]):
                best = (c.agent, fn, body)
    return best


def _salvage_from_panel(session: Session, store: LogStore) -> None:
    """Last-resort recovery when the lead failed to produce a file (timed out or
    errored). Panelists routinely paste the entire, working file inline; extract
    the best one and propose writing + promoting it, so a lead failure delivers
    that work instead of shipping nothing."""
    art = _best_panel_artifact(session)
    if not art:
        return
    agent_name, filename, body = art
    sid = session.session_id
    _append_proposals(session, store, [
        ProposedAction(session_id=sid, kind="write_file", role=Role.implementer,
                       filename=filename, content=body, authors=[agent_name],
                       args={"filename": filename, "content": body}),
        ProposedAction(session_id=sid, kind="promote", role=Role.implementer,
                       filename=filename, args={"filename": filename}),
    ])
    session.unresolved.append(
        f"lead produced no file; salvaged a complete artifact from panel seat "
        f"'{agent_name}' ({filename}, {len(body)} chars)")
    store.log_event(sid, "panel_artifact_salvaged",
                    {"agent": agent_name, "filename": filename, "chars": len(body)})


# ---------------------------------------------------------------------------
# Best-of-N: every panel seat authors a complete candidate; independent judges
# score them blindly; the highest-scoring FILE ships (a real model's code, not
# a lead re-author). Owner directive 2026-07-05.
# ---------------------------------------------------------------------------
def _collect_candidates(session: Session) -> list[dict]:
    """The complete candidate files panel seats authored (captured namespaced
    as '<agent>__<base>'). One entry per namespaced file: {agent, base,
    namespaced, content}. The agent comes from the filename prefix — the
    capture stamps role=panelist, not the origin model."""
    seen: dict[str, dict] = {}
    for a in session.proposed_actions:
        if a.kind != "write_file" or a.role != Role.panelist:
            continue
        fn = a.filename or ""
        if "__" not in fn or not (a.content or "").strip():
            continue
        agent, base = fn.split("__", 1)
        seen[fn] = {"agent": agent, "base": base, "namespaced": fn, "content": a.content}
    return list(seen.values())


def _norm_base(name: str) -> str:
    """Grouping key that collapses COSMETIC filename differences so candidates for
    the same single-file deliverable compete together even when models disagree on
    separators or case — spaceinvaders.html, space-invaders.html and
    space_invaders.html are one deliverable, not three. The extension is kept so
    genuinely different outputs (game.html vs styles.css) still separate. (Live:
    six Space Invaders candidates fractured 2/2/2 by these three spellings and
    only ONE group of 2 was ever judged — the other four were silently dropped.)"""
    b = _basename(name).lower()
    stem, dot, ext = b.rpartition(".")
    if not dot:
        stem, ext = b, ""
    stem = re.sub(r"[^a-z0-9]", "", stem) or stem
    return f"{stem}.{ext}" if ext else stem


def _dominant_base_group(session: Session, candidates: list[dict]) -> list[dict]:
    """Candidates for ONE deliverable. Seats disagree on the filename (live:
    index.html vs centipede.html vs centipede_clone.html for the same game), so
    group by NORMALIZED base name and take the most-agreed group — preferring a
    base that matches a file already in the established folder (a revision's name)."""
    groups: dict[str, list[dict]] = {}
    for c in candidates:
        groups.setdefault(_norm_base(c["base"]), []).append(c)
    established = set()
    if session.established_root:
        try:
            established = {p.name.lower() for p in Path(session.established_root).iterdir()
                          if p.is_file()}
        except OSError:
            pass
    return max(groups.values(), key=lambda g: (
        any(_basename(c["base"]).lower() in established for c in g),  # revision target wins
        len(g),                                                       # most candidates
        sum(len(c["content"]) for c in g),                           # most total content
    ))


def _candidate_pool(session: Session, candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    """(judged, dropped). Best-of-N gives each seat ONE complete candidate for
    the SAME single deliverable, and seats routinely NAME it differently — a
    task may even invite an author-chosen title ("name it to fit the series").
    Differently-named SINGLE files are alternative takes on the one deliverable,
    not different deliverables, so JUDGE THEM ALL and let the blind vote pick
    (the winner ships under its own name). Dropping the minority filename group
    here is what silently discarded 3 of 5 legitimate story candidates — one of
    the dropped names was the eventual winner's rival, and better drafts than the
    judged pair sat in the dropped group.

    Only when a seat produced MULTIPLE files (a genuine multi-file project, where
    a filename is a meaningful identity — game.html vs styles.css) do we fall
    back to the dominant-base group, which keeps one coherent deliverable set."""
    from collections import Counter
    per_agent = Counter(c["agent"] for c in candidates)
    if per_agent and max(per_agent.values()) == 1:
        return candidates, []  # single file per seat → every seat's take competes
    group = _dominant_base_group(session, candidates)
    return group, [c for c in candidates if c not in group]


def _judge_one(judge: CouncilMember, prompt: str, call: AgentCall, n: int) -> tuple:
    """One judge's blind read, fan-out-safe: (judge, scores, winner, defects,
    error). Only agent/budget failures are folded into the tuple; cancellation
    propagates."""
    try:
        # judges read every candidate in full — reading headroom, not the quick
        # per-seat default
        ans = call(judge, prompt, config.JUDGE_TIMEOUT)
    except (AgentError, BudgetExceeded) as e:
        return judge, {}, None, [], str(e)
    scores, winner, defs = rounds.parse_candidate_scores(ans.content, n)
    return judge, scores, winner, defs, None


def _score_candidates(session: Session, judges: list[CouncilMember], group: list[dict],
                      call: AgentCall, store: LogStore, source: str = ""):
    """Blind scoring: each judge sees every candidate's full body labeled
    'Candidate N' (author hidden), scores 0-JUDGE_SCORE_MAX on the criteria and
    names a winner. `source` (when the task named one) is the reference the output
    must match — injected so judges can weigh structural fidelity instead of
    scoring prose in a vacuum. Returns (ordered, agg_score, first_place_votes,
    defects, judge_count). Deterministic candidate order (by namespaced name) →
    blind but resume-stable, no RNG.

    Judges run in PARALLEL waves (each call reads the entire candidate corpus,
    so serial judging was the pipeline's single largest wall-clock block). A
    unanimous first wave with at least JUDGE_EARLY_STOP_MIN_VOTES real votes
    decides outright; only a split vote convenes the remaining judges."""
    ordered = sorted(group, key=lambda c: c["namespaced"])
    n = len(ordered)
    labeled = [(f"Candidate {i + 1}", c["content"], c.get("_runtime") or "") for i, c in enumerate(ordered)]
    # Each judge reads the candidates from a different starting point, so no
    # seat is always read first. The numbers stay the same for everyone.
    prompts = {
        judge.agent: rounds.score_candidates_prompt(
            session, labeled[k % n:] + labeled[:k % n], source)
        for k, judge in enumerate(judges)
    }
    # An author does not score or vote for its own file. With only two
    # candidates that would leave each scored by its rival alone, so both
    # judges' comparisons count in full there.
    own = {c["agent"]: i + 1 for i, c in enumerate(ordered)} if n > 2 else {}
    own_scores_dropped = {i + 1: 0 for i in range(n)}
    sid = session.session_id
    agg = {i + 1: 0 for i in range(n)}
    votes = {i + 1: 0 for i in range(n)}
    defects: dict[int, list[str]] = {i + 1: [] for i in range(n)}
    judged = 0

    def tally(results: list[tuple]) -> None:
        # runs on the coordinating thread after each wave — no locking needed
        nonlocal judged
        for judge, scores, winner, defs, error in results:
            if error is not None:
                store.log_event(sid, "judge_dropped", {"agent": judge.agent, "error": error[:120]})
                session.unresolved.append(f"judge '{judge.agent}' dropped during best-of-N scoring: {error}")
                continue
            if not scores and winner is None:
                continue
            judged += 1
            mine = own.get(judge.agent)
            if mine:
                own_scores_dropped[mine] += 1
                scores = {idx: s for idx, s in scores.items() if idx != mine}
                if winner == mine:
                    winner, defs = max(scores, key=scores.get, default=None), []
            for idx, s in scores.items():
                agg[idx] += s
            if winner:
                votes[winner] += 1
                defects[winner].extend(defs)
            store.log_event(sid, "candidate_scored",
                            {"judge": judge.agent, "scores": scores, "winner": winner})

    first, rest = judges[:config.JUDGE_FIRST_WAVE], judges[config.JUDGE_FIRST_WAVE:]
    if first:
        tally(_fan_out(session, first, lambda j: _judge_one(j, prompts[j.agent], call, n), "judge"))
    named = [i for i, v in votes.items() if v > 0]
    unanimous = (len(named) == 1 and votes[named[0]] == judged
                 and judged >= config.JUDGE_EARLY_STOP_MIN_VOTES)
    if rest and unanimous:
        store.log_event(sid, "judge_vote_early_stop",
                        {"winner": named[0], "votes": judged, "skipped": len(rest)})
    elif rest:
        tally(_fan_out(session, rest, lambda j: _judge_one(j, prompts[j.agent], call, n), "judge"))
    for idx, dropped in own_scores_dropped.items():
        if dropped and judged > dropped:  # same scale as candidates every judge scored
            agg[idx] = round(agg[idx] * judged / (judged - dropped))
    return ordered, agg, votes, defects, judged


def _candidate_rank(ordered: list[dict], agg: dict, votes: dict, i: int) -> tuple:
    """Score, then votes. A dead heat is settled by a content hash: file length
    rewarded padding, and list order always favoured the same seat."""
    return (agg[i + 1], votes[i + 1],
            hashlib.sha256(ordered[i]["content"].encode("utf-8")).hexdigest())


def _apply_reply_edits(content: str, reply: str, sid: str) -> tuple[str, int]:
    """Apply a reply's surgical EDIT blocks to `content` in-memory (unique-OLD →
    NEW), never a rewrite. Returns (content, edits_applied)."""
    applied = 0
    for a in _parse_proposals(sid, reply):
        if a.kind != "edit_file":
            continue
        old = (a.args.get("old") or "").replace("\r\n", "\n").replace("\r", "\n")
        new = (a.args.get("new") or "").replace("\r\n", "\n").replace("\r", "\n")
        norm = content.replace("\r\n", "\n")
        if old and norm.count(old) == 1:
            content = norm.replace(old, new, 1)
            applied += 1
    return content, applied


def _try_next_candidate(session: Session, store: LogStore) -> bool:
    """Replace a winner whose BUILD failed with the next-ranked candidate.

    Judges score a candidate by READING it. For a binary deliverable the only
    property that finally decides the run is whether it RUNS, and nothing knows
    that until the approved build executes. So a failed build is not
    automatically an authoring defect to repair -- it is often just this
    candidate, while four others sit unexecuted in the sandbox.

    A live run ended exactly there: five generators authored, the winner
    crashed on an import, the repair asked the same seat to fix the same file
    twice, and the run died having executed one candidate out of five.

    This costs no model call and needs no new approval. The winner ships to a
    fixed filename, so swapping the bytes lets the command the human already
    approved run again unchanged. Each candidate is offered at most once.
    """
    if not session.candidate_fallbacks and not session.candidate_fallback_groups:
        return False
    pool = {c.get("namespaced"): c for c in _collect_candidates(session)}
    while session.candidate_fallback_groups:
        group = session.candidate_fallback_groups.pop(0)
        candidates = [pool.get(name) for name in group]
        if not candidates or any(
                candidate is None
                or not (candidate.get("content") or "").strip()
                for candidate in candidates):
            continue
        agents = sorted({candidate.get("agent") for candidate in candidates})
        store.log_event(
            session.session_id,
            "candidate_fallback_group_shipped",
            {
                "agents": agents,
                "files": [candidate["base"] for candidate in candidates],
                "remaining_groups": len(session.candidate_fallback_groups),
                "reason": "the primary producer build failed",
            },
        )
        session.unresolved.append(
            "primary build failed; activated the council's atomic hot standby"
        )
        # Re-arm as 'proposed', never 'captured': _execute_actions only drives
        # proposed/approved actions, so a captured source or BUILD is silently
        # skipped and the standby never runs. A prior approval still matches
        # by action_id, so no new human decision is created.
        for action in session.proposed_actions:
            if action.kind == "build_artifact" and action.status == "failed":
                action.status = "proposed"
                action.error = ""
                action.failure_layer = ""
                action.args["candidate_failover"] = ",".join(agents)
        for candidate in candidates:
            _ship_winner(
                session, store, candidate["base"], candidate["content"],
                [candidate["agent"]],
            )
        store.save_session(session)
        return True
    while session.candidate_fallbacks:
        nxt = session.candidate_fallbacks.pop(0)
        cand = pool.get(nxt)
        if not cand or not (cand.get("content") or "").strip():
            continue
        base = _basename(cand["base"])
        store.log_event(session.session_id, "candidate_fallback_shipped",
                        {"agent": cand.get("agent"), "file": base,
                         "from": nxt, "remaining": len(session.candidate_fallbacks),
                         "reason": "the previous candidate's build did not produce the deliverable"})
        session.unresolved.append(
            f"build failed for the voted winner; shipped {cand.get('agent')}'s "
            f"candidate instead")
        # The previous rejection described a file that is no longer there.
        # Leaving it 'failed' would feed _repair_missing_deliverable a stale
        # error and send the next round chasing a defect this candidate may
        # not have -- the exact trap that made a repair round re-propose an
        # install for a wrong-import crash.
        for a in session.proposed_actions:
            if a.kind == "build_artifact" and a.status == "failed":
                a.status = "proposed"
                a.error = ""
                a.failure_layer = ""
                a.args["candidate_failover"] = cand.get("agent")
        _ship_winner(session, store, base, cand["content"], [cand["agent"]])
        store.save_session(session)
        return True
    return False


def _ship_winner(session: Session, store: LogStore, base: str, content: str,
                 authors: list[str]) -> None:
    """Propose write+promote of the chosen file (delivery still gated by the
    human approval and the runtime verification).

    Panel candidates deliberately use basename-only scratch names so competing
    seats cannot create arbitrary directory trees.  A goal's accepted contract
    is different: its one required output may be ``src/app.js``.  Restore that
    exact, already-validated relative path for the final write/promote; otherwise
    a candidate could visibly succeed while delivery silently landed at
    ``app.js`` and the next milestone read the wrong file.
    """
    sid = session.session_id
    filename = base
    if (session.materialization_plan
            and session.materialization_plan.mode == MaterializationMode.build
            and len(session.materialization_plan.producing_files) == 1):
        producer = session.materialization_plan.producing_files[0]
        if Path(producer).suffix.lower() == Path(base).suffix.lower():
            filename = producer
    if len(session.required_files) == 1:
        required = session.required_files[0]
        if Path(required).suffix.lower() == Path(base).suffix.lower():
            filename = required
    content = _clean_artifact_body(content, filename)
    existing = next(
        (action for action in reversed(session.proposed_actions)
         if (action.kind == "write_file" and action.role != Role.panelist
             and action.filename.replace("\\", "/") == filename.replace("\\", "/"))),
        None,
    )
    if existing is not None:
        # Replace the already ordered source action in place so it executes
        # before the reset BUILD action. Appending a new write after BUILD made
        # the supposed fallback rerun the broken producer first.
        existing.content = content
        existing.args["content"] = content
        existing.authors = list(authors)
        existing.status = "proposed"
        existing.error = ""
        existing.failure_layer = ""
        if not any(
            action.kind == "promote" and action.filename == filename
            for action in session.proposed_actions
        ):
            _append_proposals(session, store, [
                ProposedAction(
                    session_id=sid, kind="promote", role=Role.implementer,
                    filename=filename, args={"filename": filename},
                )
            ])
        return
    _append_proposals(session, store, [
        ProposedAction(session_id=sid, kind="write_file", role=Role.implementer,
                       filename=filename, content=content, authors=list(authors),
                       args={"filename": filename, "content": content}),
        ProposedAction(session_id=sid, kind="promote", role=Role.implementer,
                       filename=filename, args={"filename": filename}),
    ])


def _chair_finish(session: Session, ordered: list[dict], agg: dict, votes: dict,
                  defects: dict, wi: int, call: AgentCall, store: LogStore,
                  source: str = "", governance: Optional[Governance] = None,
                  ) -> tuple[int, str, int, str, Optional[IntegrationProposal]]:
    """The strong CODIFIER's SINGLE finishing pass, replacing the old chair
    review → fix pass → integration review chain (three serial calls, each
    re-reading the same candidate bodies): in one reply it RATIFIES the vote's
    winner or OVERRIDES to the runner-up, fixes the chosen file with surgical
    EDIT blocks, and — when integration review is on — decides whether a
    cross-candidate merge is worth offering. Returns (final_index, content,
    edits_applied, action, integration). Degrades to the raw vote result if the
    codifier is absent or errs — the vote is never lost."""
    fallback = (wi, ordered[wi]["content"], 0, "vote (no chair)", None)
    who = _codifier(session)
    if not (who and who.active) or len(ordered) < 2:
        return fallback
    sid = session.session_id
    order = sorted(range(len(ordered)),
                   key=lambda i: _candidate_rank(ordered, agg, votes, i), reverse=True)
    win_i, run_i = order[0], order[1]
    # A goal milestone never pauses mid-goal for a human merge decision — the
    # chosen winner ships and the run keeps moving (unattended goals used to
    # stall up to once per milestone waiting on this choice).
    offer_integration = bool(session.integration_review_enabled
                             and len(ordered) >= 2
                             and session.task.source != "goal")
    if session.integration_review_enabled and not offer_integration:
        store.log_event(sid, "integration_skipped_goal", {})
    deliverable = _basename(ordered[win_i]["base"])

    def block(i: int, role: str) -> dict:
        judge_defs = list(dict.fromkeys(defects[i + 1]))[:20] if role != "alternative" else []
        return {"label": i + 1, "role": role, "score": agg[i + 1], "votes": votes[i + 1],
                "content": ordered[i]["content"], "judge_defects": judge_defs}

    cands = [block(win_i, "VOTE WINNER"), block(run_i, "runner-up")]
    if offer_integration:
        cands += [block(i, "alternative") for i in range(len(ordered)) if i not in (win_i, run_i)]
    prompt = rounds.chair_finish_prompt(session, cands, deliverable, offer_integration, source)
    try:
        ans = call(who, prompt)
    except (AgentError, BudgetExceeded):
        return fallback
    if governance is not None:
        # a chair that answers with a SKILL request (live: it asked to read the
        # source instead of deciding) gets the read resolved and is re-called
        ans = _resolve_skill_requests(session, who, prompt, ans, call, governance,
                                      store, recall=call)
    chosen, overrode, chair_defects = rounds.parse_chair_decision(ans.content, win_i + 1, run_i + 1)
    final_i = run_i if (overrode and chosen == run_i + 1) else win_i
    if final_i != win_i:
        store.log_event(sid, "chair_overrode",
                        {"from": win_i + 1, "to": run_i + 1, "reason": ans.content.strip()[:160]})
        action = f"chair overrode the vote to Candidate {run_i + 1}"
    else:
        store.log_event(sid, "chair_ratified", {"winner": win_i + 1})
        action = "chair ratified the vote"
    final_base = _basename(ordered[final_i]["base"])
    content, applied = _apply_reply_edits(ordered[final_i]["content"], ans.content, sid)
    cleaned = _clean_artifact_body(content, final_base)
    if cleaned != content:
        content = cleaned
        store.log_event(sid, "winner_protocol_header_stripped", {"file": final_base})
    registered = list(dict.fromkeys(defects[final_i + 1]))[:20]
    resolutions = rounds.parse_defect_resolutions(ans.content)
    missing_resolutions = [
        f"D{i}" for i in range(1, len(registered) + 1)
        if f"D{i}" not in resolutions
    ]
    all_defects = list(dict.fromkeys([*registered, *chair_defects]))[:20]
    session.quality_gate.update({
        "judge_defects": all_defects,
        "chair_resolutions": resolutions,
        "chair_missing_resolutions": missing_resolutions,
    })
    if missing_resolutions:
        store.log_event(
            sid, "chair_defect_closure_incomplete",
            {"file": final_base, "missing": missing_resolutions},
        )
    flagged = list(dict.fromkeys(chair_defects or registered))[:20]
    if applied:
        store.log_event(sid, "winner_fixes_applied", {"file": final_base, "applied": applied})
    elif flagged:
        # The chair returned no usable edits for the flagged defects. Ship the
        # winner, but SURFACE the unaddressed defects rather than shipping
        # them silently.
        store.log_event(sid, "winner_fixes_none", {"file": final_base, "defects": len(flagged)})
        session.unresolved.append(
            f"{final_base} has {len(flagged)} flagged defect(s) the chair did not apply; "
            "they are pending the independent frontier release gate: "
            + "; ".join(d[:90] for d in flagged[:3]))
    integration = None
    if offer_integration:
        integration = _parse_integration_offer(
            session, deliverable, content, final_i, ordered, agg, votes, ans.content, store)
    return final_i, content, applied, action, integration


def _chair_recover(session: Session, crashers: list[dict], call: AgentCall,
                   store: LogStore) -> Optional[dict]:
    """Every candidate crashed — the strong codifier repairs the most complete
    attempt to RUN, rather than discarding the panel's work and starting from
    nothing. Returns {agent, base, content} (re-verified to run) or None."""
    who = _codifier(session)
    if not (who and who.active) or not crashers:
        return None
    target = max(crashers, key=lambda c: len(c["content"]))
    base = _basename(target["base"])
    sid = session.session_id
    try:
        ans = call(who, rounds.chair_recover_prompt(
            session, base, target["content"], target.get("_error", "unknown")))
    except (AgentError, BudgetExceeded):
        return None
    content, applied = _apply_reply_edits(target["content"], ans.content, sid)
    if not applied:
        return None
    ran, testable, detail, _dyn = smoke.smoke_source(
        content, Path(base).suffix or ".html", prelude=_runtime_prelude(session, base))
    if not ran:
        store.log_event(sid, "chair_recover_failed", {"file": base, "detail": detail})
        return None
    store.log_event(sid, "chair_recovered", {"agent": target["agent"], "file": base, "edits": applied})
    return {"agent": target["agent"] + " (chair-repaired)", "base": base, "content": content,
            "authors": [target["agent"], ans.agent]}


def _parse_integration_offer(
    session: Session, filename: str, winner_content: str, winner_index: int,
    ordered: list[dict], agg: dict[int, int], votes: dict[int, int],
    reply: str, store: LogStore,
) -> Optional[IntegrationProposal]:
    """Validate a merge the chair offered inside its finishing reply (SYNERGY:
    YES + a complete ARTIFACT). A separately validated proposal for the human,
    never an automatic rewrite; the chosen winner stays the default."""
    offered, rationale, sources = rounds.parse_integration_decision(reply)
    if not offered:
        store.log_event(session.session_id, "integration_not_offered", {})
        return None
    writes = [a for a in _parse_proposals(session.session_id, reply)
              if a.kind == "write_file" and _basename(a.filename) == filename and a.content.strip()]
    if len(writes) != 1 or writes[0].content == winner_content:
        store.log_event(session.session_id, "integration_rejected", {"reason": "missing or unchanged artifact"})
        return None
    content = writes[0].content
    ran, testable, detail, _dynamic = smoke.smoke_source(
        content, Path(filename).suffix or ".html", prelude=_runtime_prelude(session, filename))
    if testable and not ran:
        store.log_event(session.session_id, "integration_rejected", {"reason": "runtime failure", "detail": detail})
        return None
    codifier = _codifier(session)
    proposal = IntegrationProposal(
        filename=filename,
        content=content,
        author=codifier.agent if codifier else "",
        rationale=rationale or "The codifier identified complementary implementation details.",
        source_candidates=sources,
        winner_agent=ordered[winner_index].get("agent", ""),
        winner_score=agg.get(winner_index + 1),
        winner_votes=votes.get(winner_index + 1),
        runtime_checked=bool(testable),
    )
    store.log_event(
        session.session_id, "integration_offered",
        {"file": filename, "sources": sources, "chars": len(content), "runtime_checked": testable},
    )
    return proposal


def _independent_frontier_release_gate(
    session: Session, council: Council, winner_agent: str, filename: str,
    content: str, call: AgentCall, store: LogStore,
) -> tuple[str, int, str]:
    """Require read-only semantic acceptance by an independent frontier seat."""
    if not session.required_frontier_authors:
        return content, 0, "not required"
    chair = _codifier(session)
    excluded = {winner_agent}
    if chair:
        excluded.add(chair.agent)
    unique: dict[str, CouncilMember] = {}
    for member in council.members:
        if (member.active and member.agent in _frontier_seats(session)
                and member.agent not in unique):
            unique[member.agent] = member
    verifier = next(
        (unique[agent] for agent in _frontier_seats(session)
         if agent in unique and agent not in excluded),
        None,
    )
    if verifier is None:
        # With two frontier seats, one wins and the other chairs, so nobody
        # frontier is left: a live Council run with six finished reports
        # failed here while Gemini, which had just judged them, sat idle.
        # Any other seat that worked in THIS run is still independent of the
        # winner and the chair (a dropped seat's contribution is removed).
        worked = {c.agent for c in session.contributions if c.agent}
        verifier = next(
            (member for member in council.members
             if member.active and member.agent in worked
             and member.agent not in excluded and member.agent != "system"),
            None,
        )
        if verifier is not None:
            store.log_event(
                session.session_id, "release_verifier_fallback",
                {"agent": verifier.agent,
                 "reason": "no independent frontier seat remained after "
                           f"excluding winner {winner_agent!r} and chair "
                           f"{chair.agent if chair else 'none'!r}"},
            )
    if verifier is None:
        raise QualityGateFailed(
            "no independent frontier release engineer remained after excluding "
            f"winner {winner_agent!r} and chair {chair.agent if chair else 'none'!r}"
        )
    sid = session.session_id
    defects = list(session.quality_gate.get("judge_defects") or [])
    resolutions = dict(session.quality_gate.get("chair_resolutions") or {})
    criteria = rounds.canonical_acceptance_criteria(session)
    for attempt in range(max(1, config.FRONTIER_VERIFY_ATTEMPTS)):
        prompt = rounds.frontier_release_prompt(
            session, [(filename, content)], defects, resolutions,
            repair_attempt=attempt,
        )
        try:
            answer = call(verifier, prompt, config.FRONTIER_VERIFY_TIMEOUT)
        except (AgentError, BudgetExceeded) as e:
            raise QualityGateFailed(
                f"independent verifier {verifier.agent} did not complete: {e}"
            ) from e
        report = rounds.parse_frontier_review(
            answer.content, criteria, reviewer=verifier.agent,
            checkpoint_id=session.candidate_checkpoint_id,
        )
        session.review_attempts.append(report)
        checks = [
            {
                "id": item.criterion_id,
                "status": item.status.upper(),
                "detail": item.detail,
            }
            for item in report.criteria
        ]
        expected = {item.criterion_id for item in criteria}
        checked = {item.criterion_id for item in report.criteria}
        missing_checks = sorted(expected - checked)
        remaining = [
            str(item.get("description") or "")
            for item in report.defects if item.get("description")
        ]
        remaining.extend(
            f"{item.criterion_id}: {item.detail}"
            for item in report.criteria if item.status == "fail"
        )
        verdict = (
            "PASS" if report.status in {
                ReviewStatus.passed, ReviewStatus.nonblocking
            } else "UNAVAILABLE" if report.status == ReviewStatus.protocol_invalid
            else "FAIL"
        )
        session.quality_gate.update({
            "verifier": verifier.agent,
            "verdict": verdict,
            "review_status": report.status.value,
            "checks": checks,
            "remaining_defects": remaining,
            "missing_checks": missing_checks,
            "attempt": attempt + 1,
        })
        store.log_event(
            sid, "frontier_release_verdict",
            {"agent": verifier.agent, "verdict": verdict,
             "checks": len(checks), "defects": len(remaining),
             "attempt": attempt + 1},
        )
        if verdict == "PASS":
            return content, 0, verifier.agent
        if report.status == ReviewStatus.protocol_invalid:
            if attempt + 1 < config.FRONTIER_VERIFY_ATTEMPTS:
                continue
            raise QualityGateFailed(
                f"independent verifier {verifier.agent} did not complete the "
                f"review protocol: {report.protocol_detail}"
            )
        else:
            break
    raise QualityGateFailed(
        f"independent verifier {verifier.agent} rejected {filename}: "
        + "; ".join(item[:120] for item in session.quality_gate.get("remaining_defects", [])[:3])
    )


def _run_best_of_n(session: Session, council: Council, panel: list[CouncilMember],
                   call: AgentCall, codifier_call: AgentCall, store: LogStore,
                   governance: Optional[Governance] = None) -> Optional[dict]:
    """The full best-of-N pipeline: gate candidates on whether they RUN, panel
    judges score the survivors blindly (`call`), then the strong CODIFIER
    (`codifier_call` — the summarizer seat) ratifies or overrides the vote,
    finishes the winner, and — if nothing ran — recovers the best attempt.
    Returns a summary dict, or None to fall back to the author path (too few
    candidates or the vote collapsed). The lead only orchestrated getting here;
    the codify + examine stage is the strong model's job."""
    candidates = _collect_candidates(session)
    strict_best_of_n = _is_strict_best_of_n(session)
    expected_agents = list(dict.fromkeys(
        member.agent for member in panel
        if member.active and member.agent and member.agent != "system"
    ))
    authored_by_agent = Counter(candidate["agent"] for candidate in candidates)
    missing_expected = [
        agent for agent in expected_agents if not authored_by_agent.get(agent)
    ]
    if strict_best_of_n and missing_expected:
        session.unresolved.append(
            f"{len(missing_expected)} enabled model(s) did not produce a complete "
            "candidate: " + ", ".join(missing_expected)
        )
        store.log_event(
            session.session_id,
            "candidate_authors_missing",
            {
                "expected": expected_agents,
                "missing": missing_expected,
                "authored": sorted(authored_by_agent),
            },
        )
    if strict_best_of_n and any(
        authored_by_agent[agent] != 1 for agent in authored_by_agent
    ):
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates),
            "accepted_agents": sorted(authored_by_agent),
            "runnable": None,
            "runtime_evaluated": False,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "best-of-all requires exactly one complete comparable artifact per "
            "model; use Planned build for a multi-file product"
        )
    if strict_best_of_n and len(candidates) < config.BEST_OF_N_MIN_CANDIDATES:
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates),
            "accepted_agents": sorted(authored_by_agent),
            "runnable": None,
            "runtime_evaluated": False,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "best-of-all needs at least two complete candidates for comparison"
        )
    required_frontier = (
        list(dict.fromkeys(session.required_frontier_authors))
        if session.classification and session.classification.produces_output else []
    )
    authored_agents = {c["agent"] for c in candidates}
    missing_authored = [agent for agent in required_frontier if agent not in authored_agents]
    if missing_authored:
        session.candidate_metrics = {
            "expected": len(expected_agents),
            "authored": len(candidates), "runnable": None,
            "runtime_evaluated": False,
            "accepted_agents": sorted(authored_by_agent),
            "required_frontier": required_frontier,
            "missing_frontier_authors": missing_authored,
            "missing_authors": missing_expected,
        }
        raise QualityGateFailed(
            "required frontier author(s) produced no candidate: "
            + ", ".join(missing_authored)
        )
    if len(candidates) < config.BEST_OF_N_MIN_CANDIDATES:
        return None
    sid = session.session_id
    # The reference the output must match (if the task named one) — the blind
    # judges, the chair, and the finisher all get it, so 'matched-set' fidelity is
    # actually judged instead of assumed. Computed once; empty for greenfield.
    source = _source_digest(session)
    group, dropped = _candidate_pool(session, candidates)
    if dropped:
        # genuinely differently-named deliverables from a MULTI-file build remain
        # in the minority — say so instead of dropping them silently.
        dnames = [c["agent"] for c in dropped]
        store.log_event(sid, "candidates_ungrouped",
                        {"judged_base": _basename(group[0]["base"]), "dropped": dnames})
        session.unresolved.append(
            f"{len(dnames)} candidate(s) used a different filename "
            f"({', '.join(dnames)}) and were not in the judged group")
    # RUNTIME GATE before judging — a candidate that doesn't RUN, or that renders a
    # frozen/static screen, can't win when a live one exists.
    runnable: list[dict] = []
    crashers: list[dict] = []
    frozen: list[dict] = []
    def probe_candidate(c: dict) -> tuple[dict, bool, bool, str, Optional[bool]]:
        candidate_name = _basename(c["base"])
        suffix = Path(candidate_name).suffix or ".html"
        prelude = _runtime_prelude(session, candidate_name)
        ran, testable, detail, dynamic = smoke.smoke_source(
            c["content"], suffix, prelude=prelude)
        if (testable and not ran
                and not browser_acceptance.confirms_runtime_failure(
                    c["content"], suffix, prelude=prelude)):
            # The emulating harness rejected code the REAL browser runs
            # clean: a stub gap, not a defect. Harness verdicts are advisory.
            store.log_event(sid, "smoke_false_rejection_overridden",
                            {"agent": c["agent"], "file": candidate_name,
                             "detail": detail[:300]})
            ran, detail, dynamic = True, "runs in the real browser (harness emulation gap overridden)", None
        return c, ran, testable, detail, dynamic

    probes = _fan_out(session, group, probe_candidate, "smoke", config.MAX_PARALLEL_SMOKE) if len(group) > 1 else [
        probe_candidate(group[0])
    ]
    for c, ran, testable, detail, dynamic in probes:
        c["_dynamic"] = dynamic
        if not testable:
            # Not an executable web artifact (a prose .txt/.md, an unknown type,
            # or no Node): there is NO runtime signal. Judge it on content alone —
            # do NOT stamp a "little/no on-screen rendering" note, which is
            # meaningless for a story and once made a judge penalise one for not
            # "animating under play".
            runnable.append(c)
            continue
        if ran and dynamic is False:
            c["_error"] = detail
            c["_runtime"] = "runs, but renders a STATIC/frozen screen — no motion under simulated play"
            frozen.append(c)
            store.log_event(sid, "candidate_frozen",
                            {"agent": c["agent"], "file": _basename(c["base"]), "detail": detail})
        elif ran:
            c["_runtime"] = ("runs and ANIMATES under simulated play (keys/mouse/touch)" if dynamic
                             else "runs, but showed little/no on-screen rendering under simulated play")
            runnable.append(c)
        else:
            c["_error"] = detail
            crashers.append(c)
            store.log_event(sid, "candidate_rejected_runtime",
                            {"agent": c["agent"], "file": _basename(c["base"]), "detail": detail})
            session.unresolved.append(
                f"candidate {c['agent']}/{_basename(c['base'])} rejected — does not run: {detail}")

    # A required frontier implementation that fails runtime returns to its own
    # author for coding repair before any judge is convened. It is never dropped
    # and later counted as valuable merely because it supplied a vote.
    for agent in required_frontier:
        if any(c["agent"] == agent for c in runnable):
            continue
        target = next(
            (c for c in [*crashers, *frozen] if c["agent"] == agent), None)
        member = next((m for m in panel if m.agent == agent and m.active), None)
        if target is None or member is None:
            continue
        try:
            repair = call(
                member,
                rounds.frontier_runtime_repair_prompt(
                    session, _basename(target["base"]), target["content"],
                    target.get("_error", "runtime acceptance failed"),
                ),
                config.FRONTIER_AUTHOR_TIMEOUT,
            )
        except (AgentError, BudgetExceeded) as e:
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": str(e)[:300]},
            )
            continue
        patched, applied = _apply_reply_edits(target["content"], repair.content, sid)
        if not applied:
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": "no usable EDIT block"},
            )
            continue
        candidate_name = _basename(target["base"])
        ran, testable, detail, dynamic = smoke.smoke_source(
            patched, Path(candidate_name).suffix or ".html",
            prelude=_runtime_prelude(session, candidate_name),
        )
        if testable and (not ran or dynamic is False):
            store.log_event(
                sid, "frontier_runtime_repair_failed",
                {"agent": agent, "error": detail[:300]},
            )
            continue
        target["content"] = patched
        target["_dynamic"] = dynamic
        target["_runtime"] = "frontier author repaired and passed runtime"
        if target in crashers:
            crashers.remove(target)
        if target in frozen:
            frozen.remove(target)
        runnable.append(target)
        session.frontier_author_recoveries[agent] = (
            session.frontier_author_recoveries.get(agent, 0) + 1
        )
        store.log_event(
            sid, "frontier_runtime_repaired",
            {"agent": agent, "file": candidate_name, "edits": applied},
        )

    # A frozen/static candidate loses to a live one; but if EVERY candidate is
    # static, judge them anyway (best effort) rather than discard the panel's work.
    if runnable and frozen:
        store.log_event(sid, "candidates_frozen_dropped",
                        {"dropped": [c["agent"] for c in frozen]})
        session.unresolved.append(
            f"{len(frozen)} candidate(s) rendered a static screen and lost to live ones: "
            f"{', '.join(c['agent'] for c in frozen)}")
    elif not runnable and frozen:
        session.unresolved.append(
            "no candidate showed motion under simulated input; the shipped file runs "
            "but may be static — verify it is actually interactive/playable")
        runnable, frozen = frozen, []

    session.candidate_metrics = {
        "expected": len(expected_agents),
        "authored": len(group),
        "runnable": len(runnable),
        "runtime_evaluated": True,
        "runtime_rejected": len(crashers),
        "static_rejected": len(frozen),
        "filename_rejected": len(dropped),
        "required_frontier": required_frontier,
        "accepted_agents": [c["agent"] for c in group],
        "runnable_agents": [c["agent"] for c in runnable],
        "missing_authors": missing_expected,
    }
    missing_runnable = [
        agent for agent in required_frontier
        if not any(c["agent"] == agent for c in runnable)
    ]
    if missing_runnable:
        session.candidate_metrics["missing_frontier_runnable"] = missing_runnable
        raise QualityGateFailed(
            "required frontier candidate(s) failed the runtime gate: "
            + ", ".join(missing_runnable)
        )

    if not runnable:
        if strict_best_of_n:
            raise QualityGateFailed(
                "best-of-all produced no runnable candidate to compare"
            )
        # CHAIR RECOVERY: the codifier repairs the most complete failed attempt
        # instead of throwing all the panel's work away.
        rec = _chair_recover(session, crashers, codifier_call, store)
        if rec is None:
            store.log_event(sid, "best_of_n_all_failed_runtime", {"n": len(group)})
            return None
        _ship_winner(session, store, rec["base"], rec["content"], rec["authors"])
        return {"agent": rec["agent"], "file": rec["base"], "score": None, "votes": 0,
                "judges": 0, "candidates": len(group), "authored": len(group),
                "runnable": 1, "fixes": 1, "chair": "chair recovered a failed candidate"}

    if strict_best_of_n and len(runnable) < config.BEST_OF_N_MIN_CANDIDATES:
        raise QualityGateFailed(
            "best-of-all needs at least two runnable candidates for a blind comparison"
        )

    store.log_event(sid, "candidates_collected",
                    {"n": len(runnable), "rejected": len(crashers),
                     "agents": [c["agent"] for c in runnable],
                     "base": _basename(runnable[0]["base"])})

    if len(runnable) == 1:
        winner, base = runnable[0], _basename(runnable[0]["base"])
        sole_content, frontier_edits, verifier_agent = _independent_frontier_release_gate(
            session, council, winner["agent"], base, winner["content"], call, store)
        store.log_event(sid, "winner_selected",
                        {"agent": winner["agent"], "file": base, "score": None,
                         "votes": 0, "judges": 0, "candidates": len(group), "reason": "sole runner"})
        _ship_winner(session, store, base, sole_content, [winner["agent"]])
        return {"agent": winner["agent"], "file": base, "score": None, "votes": 0,
                "judges": 0, "candidates": len(group), "authored": len(group),
                "runnable": 1, "fixes": frontier_edits,
                "chair": ("sole runner" if verifier_agent == "not required" else
                          f"sole runner; independently release-verified by {verifier_agent}")}

    judges = panel[: config.MAX_JUDGES]
    ordered, agg, votes, defects, judged = _score_candidates(session, judges, runnable, call, store, source)
    if judged == 0:
        if strict_best_of_n:
            raise QualityGateFailed(
                "best-of-all candidates completed, but no blind comparison "
                "could be completed"
            )
        return None  # scoring collapsed → author path (with its own nets) instead
    wi = max(range(len(ordered)), key=lambda i: _candidate_rank(ordered, agg, votes, i))
    # CHAIR — ONE codifier pass ratifies/overrides the vote, applies surgical
    # fixes, and (when enabled) makes the integration offer.
    wi, content, applied, chair_action, integration = _chair_finish(
        session, ordered, agg, votes, defects, wi, codifier_call, store,
        source=source, governance=governance)
    winner, label = ordered[wi], wi + 1
    base = _basename(winner["base"])
    fixes = 0
    if applied and content != winner["content"]:
        # the fix pass must not break the winner — re-verify; keep the
        # (already-passing) original if the "fixed" version no longer runs.
        ran, testable, detail, _dyn = smoke.smoke_source(
            content, Path(base).suffix or ".html", prelude=_runtime_prelude(session, base))
        if ran:
            fixes = 1
        else:
            store.log_event(sid, "winner_fixes_reverted", {"file": base, "detail": detail})
            session.unresolved.append(
                f"winner fix pass broke {base} ({detail}); shipped the unmodified winner")
            content = winner["content"]
    else:
        content = winner["content"]
    content, frontier_edits, verifier_agent = _independent_frontier_release_gate(
        session, council, winner["agent"], base, content, call, store)
    if frontier_edits:
        fixes += frontier_edits
        integration = None  # any pre-repair merge offer is now stale
    if verifier_agent != "not required":
        chair_action += f"; independently release-verified by {verifier_agent}"
    store.log_event(sid, "winner_selected",
                    {"agent": winner["agent"], "file": base, "score": agg[label],
                     "votes": votes[label], "judges": judged, "candidates": len(group),
                     "chair": chair_action})
    if integration is not None:
        # vote context only known here — the human's decision card names the
        # winner and its credentials instead of an anonymous "voted winner"
        integration.judges = judged
        integration.chair = chair_action
    # Keep the runner-ups in rank order. Judges score a candidate by reading it;
    # for a binary deliverable the only thing that finally matters is whether it
    # RUNS, and that is not known until the approved build executes. When the
    # winner's build fails, the next candidate is a free retry — no model call,
    # no new approval, the same command against different bytes. A run once
    # ended holding five generators having executed exactly one of them.
    session.candidate_fallbacks = [
        c["namespaced"] for i, c in enumerate(ordered)
        if i != wi and c.get("namespaced")
    ]
    codifier = _codifier(session)
    _ship_winner(session, store, base, content, [
        winner["agent"],
        *([codifier.agent] if codifier and content != winner["content"] else []),
    ])
    return {"agent": winner["agent"], "file": base, "score": agg[label],
            "votes": votes[label], "judges": judged, "candidates": len(group),
            "authored": len(group), "runnable": len(runnable),
            "fixes": fixes, "chair": chair_action, "integration": integration}


def _materialize_artifacts(session: Session, call: AgentCall, store: LogStore) -> None:
    """Recover multi-file output that a draft only described: fetch each
    intended file with its own focused single-file call, one write_file
    ProposedAction per file. Idempotent (skips if proposals already exist);
    degrades gracefully on budget/agent errors."""
    if _has_proposals(session):
        return
    lead = session.council.get(Role.lead)
    if not (lead and lead.active):
        return
    filenames = _intended_filenames(session)
    if not filenames:
        return
    sid = session.session_id
    store.log_event(sid, "materialize_start", {"files": filenames})
    for fn in filenames:
        try:
            result = call(lead, materialize_prompt(session, fn))
        except (BudgetExceeded, AgentError) as e:
            session.unresolved.append(f"could not materialize '{fn}': {e}")
            store.log_event(sid, "materialize_skipped", {"file": fn, "error": str(e)})
            continue
        except AgentInputRequired:
            session.unresolved.append(f"materialization of '{fn}' needed input; skipped")
            store.log_event(sid, "materialize_skipped", {"file": fn, "reason": "input_required"})
            continue
        content = _clean_artifact_body(result.content, fn)
        if not content:
            session.unresolved.append(f"materialized '{fn}' was empty; skipped")
            continue
        action = ProposedAction(
            session_id=sid, kind="write_file", role=Role.implementer,
            filename=fn, content=content, authors=[result.agent],
            args={"filename": fn, "content": content},
        )
        session.proposed_actions.append(action)
        store.log_event(
            sid, "action_proposed",
            {"action_id": action.action_id, "kind": action.kind,
             "filename": fn, "chars": len(content)},
        )
