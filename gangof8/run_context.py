"""What a run shows the models: the user's files, earlier results, web findings and
the conversation so far, each cut to a size a prompt can carry."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from . import config, executor, skills
from .agent_calls import _execution_task, _requested_names_text, QualityGateFailed
from .classifier import _ATTACHMENTS_MARKER, binary_format_of
from .executor import ExecutionError
from .logstore import LogStore
from .models import (
    BuildRecipe, CouncilMember, MaterializationMode, MaterializationPlan, ProposedAction, Role,
    Session, TaskType, utcnow,
)


def _readable_files(session: Session, data_dir) -> list[str]:
    """Files already saved in this session's artifacts sandbox — the only
    things an agent may pull mid-deliberation via the read_file skill."""
    d = executor.artifacts_dir(data_dir, session.session_id)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_file())


def _runtime_dependency_sources(session: Session, filename: str) -> list[tuple[str, str]]:
    """Load declared runtime dependencies with their provenance preserved.

    A JavaScript module that extends ``Game`` is not a standalone page.  The
    old smoke check ran that file by itself and rejected correct candidates with
    ``Game is not defined``.  Returning named chunks instead of one opaque
    string lets validation distinguish a dependency/integration failure from a
    defect in the package currently being verified.
    """
    if Path(filename).suffix.lower() not in {".js", ".mjs"}:
        return []
    names = list(session.runtime_dependencies)
    if not names and Path(filename).name != "core.js":
        names = ["core.js"]
    # Verification happens before promotion, so dependencies produced alongside
    # the current artifact exist only in this session sandbox.  It must be the
    # first lookup root, followed by previously accepted project locations.
    roots = [executor.artifacts_dir(config.DATA_DIR, session.session_id),
             session.workspace_root, session.delivery_root, session.established_root]
    chunks: list[tuple[str, str]] = []
    target = str(filename or "").strip().replace("\\", "/")
    for name in names:
        rel = str(name or "").strip().replace("\\", "/")
        if not rel or rel == target:
            continue
        for root in roots:
            if not root:
                continue
            try:
                path = executor.resolve_in_workspace(Path(root), rel)
            except ExecutionError:
                continue
            try:
                if path.is_file():
                    expected = session.dependency_hashes.get(rel)
                    if expected:
                        try:
                            actual = hashlib.sha256(path.read_bytes()).hexdigest()
                        except OSError:
                            continue
                        if actual != expected:
                            continue
                    chunks.append((rel, path.read_text(encoding="utf-8", errors="replace")))
                    break
            except OSError:
                continue
    return chunks


def _runtime_prelude(session: Session, filename: str) -> str:
    """Compatibility export: dependency bytes in their declared load order."""
    return "\n\n".join(text for _name, text in _runtime_dependency_sources(session, filename))


def _accepted_dependency_context(session: Session, data_dir) -> str:
    """Load the exact accepted hard dependencies for a package author.

    CLI agents run in an intentionally empty directory, so naming a staged file
    in the prompt does not let them inspect it. Runtime consumers need the real
    bytes (and hash), not an architect's prose paraphrase of a future API.
    """
    roots = [
        executor.artifacts_dir(data_dir, session.session_id),
        session.workspace_root,
        session.delivery_root,
        session.established_root,
    ]
    chunks: list[str] = []
    for raw_name in session.runtime_dependencies:
        name = str(raw_name or "").strip().replace("\\", "/")
        if not name:
            continue
        loaded: Optional[tuple[Path, bytes]] = None
        for root in roots:
            if not root:
                continue
            try:
                path = executor.resolve_in_workspace(Path(root), name)
                if path.is_file():
                    loaded = (path, path.read_bytes())
                    break
            except (OSError, ExecutionError):
                continue
        if loaded is None:
            continue
        _path, raw = loaded
        digest = hashlib.sha256(raw).hexdigest()
        expected = session.dependency_hashes.get(name)
        if expected and digest != expected:
            continue
        body = raw.decode("utf-8", errors="replace")
        chunks.append(f"===== ACCEPTED DEPENDENCY: {name} SHA256:{digest} =====\n{body}")
    return "\n\n".join(chunks)


def _accepted_dependency_manifest(session: Session) -> str:
    names = _normalized_paths(session.runtime_dependencies)
    if not names:
        return ""
    return (
        "COMPLETE ACCEPTED INPUTS ARE FILES IN YOUR ISOLATED WORKING DIRECTORY.\n"
        "Read them directly; never reconstruct them from a prose excerpt. You may "
        "edit only the declared package output/producer paths if your CLI supports "
        "workspace writes; the coordinator captures those diffs and still applies "
        "the normal contract and validation gates. Never modify accepted inputs.\n"
        + "\n".join(
            f"- {name} sha256={session.dependency_hashes.get(name, 'live revision input')}"
            for name in names
        )
        + "\n- _gangof8_manifest.json contains the machine-readable manifest."
    )


def _prepare_package_working_set(
    session: Session, store: LogStore, member: CouncilMember, wave: str,
) -> str:
    """Copy complete, hash-sealed package inputs into a fresh author cwd."""
    artifacts = executor.artifacts_dir(store.data_dir, session.session_id)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", member.agent or "author")
    root = artifacts / "working_sets" / f"{wave}_{slug}_{time.monotonic_ns()}"
    root.mkdir(parents=True, exist_ok=False)
    roots = [
        artifacts,
        session.workspace_root,
        session.delivery_root,
        session.established_root,
    ]
    files: list[dict] = []
    missing: list[str] = []
    inputs = list(dict.fromkeys([
        *_normalized_paths(session.runtime_dependencies),
        *_normalized_paths(session.revision_targets),
        *_normalized_paths(
            session.materialization_plan.authoritative_inputs
            if session.materialization_plan else []
        ),
        *_normalized_paths([
            name for name in (
                session.materialization_plan.build.inputs
                if session.materialization_plan and session.materialization_plan.build
                else []
            )
            if name not in (
                session.materialization_plan.producing_files
                if session.materialization_plan else []
            )
        ]),
    ]))
    for name in inputs:
        source: Optional[Path] = None
        for candidate_root in roots:
            if not candidate_root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(candidate_root), name)
            except (ExecutionError, OSError):
                continue
            if candidate.is_file():
                source = candidate
                break
        if source is None:
            missing.append(name)
            continue
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        expected = (session.dependency_hashes.get(name)
                    or session.revision_base_hashes.get(name))
        if expected and digest != expected:
            missing.append(f"{name} (hash drift)")
            continue
        target = executor.resolve_in_workspace(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files.append({"path": name, "sha256": digest, "bytes": len(raw)})
        if session.materialization_plan:
            session.materialization_plan.input_hashes[name] = digest
    # Existing producers and failed/current outputs are repair baselines, not
    # mandatory upstream inputs. Include them whole when present, but do not
    # make a first authoring attempt fail merely because it is creating them.
    optional = list(dict.fromkeys([
        *_normalized_paths(session.required_files),
        *_normalized_paths(
            session.materialization_plan.producing_files
            if session.materialization_plan else []
        ),
    ]))
    copied = {item["path"] for item in files}
    for name in optional:
        if name in copied:
            continue
        source = None
        for candidate_root in roots:
            if not candidate_root:
                continue
            try:
                candidate = executor.resolve_in_workspace(Path(candidate_root), name)
            except (ExecutionError, OSError):
                continue
            if candidate.is_file():
                source = candidate
                break
        if source is None:
            continue
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        target = executor.resolve_in_workspace(root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        files.append({"path": name, "sha256": digest, "bytes": len(raw),
                      "baseline": True})
    if missing:
        raise QualityGateFailed(
            "could not prepare complete package working set: " + ", ".join(missing)
        )
    manifest = {
        "session_id": session.session_id,
        "package_id": session.work_package_id,
        "author": member.agent,
        "wave": wave,
        "root": str(root),
        "files": files,
        "created_at": utcnow(),
    }
    (root / "_gangof8_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
    )
    history = list(session.working_set_manifest.get("history") or [])
    history.append(manifest)
    session.working_set_manifest = {"latest": manifest, "history": history[-24:]}
    store.log_event(
        session.session_id, "package_working_set_prepared",
        {"author": member.agent, "wave": wave, "root": str(root),
         "files": files},
    )
    store.save_session(session)
    return str(root)


def _normalized_paths(names: list[str]) -> list[str]:
    """Normalize only separators; path validity was enforced by Goal parsing."""
    out: list[str] = []
    for raw in names:
        name = (raw or "").strip().replace("\\", "/")
        if name and name not in out:
            out.append(name)
    return out


def _revision_targets(session: Session) -> list[str]:
    """Outputs that intentionally replace an input in the same project path."""
    explicit = _normalized_paths(session.revision_targets)
    if explicit:
        return explicit
    required = set(_normalized_paths(session.required_files))
    return [name for name in _normalized_paths(session.runtime_dependencies)
            if name in required]


def _is_in_place_revision(session: Session) -> bool:
    return bool(_revision_targets(session))


def _ensure_session_materialization_plan(session: Session) -> None:
    """Backfill a build contract for one-shot binary deliverables."""
    if session.materialization_plan or not session.classification:
        return
    formats = list(session.classification.deliverable_formats or [])
    if not formats:
        return
    contract_text = _requested_names_text(session)
    named: list[str] = []
    for fmt in formats:
        # Only quotes, or a Capitalised Title after "named"/"called"/"as", can
        # put a space in a filename. Otherwise the sentence became the name.
        ext = re.escape(fmt)
        match = (
            re.search(rf"[\"'`“]([\w][\w./\\ -]*\.(?i:{ext}))[\"'`”]", contract_text)
            or re.search(rf"\b(?i:named|called|titled|as)\s+((?:[A-Z0-9][\w-]* )+"
                         rf"[A-Z0-9][\w-]*\.(?i:{ext}))(?!\w)", contract_text)
            or re.search(rf"(?<![\w./\\-])(\w[\w./\\-]*\.(?i:{ext}))(?!\w)", contract_text)
        )
        if match:
            named.append(match.group(1).strip().replace("\\", "/"))
    outputs = list(dict.fromkeys(named))
    if not outputs:
        outputs = [f"deliverable.{fmt}" for fmt in formats]
    producer = "_gangof8/build_output.py"
    validators = [f"format:{fmt}" for fmt in formats]
    session.materialization_plan = MaterializationPlan(
        mode=MaterializationMode.build,
        producing_files=[producer],
        release_files=outputs,
        validator_ids=validators,
        contract_assertions=list(
            (session.outcome_contract or {}).get("acceptance_criteria") or []
        ),
        build=BuildRecipe(
            command=f"python {producer}", inputs=[producer], outputs=outputs,
            validator_ids=validators,
        ),
    )
    if not session.required_files:
        session.required_files = outputs


def _requires_file_output(session: Session) -> bool:
    """Whether success requires a real executed file mutation.

    ``task_type == code`` used to be the only unconditional branch at the
    delivery gate. That let a content/output task (or an explicitly seeded
    existing-file revision) fall through to the composer after every author
    had stubbed, timed out, or failed. Composer prose is not a deliverable.

    An intentional build-team analysis package may still declare no outputs;
    keep that narrow case answer-only unless the classifier itself says the
    package produces an output or it is an in-place revision.
    """
    classification = session.classification
    revision = _is_in_place_revision(session)
    if classification is None:
        return revision
    # ``action`` uses produces_output to mean an external side effect may be
    # proposed (send/delete/deploy), not that a file deliverable was promised.
    # Those actions have their own governance ledger and must not be forced
    # through the artifact gate merely because no write_file occurred.
    expects_output = bool(
        revision
        or classification.task_type == TaskType.code
        or (
            classification.produces_output
            and classification.task_type != TaskType.action
        )
    )
    analysis_only_package = bool(
        session.collaboration_mode == "build_team"
        and not session.required_files
        and not classification.produces_output
        and not revision
    )
    return expects_output and not analysis_only_package


def _build_outputs(action: ProposedAction) -> list[str]:
    """The files an executed build declared and actually produced."""
    try:
        return list(json.loads(action.args.get("produced_paths") or "[]"))
    except (json.JSONDecodeError, TypeError):
        return []


def _produced_deliverable_formats(session: Session) -> set[str]:
    """Binary deliverable formats this run actually BUILT.

    Only the outputs of an executed BUILD count. They never appear as write_file
    actions, and the executor confirmed and hashed them, so they are the one
    form of proof a binary format can have here.
    """
    produced: set[str] = set()
    for action in session.proposed_actions:
        if action.role == Role.panelist or action.status != "executed":
            continue
        # Only a BUILD can produce a binary format. A seat emits text, so a
        # hand-typed file merely NAMED .pdf/.docx is prose wearing an extension
        # — yet it used to satisfy this gate outright. Satisfying the gate made
        # the deliverable look present, which suppressed the BUILD requirement,
        # so the real generator was never run and its crash never surfaced.
        if action.kind != "build_artifact":
            continue
        for name in _build_outputs(action):
            fmt = binary_format_of(name)
            if fmt:
                produced.add(fmt)
    return produced


def _missing_deliverable_formats(session: Session) -> list[str]:
    """Formats the task NAMED as its deliverable that no produced file matches.

    ARTIFACT carries text by definition, so the only way a run lands a PDF, a
    .docx or a .zip is an approved BUILD. Authoring the generator is half the
    job. Without this check the gate only ever asked 'was a file written?' — a
    49KB reportlab script answered yes, passed verification, and was reported
    high-confidence as the finished cookbook while no PDF existed anywhere.
    """
    classification = session.classification
    wanted = list(getattr(classification, "deliverable_formats", None) or [])
    if not wanted:
        return []
    produced = _produced_deliverable_formats(session)
    return [fmt for fmt in wanted if fmt not in produced]


def _has_executed_file_mutation(session: Session) -> bool:
    """Return true only for a real non-panel write/edit/delivery action.

    A build counts: the executor confirmed every file it declared and hashed
    them, which is the same standard of proof as an authored artifact — and for
    a binary deliverable it is the ONLY way to meet it."""
    return any(
        action.role != Role.panelist
        and action.kind in {"write_file", "edit_file", "promote", "build_artifact"}
        and action.status == "executed"
        and bool(action.result_path)
        for action in session.proposed_actions
    )

_REVISION_WINDOW_EXPORT_RE = re.compile(r"\bwindow\.([A-Za-z_$][\w$]*)\s*=", re.MULTILINE)

_REVISION_CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)\b")

_REVISION_EXTENDS_RE = re.compile(
    r"\b([A-Za-z_$][\w$]*)\s+extends\s+([A-Za-z_$][\w$]*)\b")

_REVISION_REGISTER_RE = re.compile(
    r"ArcadePortal\.register\(\s*['\"](?P<id>[^'\"]+)['\"]\s*,\s*"
    r"['\"](?P<title>[^'\"]+)['\"]\s*,\s*(?P<klass>[A-Za-z_$][\w$]*)\s*\)")


def _revision_public_contract(source: str) -> list[str]:
    """Stable surface a surgical revision must retain, not a whole-file diff."""
    exports = [f"window:{name}" for name in _REVISION_WINDOW_EXPORT_RE.findall(source or "")]
    classes = [f"class:{name}" for name in _REVISION_CLASS_RE.findall(source or "")]
    return list(dict.fromkeys(exports + classes))


def _revision_assertions(session: Session, source: str) -> list[str]:
    """Derive small behavior-facing checks from the task and current portal."""
    assertions: list[str] = []
    task = _execution_task(session)
    for sub, base in _REVISION_EXTENDS_RE.findall(task):
        if sub not in {"Game", "class"}:
            assertions.append(f"extends:{sub}:{base}")
            # If an existing Placeholder registration has the same game title,
            # require its replacement to point at the requested concrete class.
            wanted = re.sub(r"[^a-z0-9]", "", sub.lower())
            for reg in _REVISION_REGISTER_RE.finditer(source or ""):
                title = re.sub(r"[^a-z0-9]", "", reg.group("title").lower())
                if title == wanted and reg.group("klass") == "PlaceholderGame":
                    assertions.append(f"registry:{reg.group('id')}:{sub}")
    return list(dict.fromkeys(assertions))


def _revision_source_for(session: Session, data_dir, name: str) -> Optional[Path]:
    """Find the pre-edit source without accidentally selecting this session's copy.

    A corrective follow-up runs in its own sandbox, so a recorded "sandbox"
    source space belongs to the PARENT run, not to this one.  Resolving it here
    would hand back the very file being rewritten: the first pass reports the
    base as missing, the repair then writes it, and every later pass compares
    the repair's own output against the parent's hash and refuses to overwrite
    "externally changed" bytes.  That loop can never be won, so the parent's
    sandbox is consulted and this session's own sandbox is never a base.
    """
    own_sandbox = executor.artifacts_dir(Path(data_dir), session.session_id)

    def _usable(candidate: Path) -> bool:
        if not candidate.is_file():
            return False
        try:
            return candidate.resolve().parent != own_sandbox.resolve()
        except OSError:
            return True

    preferred = (session.revision_source_spaces or {}).get(name)
    if preferred:
        try:
            if preferred == "delivery" and session.delivery_root:
                candidate = executor.resolve_in_workspace(
                    Path(session.delivery_root), name
                )
            elif preferred == "sandbox" and session.parent_session_id:
                candidate = executor.resolve_in_workspace(
                    executor.artifacts_dir(Path(data_dir), session.parent_session_id), name
                )
            else:
                candidate = executor.resolve_space(
                    session, Path(data_dir), preferred, name
                )
            if _usable(candidate):
                return candidate
        except (ExecutionError, OSError):
            pass
    if session.parent_session_id:
        try:
            candidate = executor.resolve_in_workspace(
                executor.artifacts_dir(Path(data_dir), session.parent_session_id), name)
            if _usable(candidate):
                return candidate
        except (ExecutionError, OSError):
            pass
    for root in (session.workspace_root, session.delivery_root, session.established_root):
        if not root:
            continue
        try:
            candidate = executor.resolve_in_workspace(Path(root), name)
        except ExecutionError:
            continue
        if _usable(candidate):
            return candidate
    return None


def _prepare_in_place_revision(session: Session, store: LogStore) -> bool:
    """Seed exact existing targets into sandbox and capture their public contract.

    ``EDIT`` is only reliable if it works against the actual current bytes.  The
    old path showed the model a truncated overview, then demanded a full rewrite
    of a 44 KB file.  This copies the real source once and lets every edit apply
    against that copy.
    """
    targets = _revision_targets(session)
    if not targets:
        return True
    sandbox = executor.artifacts_dir(store.data_dir, session.session_id)
    for name in targets:
        source = _revision_source_for(session, store.data_dir, name)
        if source is None:
            session.unresolved.append(f"revision target is missing from the project: {name}")
            return False
        try:
            body = source.read_bytes()
        except OSError as e:
            session.unresolved.append(f"could not read revision target {name}: {e}")
            return False
        actual = hashlib.sha256(body).hexdigest()
        expected = session.revision_base_hashes.get(name)
        if expected and actual != expected:
            session.unresolved.append(
                f"revision base changed before authoring: {name}; refusing to overwrite a newer file")
            return False
        try:
            destination = executor.resolve_in_workspace(sandbox, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(body)
            text = body.decode("utf-8", errors="replace")
        except (OSError, ExecutionError) as e:
            session.unresolved.append(f"could not seed revision target {name}: {e}")
            return False
        session.revision_base_hashes[name] = actual
        session.revision_api_contract[name] = _revision_public_contract(text)
        session.revision_assertions[name] = _revision_assertions(session, text)
    session.revision_targets = targets
    store.log_event(session.session_id, "revision_seeded",
                    {"targets": targets, "bytes": [
                        executor.resolve_in_workspace(sandbox, name).stat().st_size for name in targets
                    ]})
    store.save_session(session)
    return True


def _revision_source_context(session: Session, store: LogStore) -> str:
    """Exact source for the primary author, bounded only at a generous ceiling."""
    sandbox = executor.artifacts_dir(store.data_dir, session.session_id)
    chunks: list[str] = []
    for name in _revision_targets(session):
        try:
            path = executor.resolve_in_workspace(sandbox, name)
            body = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ExecutionError):
            continue
        if len(body) > config.REVISION_SOURCE_MAX_CHARS:
            head = body[: config.REVISION_SOURCE_MAX_CHARS // 2]
            tail = body[-config.REVISION_SOURCE_MAX_CHARS // 2:]
            body = head + "\n\n/* SOURCE OMITTED IN THE MIDDLE — use SKILL: read_file for exact bytes */\n\n" + tail
        chunks.append(f"===== {name} =====\n{body}")
    return "\n\n".join(chunks)

# README / manifests give the app's self-description; source files give how it
# ACTUALLY works. The council needs BOTH or it produces README-grade advice.
_OVERVIEW_DOC_FILES = (
    "README.md", "README", "readme.md", "README.txt", "package.json", "go.mod",
    "pyproject.toml", "requirements.txt", "Cargo.toml", "wails.json", "CLAUDE.md",
)

# Entry points worth always reading if present (the app's "spine").
_OVERVIEW_ENTRY_FILES = (
    "main.go", "app.go", "main.py", "app.py", "cmd/main.go", "src/main.py",
    "src/index.ts", "src/index.js", "src/App.svelte", "src/App.tsx", "index.js",
)

_OVERVIEW_CODE_EXTS = {
    ".go", ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".java", ".rb", ".php",
    ".c", ".cpp", ".cs", ".svelte", ".vue", ".kt", ".swift", ".html", ".htm",
}

_OVERVIEW_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    ".mypy_cache", ".pytest_cache", "dist", "build", ".idea", ".vscode", ".next",
    "target", "vendor", "third_party", "testdata", "tests", "test", "__tests__",
}

# Files that define a CONTRACT/interface — usually small, so the largest-file
# heuristic misses them (missing registry.py is why the council "recommended" a
# Protocol that already exists). Always pulled in.
_OVERVIEW_CONTRACT_HINTS = (
    "registry", "protocol", "interface", "factory", "abc", "schema",
)

# Other architecturally CENTRAL files worth surfacing.
_OVERVIEW_CORE_HINTS = (
    "config", "settings", "models", "types", "router", "service", "app", "main",
    "core", "engine", "client", "api", "store", "database",
)


def _portfolio_evidence_overview(root: Path) -> str:
    """Guarantee bounded first-party evidence for every top-level project.

    A generic tree cap is appropriate for one repository but not for a folder
    containing many apps. One early virtualenv previously consumed the whole
    inventory, after which the author guessed verdicts for unseen projects.
    This index names concrete README/manifest/entry-point paths for every app
    and includes small excerpts so none can disappear behind traversal order.
    """
    try:
        apps = sorted(
            (
                path for path in root.iterdir()
                if path.is_dir() and not path.is_symlink()
                and not skills.is_ignored_path((path.name,))
            ),
            key=lambda path: path.name.casefold(),
        )
    except OSError:
        return ""
    if not 4 <= len(apps) <= 100:
        return ""

    manifest_names = {
        "package.json", "pyproject.toml", "requirements.txt", "go.mod",
        "cargo.toml", "wails.json", "pom.xml", "build.gradle",
        "build.gradle.kts", "composer.json",
    }
    entry_paths = tuple(dict.fromkeys(_OVERVIEW_ENTRY_FILES + (
        "main.ts", "main.js", "index.ts", "index.html", "src/main.ts",
        "src/main.js", "src/app.py", "cmd/app/main.go",
    )))
    index_lines: list[str] = []
    excerpt_blocks: list[str] = []
    for app in apps:
        try:
            direct = sorted(
                (path for path in app.iterdir() if path.is_file()),
                key=lambda path: path.name.casefold(),
            )
        except OSError:
            direct = []
        readme = next(
            (path for path in direct if path.name.casefold().startswith("readme")),
            None,
        )
        manifest = next(
            (path for path in direct if path.name.casefold() in manifest_names),
            None,
        )
        entry = next(
            (candidate for name in entry_paths
             if (candidate := app / name).is_file()),
            None,
        )
        if entry is None:
            entry = next(
                (path for path in direct
                 if path.suffix.casefold() in _OVERVIEW_CODE_EXTS),
                None,
            )
        selected = list(dict.fromkeys(
            path for path in (readme, manifest, entry) if path is not None
        ))
        relative = [path.relative_to(root).as_posix() for path in selected]
        index_lines.append(
            f"- {app.name}: "
            + (", ".join(relative) if relative else "NO SHALLOW EVIDENCE; list this folder")
        )
        snippets: list[str] = []
        for path in selected[:3]:
            try:
                body = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            compact = " ".join(body[:1200].split())[:360]
            if compact:
                snippets.append(
                    f"{path.relative_to(root).as_posix()}: {compact}"
                )
        excerpt_blocks.append(
            f"APP {app.name}\n" + (
                "\n".join(snippets) if snippets else
                "No readable shallow evidence was found; inspect this folder explicitly."
            )
        )
    return (
        "MULTI-PROJECT EVIDENCE MAP (all top-level folders):\n"
        "A verdict or ranking is forbidden until it is grounded in files from "
        "that app. Read the listed README/manifest and entry point when present; "
        "if evidence is absent or insufficient, use SKILL: list_dir <app> and "
        "SKILL: read_file <path>. Never infer purpose or quality from a folder "
        "name, and never call an app inspected merely because it appears here.\n"
        + "\n".join(index_lines)
        + "\n\nBOUNDED FIRST-PARTY EXCERPTS:\n"
        + "\n\n".join(excerpt_blocks)
    )[:config.PORTFOLIO_OVERVIEW_MAX_CHARS]


def _read_established(session: Session, data_dir, name: str) -> str:
    try:
        return skills.HANDLERS["read_file"](
            session,
            ProposedAction(session_id=session.session_id, kind="read_file",
                           role=Role.researcher, args={"filename": name, "target": "established"}),
            Path(data_dir))
    except Exception:  # noqa: BLE001 — absent/unreadable: skip
        return ""

# Declarations that define a file's CONTRACT: classes, functions, prototype
# methods, registration calls, exported bindings. Extracted from the WHOLE body
# whenever the overview's head excerpt truncates a file, so seats bind to the
# real API instead of burning SKILL chains rediscovering it (live: the overview
# cut a 37KB shell.html off right at the engine namespace and every seat's
# first act was re-reading the file to find ARCADE.register / the Game class).
_API_DECL_RE = re.compile(
    r"^[ \t]*(?:export\s+(?:default\s+)?)?"
    r"(?:public\s+|private\s+|protected\s+|static\s+)*(?:async\s+)?(?:"
    r"class\s+\w+[^\r\n{]*"
    r"|(?:def|function)\s+[\w$]+\s*\([^\r\n]*"
    r"|[\w$][\w$.]*\.prototype\.[\w$]+\s*=[^\r\n]*"
    r"|(?:const|let|var)\s+[\w$]+\s*=\s*(?:async\s*)?(?:function\b|\()[^\r\n]*"
    r"|(?:this|[\w$][\w$.]*)\.[\w$]+\s*=\s*(?:async\s*)?function[^\r\n]*"
    r"|[\w$][\w$.]*\.register\s*[=(][^\r\n]*"
    r")",
    re.MULTILINE,
)


def _api_surface(body: str) -> str:
    """One line per declaration found in the WHOLE body, deduped, bounded.
    Returns '' when there's too little to be a real surface (the head excerpt
    already covers a file that small)."""
    lines: list[str] = []
    seen: set[str] = set()
    for m in _API_DECL_RE.finditer(body or ""):
        line = " ".join(m.group(0).split())
        if line not in seen:
            seen.add(line)
            lines.append(line)
    if len(lines) < 3:
        return ""
    return "\n".join(lines)[:config.OVERVIEW_API_SURFACE_MAX_CHARS]

_SOURCE_DIGEST_MAX_CHARS = 8000

_HEADING_LINE = re.compile(r"^(?P<marks>#{1,6})\s+(?P<title>.+?)\s*$", re.MULTILINE)

_SPREAD_HEADING = re.compile(r"\b(?:spread|page)\s*(?:#\s*)?\d+\b", re.IGNORECASE)

_LEADING_ARTIFACT_HEADER = re.compile(
    r"^\s*(?:\*\*)?ARTIFACT(?:\*\*)?\s*:\s*[^\r\n]+(?:\r?\n|$)",
    re.IGNORECASE,
)


def _task_named_paths(session: Session) -> list[Path]:
    """Established files whose NAME appears in the task text — the source(s) the
    task explicitly told the council to read ("read Benny's Splash.txt and match
    its style"). A file's STEM alone is deliberately NOT enough: a task names its
    *deliverable* by title without an extension ("Benny's First Car Ride"), and a
    prior copy of that sitting in the source folder is NOT authorized source — the
    name-with-extension test keeps the real source in and the prior answer out."""
    if not session.established_root:
        return []
    root = Path(session.established_root)
    if not root.is_dir():
        return []
    task_text = session.task.text or ""
    out: list[Path] = []
    for p in skills.iter_visible_files(root):
        rel = p.relative_to(root)
        if (skills.is_ignored_path(rel.parts)
                or any(part.casefold() in _OVERVIEW_SKIP_DIRS for part in rel.parts)):
            continue
        if p.is_file() and p.name and p.name in task_text:
            out.append(p)
    return out


def _source_digest(session: Session) -> str:
    """A compact 'here is the source the output must match' block for the blind
    judges / chair / finisher — who otherwise never see it. The panel AUTHORS get
    the source in the round-0 overview, but scoring/chair/finish run with only the
    candidate bodies, so 'matched-set' fidelity was literally unjudgeable (a
    plain-prose candidate that dropped the source's whole illustrated-spread format
    won a 'match the first book exactly' task). Empty when no source was named."""
    named = _task_named_paths(session)
    if not named:
        return ""
    root = Path(session.established_root)
    parts: list[str] = []
    matched = bool(session.classification and session.classification.match_source)
    limit = config.MATCHED_SOURCE_MAX_CHARS if matched else _SOURCE_DIGEST_MAX_CHARS
    for p in named[:2]:
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"----- SOURCE: {p.relative_to(root).as_posix()} -----\n"
                         f"{body[:limit]}")
    contract = _matched_source_contract(session)
    if contract:
        parts.append(contract)
    return "\n\n".join(parts)


def _normalize_heading(title: str) -> str:
    """Canonicalize presentation-only Markdown around a source heading."""
    text = re.sub(r"[*`_]+", "", title or "")
    return re.sub(r"\s+", " ", text).strip().upper()


def _heading_signature(text: str) -> list[tuple[int, str]]:
    """A title-agnostic structure signature for a matched prose source."""
    out: list[tuple[int, str]] = []
    for match in _HEADING_LINE.finditer(text or ""):
        level = len(match.group("marks"))
        title = _normalize_heading(match.group("title"))
        if level == 1:
            kind = "TITLE"  # A sequel title should differ while its shape matches.
        elif _SPREAD_HEADING.search(title):
            kind = "SPREAD"
        else:
            kind = title
        out.append((level, kind))
    return out


def _source_signature(session: Session) -> tuple[str, list[tuple[int, str]]]:
    """Return the first task-named source and its heading structure."""
    if not (session.classification and session.classification.match_source):
        return "", []
    for path in _task_named_paths(session):
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        signature = _heading_signature(body)
        if signature:
            return path.name, signature
    return "", []


def _matched_source_contract(session: Session) -> str:
    """A compact hard format contract placed beside a matched source."""
    source_name, signature = _source_signature(session)
    if not signature:
        return ""
    labels = " -> ".join(f"h{level} {kind}" for level, kind in signature)
    return (
        "MATCHED-SOURCE FORMAT CONTRACT (hard delivery requirement):\n"
        f"Source: {source_name}\n"
        f"Heading/spread sequence: {labels}\n"
        "The sequel may change TITLE text, but must preserve this complete heading "
        "and spread structure."
    )


def _matched_source_structure_failures(session: Session, output: str) -> list[str]:
    """Return hard failures when a requested matched set loses source format."""
    source_name, expected = _source_signature(session)
    if not expected:
        return []
    actual = _heading_signature(output)
    if actual == expected:
        return []
    expected_spreads = sum(kind == "SPREAD" for _, kind in expected)
    actual_spreads = sum(kind == "SPREAD" for _, kind in actual)
    return [
        f"does not preserve the matched-source structure from {source_name} "
        f"(expected {len(expected)} headings/{expected_spreads} spreads; found "
        f"{len(actual)} headings/{actual_spreads} spreads)"
    ]


def _established_overview(session: Session, data_dir) -> str:
    """Proactively read the established folder so EVERY agent starts with concrete
    content — NOT just the README/manifests (which yield generic advice) but the
    ACTUAL SOURCE: entry points plus the largest code files (the core logic). The
    council shouldn't depend on a flaky agent remembering to request a SKILL just
    to see the code it was asked to examine. Bounded; read-only."""
    if not session.established_root:
        return ""
    root = Path(session.established_root)
    if not root.is_dir():
        return ""
    parts: list[str] = []
    portfolio = _portfolio_evidence_overview(root)
    if portfolio:
        parts.append(portfolio)

    # 1. directory tree
    try:
        listing = skills.HANDLERS["list_dir"](
            session,
            ProposedAction(session_id=session.session_id, kind="list_dir",
                           role=Role.researcher, args={"path": ".", "target": "established"}),
            Path(data_dir))
        if listing:
            parts.append("Directory tree:\n" + listing[:config.OVERVIEW_TREE_MAX_CHARS])
    except Exception:  # noqa: BLE001
        pass

    # 2. README + manifests (the app's self-description) — trimmed
    docs = 0
    for name in _OVERVIEW_DOC_FILES:
        if docs >= 3:
            break
        body = _read_established(session, data_dir, name)
        if body and body.strip():
            parts.append(f"--- {name} ---\n{body[:1100]}")
            docs += 1

    # 2b. SOURCE FILES THE TASK NAMED — read them regardless of extension. The
    # code-extension filter in section 3 SKIPS a .txt/.md the task explicitly told
    # the council to read ("read Benny's Splash.txt and match its style"), so
    # seats invented the canon (the owner's name, the voice) instead of matching
    # it. Any established file whose name appears in the task text is source
    # material and is read here, prose or code, near the front of the overview.
    named = _task_named_paths(session)
    for p in named[:3]:
        limit = (config.MATCHED_SOURCE_MAX_CHARS
                 if session.classification and session.classification.match_source
                 else _SOURCE_DIGEST_MAX_CHARS)
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"--- {p.relative_to(root).as_posix()} "
                         f"(source the task named — read in full) ---\n{body[:limit]}")
            if len(body) > limit:
                surface = _api_surface(body)
                if surface:
                    parts.append(
                        f"--- {p.relative_to(root).as_posix()} (API SURFACE — the file "
                        "above was truncated; these are ALL its declarations, extracted "
                        "from the whole file. Bind to these exact signatures instead of "
                        f"re-reading it) ---\n{surface}")

    # 3. ACTUAL SOURCE — entry points + architecturally CENTRAL files (registry/
    # protocol/config/models/…) + the largest code files, excluding tests/vendored.
    # Central files are often small (an interface/Protocol) so the largest-file
    # heuristic alone misses them — which made the council "recommend" things that
    # already exist. Shows HOW the app works.
    picked: list[Path] = []
    for name in _OVERVIEW_ENTRY_FILES:
        p = (root / name)
        if p.is_file():
            picked.append(p)
    candidates: list[tuple[int, Path]] = []
    for p in skills.iter_visible_files(root):
        rel = p.relative_to(root)
        if (skills.is_ignored_path(rel.parts)
                or any(part.casefold() in _OVERVIEW_SKIP_DIRS for part in rel.parts)):
            continue
        if p in named:  # already read in full as task-named source
            continue
        if not p.is_file() or p.suffix.lower() not in _OVERVIEW_CODE_EXTS:
            continue
        low = p.name.lower()
        if "test" in low or ".min." in low or low.endswith(".d.ts"):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > 250_000:  # skip generated/bundled
            continue
        candidates.append((size, p))
    cap = 8
    # First, CONTRACT/interface files (registry/protocol/factory/…) — usually
    # small, so the largest-file heuristic misses them; missing them is exactly
    # why the council "recommended" a Protocol that already exists. Then a couple
    # of central-by-name files, then FILL THE REST with the largest (core logic).
    by_size = sorted(candidates, key=lambda t: t[0], reverse=True)
    contracts = [p for _, p in by_size
                 if any(h in p.stem.lower() for h in _OVERVIEW_CONTRACT_HINTS)]
    central = [p for _, p in by_size
               if any(h in p.stem.lower() for h in _OVERVIEW_CORE_HINTS)]
    for p in contracts[:2] + central[:2]:
        if p not in picked:
            picked.append(p)
    for _, p in by_size:
        if len(picked) >= cap:
            break
        if p not in picked:
            picked.append(p)
    for p in picked[:cap]:
        try:
            body = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if body.strip():
            parts.append(f"--- {p.relative_to(root).as_posix()} (source, head) ---\n{body[:1500]}")
            if len(body) > 1500:
                surface = _api_surface(body)
                if surface:
                    parts.append(f"--- {p.relative_to(root).as_posix()} (API surface — "
                                 f"declarations from the whole file) ---\n{surface}")

    if not parts:
        return ""
    # The "HOW TO RECOMMEND" directive is for ANALYSIS tasks (research/question)
    # whose deliverable is advice. For a task that PRODUCES output — a story to
    # write, a file to build — it is wrong-altitude noise that reframes "write
    # Benny's next story" as "recommend improvements", so omit it there.
    cls = session.classification
    directive = "" if (cls and cls.produces_output) else (
        "\n\nHOW TO RECOMMEND:\n"
        "1. FIRST infer WHAT THIS APP IS and its constraints from its README/docs "
        "and code — e.g. a LOCAL single-user tool vs a production multi-user "
        "service. Recommendations MUST fit that. Do NOT propose production/scale/"
        "multi-user hardening (auth/JWT, rate-limiting, async ORM + connection "
        "pooling, Docker, OpenTelemetry/Prometheus, field encryption, 'concurrency "
        "under load') for a LOCAL single-user app — that is wrong-altitude advice.\n"
        "2. Do NOT recommend adding something that ALREADY EXISTS in the code shown "
        "(e.g. an adapter Protocol, a backend, tests) — check first; if it exists, "
        "suggest improving it, not introducing it.\n"
        "3. GROUND each recommendation in specific code — name the file/function/"
        "feature. Avoid generic best-practice filler ('add docs/tests/observability') "
        "unless the code visibly lacks it and you point to where.\n"
        "4. Prefer concrete, app-specific improvements a developer could start today."
    )
    overview = ("ESTABLISHED FOLDER (real content the coordinator read for you from "
            f"{session.established_root} — analyze THIS, not assumptions):\n"
            + "\n\n".join(parts))
    # Matched-source files are individually bounded above. Do not silently cut
    # their endings again with the generic project-overview cap.
    if cls and cls.match_source:
        return overview + directive
    limit = (
        config.PORTFOLIO_OVERVIEW_MAX_CHARS
        if portfolio else config.OVERVIEW_MAX_CHARS
    )
    return overview[:limit] + directive


def _conversation_overview(session: Session) -> str:
    """For a CONTINUED conversation: the prior turns plus the human's latest
    response, so the council builds on the discussion and engages with what the
    human said instead of re-stating its earlier conclusion. Empty on turn one."""
    turns = session.turns or []
    if not turns:
        return ""
    prior = turns[:-1]
    latest = turns[-1]
    parts: list[str] = []
    if prior:
        hist = "\n\n".join(
            f"{'YOU (human)' if t.get('role') == 'user' else 'COUNCIL'}: {str(t.get('text',''))[:1400]}"
            for t in prior)
        parts.append("CONVERSATION SO FAR:\n" + hist)
    if latest.get("role") == "user":
        parts.append(
            "THE HUMAN'S LATEST RESPONSE — address THIS directly. Engage with their "
            "point (agree, push back with evidence, or refine); do NOT just repeat your "
            f"previous conclusion:\n{latest.get('text','')}")
    return "\n\n".join(parts)

# session_id -> why the proactive web lookup failed, so the end of the run can
# explain the gap instead of leaving it to be inferred from an empty trail.
_WEB_FAILURES: dict[str, str] = {}

_WEB_SKILLS = ("web_search", "public_web_search", "web_fetch")

# "Source" alone is usually source CODE: a live read-only review of local apps
# ("read enough of the source to explain what the app does") was stopped as
# unsourced research because a web lookup found no citations. Only the
# citation sense counts: sources that are cited, listed, external, credible...
_CITED_SOURCES = (
    r"(?:cite|cited|citing|with|include|including|list|listing|provide|add|"
    r"reputable|credible|primary|secondary|external|online|web|published|"
    r"authoritative|academic|reliable|trusted)\s+(?:the\s+|your\s+|its\s+|their\s+)?"
    r"sources|sources?\s+(?:cited|for\s+(?:each|every|all)|and\s+citations)|"
    r"source-backed"
)


def _requires_retrieved_research(session: Session) -> bool:
    text = _execution_task(session).lower()
    return bool(re.search(
        r"\b(?:research(?:ed|ing)?|cite|citations?|verify online|"
        r"look up|web research|current information|" + _CITED_SOURCES + r")\b",
        text,
    ))


def _requires_auditable_research(session: Session) -> bool:
    text = _execution_task(session).lower()
    return bool(re.search(
        r"\b(?:research\s+heavily|cite|citations?|documented research|"
        + _CITED_SOURCES + r")\b", text,
    ))


def _has_usable_retrieved_research(session: Session) -> bool:
    if session.research_mode != "retrieved":
        return False
    if not _requires_auditable_research(session):
        return True
    return any(
        item.get("mode") == "retrieved" and item.get("sources")
        for item in session.research_provenance
    )


def _research_provenance_note(session: Session, store: LogStore) -> None:
    """Say so when a task that asked for research did none.

    A model answering from memory and a model answering from sources are not
    the same claim, and only one of them is what "research heavily the works of
    Auguste Escoffier" asks for. Every run to date performed ZERO web lookups
    while producing content presented as researched -- the capability is
    enabled and allowed to every role, but it is Google Search grounding via
    the Gemini SDK and there was no key, so it was inert and silent.

    Unverified recall is a legitimate result. Passing it off as research is not.
    """
    cls = session.classification
    if not cls:
        return
    wanted = _requires_retrieved_research(session) or (
        bool(cls.needs_facts) and cls.task_type != TaskType.code)
    if not wanted:
        return
    # Repair/release sessions legitimately inherit a hash-bound retrieved
    # corpus from the goal. They need not pay for the same web call again, and
    # the absence of a current-session tool event does not erase provenance.
    if _has_usable_retrieved_research(session):
        session.research_mode = "retrieved"
        return
    reason = _WEB_FAILURES.pop(session.session_id, "")
    if not config.WEB_ENABLED:
        # An operator who switched web access off already knows. This note is
        # for the SILENT gap -- a capability that is enabled, permitted, and
        # inert -- not for a choice somebody made deliberately.
        return
    if "api key" in reason.lower() or "gemini" in reason.lower():
        why = ("no Gemini API key is configured — web_search is Google Search "
               "grounding through that SDK, so it cannot run (Settings → API keys)")
    elif reason:
        why = f"the web lookup failed: {reason[:160]}"
    else:
        why = "no seat requested a web lookup"
    note = (f"this task asked for research but NO web lookup was performed ({why}); "
            f"the content is the models' own recall and is unverified against sources")
    session.research_mode = (
        "capability_gap" if reason or not config.WEB_ENABLED else "recall_only"
    )
    session.research_provenance.append({
        "mode": session.research_mode, "reason": why, "recorded_at": utcnow(),
    })
    session.unresolved.append(note)
    store.log_event(session.session_id, "research_unsourced",
                    {"reason": why, "tools_called": list(session.tools_called or [])})


def _web_overview(session: Session, data_dir: Path) -> str:
    """Proactively look up current info ONCE up front for fact-needing tasks with
    no local source — so the council has REAL web data even if the researcher
    seat fails or no agent thinks to call web_search. (Having internet access
    available is not the same as using it; this uses it.) Best-effort; bounded."""
    cls = session.classification
    if not config.WEB_ENABLED:
        if _requires_retrieved_research(session):
            session.research_mode = "capability_gap"
            _WEB_FAILURES[session.session_id] = "web research is disabled"
        return ""
    if not (cls and cls.needs_facts):
        return ""
    if _has_usable_retrieved_research(session):
        cached = next(
            (str(item.get("evidence") or "")
             for item in reversed(session.research_provenance)
             if item.get("mode") == "retrieved" and item.get("evidence")),
            "",
        )
        if cached:
            return (
                "VERIFIED RESEARCH REUSED FROM THE GOAL CHECKPOINT:\n" + cached
            )
    # A from-scratch build (code/greenfield) doesn't need up-front web research —
    # skip the slow web call; the lead can still request web_search if it needs it.
    if cls.task_type == TaskType.code:
        return ""
    # An attached document is the source. A paid search is added only when the
    # task asks for one, and the document's own text is never the query.
    if session.attachments and not _requires_retrieved_research(session):
        return ""
    query = (session.task.text or "").split(_ATTACHMENTS_MARKER, 1)[0]
    from . import usage, web
    result = ""
    lookup_error: Optional[Exception] = None
    attempts = 1 + config.WEB_SEARCH_TRANSPORT_RETRIES
    for attempt in range(attempts):
        try:
            with usage.for_run(session.session_id):
                result = web.web_search(query, data_dir=data_dir)
            lookup_error = None
            break
        except Exception as e:  # noqa: BLE001 — classified below
            lookup_error = e
            message = str(e).lower()
            transient = any(marker in message for marker in (
                "connection", "timed out", "timeout", "getaddrinfo",
                "temporarily unavailable", "10053", "10054",
            ))
            if not transient or attempt + 1 >= attempts:
                break
    primary_error = str(lookup_error) if lookup_error is not None else ""
    if lookup_error is not None:
        try:
            result = web.public_web_search(query)
            lookup_error = None
            if "public_web_search" not in session.tools_called:
                session.tools_called.append("public_web_search")
            store_note = {
                "mode": "provider_failover",
                "from": "gemini_google_search",
                "to": "bing_rss",
                "reason": primary_error[:300],
                "recorded_at": utcnow(),
            }
            session.research_provenance.append(store_note)
        except Exception as fallback_error:  # noqa: BLE001 - both errors retained
            lookup_error = RuntimeError(
                f"primary web provider failed ({primary_error}); "
                f"fallback provider failed ({fallback_error})"
            )
    if lookup_error is not None:
        # Best-effort must still be VISIBLE. This swallowed every failure, so a
        # run asked to "research heavily" performed zero lookups, said nothing,
        # and shipped a hundred recipes recalled from model memory. The most
        # common cause is no Gemini API key: web_search is Google Search
        # grounding through that SDK, so with no key the capability is present,
        # permitted to every seat, and inert.
        _WEB_FAILURES[session.session_id] = str(lookup_error)
        session.research_mode = "capability_gap"
        session.research_provenance.append({
            "mode": "capability_gap", "reason": str(lookup_error)[:300],
            "attempts": attempt + 1,
            "recorded_at": utcnow(),
        })
        return ""
    if not result or not result.strip():
        session.research_mode = "capability_gap"
        _WEB_FAILURES[session.session_id] = "web lookup returned no usable evidence"
        return ""
    session.research_mode = "retrieved"
    if "web_search" not in session.tools_called:
        session.tools_called.append("web_search")
    urls = list(dict.fromkeys(
        item.rstrip(".,;:")
        for item in re.findall(r"https?://[^\s)>\]]+", result)
    ))
    if _requires_auditable_research(session) and not urls:
        reason = "web lookup returned no source citations"
        session.research_mode = "capability_gap"
        _WEB_FAILURES[session.session_id] = reason
        session.research_provenance.append({
            "mode": "capability_gap", "reason": reason,
            "recorded_at": utcnow(),
        })
        return ""
    session.research_provenance.append({
        "mode": "retrieved", "query": query[:500],
        "sources": urls[:40], "evidence": result[:config.WEB_SEARCH_MAX_CHARS],
        "recorded_at": utcnow(),
    })
    return ("WEB RESEARCH (current information the coordinator looked up on the live "
            "web for this task — trust and use it; you may request more with "
            "'SKILL: web_search <query>' / 'SKILL: web_fetch <url>'):\n" + result)
