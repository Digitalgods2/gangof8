"""Artifact marker parsing and body cleanup.

This module contains the pure text-handling pieces used by the deliberation
loop: ARTIFACT/EDIT/RUNTESTS/PROMOTE parsing plus cleanup of model-emitted file
bodies. It deliberately has no orchestration or side effects.
"""

from __future__ import annotations

import re

from .models import ProposedAction, Role


_BINARY_ARTIFACT_SUFFIXES = {
    ".7z", ".avi", ".docx", ".gif", ".gz", ".ico", ".jpeg", ".jpg",
    ".mov", ".mp3", ".mp4", ".pdf", ".png", ".pptx", ".tar", ".webp",
    ".xlsx", ".zip",
}


# 'ARTIFACT: <filename>' followed by raw file contents. A live recovery
# supervisor returned a complete 45KB generator as 'BEGIN ARTIFACT <path>' ...
# 'END ARTIFACT'; the dropped body silently re-ran the broken producer. That
# variant is accepted only in upper case with a space-free path, so prose such
# as "Begin artifact review" can never open a file.
ARTIFACT_MARKER = re.compile(
    r"^\s*(?:(?:\*\*)?ARTIFACT(?:\*\*)?\s*:\s*(?:\*\*)?"
    r"|(?-i:BEGIN[ _]ARTIFACT)[ \t]*:?[ \t]*(?=\S+[ \t]*$))"
    r"\s*(.+?)\s*(?:\*\*)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# Explicit terminator for the v2 artifact envelope.  The older protocol relied
# on the next action marker (or end-of-response), so a model's friendly closing
# explanation became JavaScript bytes.  The terminator makes file boundaries
# independent of whatever the model says afterwards.
ARTIFACT_END_MARKER = re.compile(
    r"^[ \t]*(?:<<<\s*)?END[_ ]ARTIFACT(?:\s*>>>)?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# One side of an EDIT. It can never contain another edit's opening marker, so a
# malformed block is dropped alone instead of swallowing the edit after it.
_EDIT_SIDE = r"(?:(?!\n[ \t]*<{7,}).)*?"

# 'EDIT: <filename>' with conflict-marker-like OLD/NEW blocks. An empty NEW side
# is a deletion. A frontier
# reviewer proposing several edits in one reply commonly numbers and labels
# them ("OLD/NEW EDIT 1:", "EDIT #2:") by echoing this file's own prompt
# wording back — tolerate that prefix/suffix so a real, usable repair is never
# silently discarded merely because the model counted its edits out loud.
EDIT_MARKER = re.compile(
    r"^[ \t]*(?:\*\*)?(?:OLD/NEW[ \t]+)?EDIT(?:\*\*)?[ \t]*(?:#?\d+)?[ \t]*:[ \t]*(?P<file>[^\r\n]+?)[ \t]*\n"
    r"[ \t]*<{7,}[^\n]*\n(?:(?P<old>" + _EDIT_SIDE + r")\n)??[ \t]*={7,}[^\n]*\n"
    r"(?:(?P<new>" + _EDIT_SIDE + r")\n)??[ \t]*>{7,}[^\n]*",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)

# Frontier reviewers sometimes return the same exact-edit contract using
# labeled fenced blocks instead of merge-conflict markers.  This is still a
# deterministic surgical edit: the executor requires OLD to occur uniquely in
# the target before replacing it.  Accept the common form so a usable repair is
# not discarded merely because the model decorated its headings — including a
# blank line for readability between the header, the OLD/NEW labels, and their
# fences, which a strict single-newline join used to reject outright even
# though every section was still unambiguous.
FENCED_EDIT_MARKER = re.compile(
    r"^[ \t]*(?:={3,}[ \t]*)?(?:\*\*)?(?:OLD/NEW[ \t]+)?EDIT(?:\*\*)?[ \t]*(?:#?\d+)?[ \t]*:[ \t]*"
    r"(?P<file>[^\r\n]+?)(?:[ \t]+={3,})?[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*(?:\*\*)?OLD(?:\*\*)?[ \t]*:[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*```[^\r\n]*\r?\n(?P<old>.*?)\r?\n[ \t]*```[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*(?:\*\*)?NEW(?:\*\*)?[ \t]*:[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*```[^\r\n]*\r?\n(?:(?P<new>.*?)\r?\n)??[ \t]*```[ \t]*",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)

# Another common Markdown presentation wraps the whole labeled edit in one code
# fence. Keep this form strict (one outer fence, explicit OLD/NEW labels) so the
# replacement boundary is unambiguous and ordinary prose is never parsed as an
# edit. Same numbered-header and blank-line tolerance as FENCED_EDIT_MARKER.
OUTER_FENCED_EDIT_MARKER = re.compile(
    r"^[ \t]*```[^\r\n]*\r?\n"
    r"[ \t]*(?:={3,}[ \t]*)?(?:\*\*)?(?:OLD/NEW[ \t]+)?(?:EDIT|FILE)(?:\*\*)?[ \t]*(?:#?\d+)?[ \t]*:[ \t]*"
    r"(?P<file>[^\r\n]+?)(?:[ \t]+={3,})?[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"[ \t]*(?:\*\*)?OLD(?:\*\*)?[ \t]*:[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"(?P<old>.*?)\r?\n"
    r"[ \t]*(?:\*\*)?NEW(?:\*\*)?[ \t]*:[ \t]*\r?\n(?:[ \t]*\r?\n)*"
    r"(?:(?P<new>.*?)\r?\n)??[ \t]*```[ \t]*",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)

# 'RUNTESTS: <command>' proposes a free test run; command optional.
RUNTESTS_MARKER = re.compile(
    r"^[ \t]*(?:\*\*)?RUN_?TESTS(?:\*\*)?[ \t]*:[ \t]*(?P<cmd>.*?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# 'BUILD: <command>' + 'PRODUCES: <files>' proposes running a build whose OUTPUT
# is the deliverable. This is the only governed route to a file the council
# cannot type out — a PDF, an archive, anything binary. ARTIFACT carries a text
# body by definition, so without this a task whose deliverable is binary has no
# governed path at all: the run either ships the wrong format (a manuscript
# where a PDF was wanted) or a seat quietly produces it outside the kernel,
# where nothing verifies, records, or promotes it.
BUILD_MARKER = re.compile(
    r"^[ \t]*(?:\*\*)?BUILD(?:\*\*)?[ \t]*:[ \t]*(?P<cmd>.+?)[ \t]*\r?\n"
    r"[ \t]*(?:\*\*)?PRODUCES(?:\*\*)?[ \t]*:[ \t]*(?P<produces>.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# 'INSTALL: <packages>' proposes installing the third-party packages a BUILD
# needs. Kept a SEPARATE decision from the build itself: running a script the
# human just read is not the same as fetching and executing arbitrary package
# code from the network, so each gets its own approval card naming exactly what
# it does. Packages install into the session's own directory, never the
# coordinator's environment.
INSTALL_MARKER = re.compile(
    r"^[ \t]*(?:\*\*)?INSTALL(?:\*\*)?[ \t]*:[ \t]*(?P<packages>.+?)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# 'PROMOTE: <filename>' proposes copying a council file into the established
# folder, the approval-gated boundary that touches real user code.
PROMOTE_MARKER = re.compile(
    r"^[ \t]*(?:\*\*)?PROMOTE(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?\s*(?P<file>.+?)\s*(?:\*\*)?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# Any block start bounds an ARTIFACT that has no END_ARTIFACT, so later
# EDIT/RUNTESTS/PROMOTE blocks are not swallowed into the file body. Upper case
# only: 'build:', 'install:' and 'edit:' are ordinary lines in Compose files,
# Makefiles, CI configs and object literals, and used to cut those files short.
BLOCK_START = re.compile(
    r"^[ \t]*(?:={3,}[ \t]*)?(?:\*\*)?(?:OLD/NEW[ \t]+)?"
    r"(?:ARTIFACT|EDIT(?:[ \t]*#?\d+)?|RUN_?TESTS|BUILD|INSTALL|PROMOTE)(?:\*\*)?[ \t]*:",
    re.MULTILINE,
)

# A codifier can return an ARTIFACT header inside the replacement side of an
# EDIT block. That header is protocol, never document content. Strip it only
# when it is the first line, so ordinary references later in a document remain.
_LEADING_ARTIFACT_HEADER = re.compile(
    r"^\s*(?:\*\*)?ARTIFACT(?:\*\*)?\s*:\s*[^\r\n]+(?:\r?\n|$)",
    re.IGNORECASE,
)


_OUTER_FILENAME_WRAPPERS = (
    ("`", "`"), ("'", "'"), ('"', '"'), ("‘", "’"), ("“", "”"),
)


def canonical_protocol_filename(raw: str) -> str:
    """Strip matching presentation wrappers from a model-emitted path.

    Matching outer Markdown/quote characters are syntax, never filename bytes.
    Internal apostrophes (for example ``Benny's-theme.css``) are preserved.
    """
    name = str(raw or "").strip()
    changed = True
    while name and changed:
        changed = False
        if len(name) >= 4 and name.startswith("**") and name.endswith("**"):
            name = name[2:-2].strip()
            changed = True
            continue
        for left, right in _OUTER_FILENAME_WRAPPERS:
            if len(name) >= 2 and name.startswith(left) and name.endswith(right):
                name = name[len(left):len(name) - len(right)].strip()
                changed = True
                break
    name = name.replace("\\", "/")
    if (not name or any(ord(ch) < 32 for ch in name)
            or name[0] in "`'\"‘“" or name[-1] in "`'\"’”"):
        return ""
    return name


def parse_proposals(sid: str, text: str, role: Role = Role.implementer) -> list[ProposedAction]:
    """Parse marker blocks into ProposedActions in document order."""
    edits = [m for marker in (EDIT_MARKER, FENCED_EDIT_MARKER, OUTER_FENCED_EDIT_MARKER)
             for m in marker.finditer(text)]
    headers = [m for m in ARTIFACT_MARKER.finditer(text)
               if not any(e.start() < m.start() < e.end() for e in edits)]
    starts = [m.start() for m in BLOCK_START.finditer(text)]
    ends = [m.start() for m in ARTIFACT_END_MARKER.finditer(text)]

    def content_end(after: int) -> int:
        """END_ARTIFACT alone closes a file; everything before it is the file.
        Only a body with no terminator of its own stops at the next block."""
        limit = min((m.start() for m in headers if m.start() >= after), default=len(text))
        end = min((e for e in ends if after <= e < limit), default=None)
        if end is not None:
            return end
        return min((s for s in starts if after <= s < limit), default=limit)

    bodies = [(m.end(), content_end(m.end())) for m in headers]

    def inside_file(position: int) -> bool:
        return any(start <= position < end for start, end in bodies)

    found: list[tuple[int, ProposedAction]] = []
    for m, (body_start, body_end) in zip(headers, bodies):
        fn = canonical_protocol_filename(m.group(1))
        if not fn:
            continue
        # ARTIFACT is a Unicode text envelope. Treating an opaque/binary path
        # as if the model could type its bytes created corrupt PDFs that later
        # reviewers were asked to reason about. Binary outputs must arrive via
        # BUILD/PRODUCES (or a coordinator transform) instead.
        from pathlib import Path
        if Path(fn).suffix.lower() in _BINARY_ARTIFACT_SUFFIXES:
            continue
        body = clean_artifact_body(text[body_start:body_end], fn)
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="write_file", role=role,
            filename=fn, content=body, args={"filename": fn, "content": body})))
    for m in edits:
        fn = canonical_protocol_filename(m.group("file"))
        if not fn or inside_file(m.start()):
            continue
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="edit_file", role=role, filename=fn,
            args={"filename": fn, "old": m.group("old") or "", "new": m.group("new") or ""})))
    for m in RUNTESTS_MARKER.finditer(text):
        if inside_file(m.start()):
            continue
        cmd = (m.group("cmd") or "").strip()
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="run_tests", role=role,
            filename=cmd or "pytest -q", args={"command": cmd})))
    for m in INSTALL_MARKER.finditer(text):
        if inside_file(m.start()):
            continue
        packages = ", ".join(
            p.strip() for p in (m.group("packages") or "").split(",") if p.strip())
        if not packages:
            continue
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="install_deps", role=role,
            # the package list IS the identity: it is what the approval card shows
            filename=packages, args={"packages": packages})))
    for m in BUILD_MARKER.finditer(text):
        if inside_file(m.start()):
            continue
        cmd = (m.group("cmd") or "").strip()
        produces = [f for f in (canonical_protocol_filename(p)
                                for p in (m.group("produces") or "").split(",")) if f]
        if not cmd or not produces:
            continue
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="build_artifact", role=role,
            # the command IS the identity: it is what the approval card shows
            filename=cmd, args={"command": cmd, "produces": ",".join(produces)})))
    for m in PROMOTE_MARKER.finditer(text):
        if inside_file(m.start()):
            continue
        fn = canonical_protocol_filename(m.group("file"))
        if not fn:
            continue
        found.append((m.start(), ProposedAction(
            session_id=sid, kind="promote", role=Role.implementer,
            filename=fn, args={"filename": fn})))
    return [action for _, action in sorted(found, key=lambda t: t[0])]


def strip_code_fence(text: str) -> str:
    """Drop a single wrapping ``` / ```lang fence."""
    t = text.strip()
    if not t.startswith("```"):
        return t
    lines = t.splitlines()
    lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def html_doc_end(low: str) -> int:
    """Index just past the structural </html> in a lowercased HTML string."""
    first = low.find("</html>")
    if first == -1:
        return -1
    body_close = low.rfind("</body>")
    idx = low.rfind("</html>") if (body_close != -1 and first < body_close) else first
    return idx + len("</html>")


# Source files a model may follow with Markdown release notes, and which the
# fallback below therefore trims.
_TRAILING_PROSE_SUFFIXES = (
    ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".py",
)
# Languages where '# ' STARTS A COMMENT, so a Markdown-heading match is not
# evidence of trailing prose — it is ordinary source.
#
# This cost a live deliverable. A 54,000-character reportlab generator was cut
# to 514 bytes at its first comment:
#
#     sys.exit(1)                       <- previous line ends in ')'
#                                       <- blank
#     # Global Registries to track ...  <- matched '^\s*#{1,6}\s+', file cut HERE
#
# The remains were still valid Python, so ast.parse passed, verification passed,
# and the truncated file was promoted over the good copy already on disk. Every
# Python artifact this system produced was exposed: a comment following any line
# ending in ')', ';', '}' or ']' triggers it, which is most Python ever written.
# CSS ids ('#header {') and JS private fields ('#count') have no space after the
# hash and never matched, which is why this only ever bit Python.
_HASH_COMMENT_SUFFIXES = (".py",)
_PRESENTATION_TAIL = (
    r"\*\*(?:what|summary|implementation|features?|"
    r"changes?|notes?|files?|how\b)[^*]*\*\*"
)
_PRESENTATION_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+|" + _PRESENTATION_TAIL + r")", re.IGNORECASE)
_PRESENTATION_BOLD_ONLY = re.compile(
    r"^\s*(?:" + _PRESENTATION_TAIL + r")", re.IGNORECASE)


def clean_artifact_body(raw: str, filename: str = "") -> str:
    """Extract the real file body from an agent's ARTIFACT content."""
    t = raw.strip()
    while (match := _LEADING_ARTIFACT_HEADER.match(t)):
        t = t[match.end():].lstrip()
    name = filename.lower()
    low = t.lower()
    if name.endswith((".html", ".htm")):
        starts = [i for i in (low.find("<!doctype"), low.find("<html")) if i != -1]
        e = html_doc_end(low)
        if starts and e != -1 and e > min(starts):
            return t[min(starts):e].strip()
    elif name.endswith(".svg"):
        s = low.find("<svg")
        e = low.rfind("</svg>")
        if s != -1 and e != -1 and e + len("</svg>") > s:
            return t[s:e + len("</svg>")].strip()
    if t.startswith("```"):
        lines = t.splitlines()
        fences = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("```")]
        if len(fences) == 2 and fences[0] == 0:
            return "\n".join(lines[1:fences[1]]).strip()
    # Legacy/raw source fallback.  Some coding CLIs obeyed ARTIFACT but omitted
    # the requested fence/end marker, then appended Markdown release notes.  Do
    # not broadly guess where arbitrary prose begins; trim only unmistakable
    # presentation headings after a plausible complete source statement.  The
    # normal syntax/acceptance gate still validates the resulting candidate.
    if name.endswith(_TRAILING_PROSE_SUFFIXES):
        lines = t.splitlines()
        presentation = (
            _PRESENTATION_BOLD_ONLY if name.endswith(_HASH_COMMENT_SUFFIXES)
            else _PRESENTATION_HEADING
        )
        for i, line in enumerate(lines):
            if i < 4 or not presentation.match(line):
                continue
            candidate = "\n".join(lines[:i]).rstrip()
            previous = next((ln.strip() for ln in reversed(lines[:i]) if ln.strip()), "")
            if candidate and previous.endswith((";", "}", ")", "]")):
                return candidate
    return t


def basename(name: str) -> str:
    return name.replace("\\", "/").split("/")[-1].strip()
