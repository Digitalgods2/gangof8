"""Removing scratch folders nobody needs any more, without touching a live run."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from . import config


def _dir_mtime(p: Path) -> float:
    """A directory's mtime for GC ordering; 0 if it vanished under us."""
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _prune_empty_dirs(root: Path, *, protect: Optional[set] = None,
                      min_age_s: float = 0.0) -> int:
    """Remove empty directories under `root`, deepest first. Returns the count.

    Deleting files leaves their folders behind, so scratch space slowly fills
    with hollow trees that no size-based or age-based sweep notices: they hold
    no bytes and their mtime keeps changing as children are removed. Walking
    bottom-up matters — emptying a leaf is what makes its parent empty, and a
    single top-down pass would miss every parent it had already visited.

    `root` itself is never removed (a live writer expects it to exist), and
    nothing in `protect` is touched.

    `min_age_s` is not a retention policy — it is a safety guard. An empty
    directory is ambiguous: it may be debris, or it may be a folder created
    seconds ago by a writer that has not saved its first file yet. Deleting
    the second kind pulls the ground out from under a running call, so a
    freshly-touched directory is always left alone. Best-effort — never
    raises."""
    import os
    import time as _time

    protect = protect or set()
    cutoff = _time.time() - min_age_s if min_age_s else None
    # Removing a child updates the parent's mtime, which would make the parent
    # look freshly-touched and protect it until the next sweep — so a deep
    # hollow tree would peel only one layer per run. Our own deletions are not
    # evidence that someone is writing here, so they never confer protection.
    emptied_by_us: set = set()
    removed = 0
    try:
        if not root.is_dir():
            return 0
        for dirpath, _dirnames, _files in os.walk(root, topdown=False):
            d = Path(dirpath)
            if d == root or str(d) in protect or d.name in protect:
                continue
            try:
                if (cutoff is not None and _dir_mtime(d) > cutoff
                        and d not in emptied_by_us):
                    continue  # too fresh — a writer may be about to use it
                if next(d.iterdir(), None) is None:
                    d.rmdir()
                    removed += 1
                    emptied_by_us.add(d.parent)
            except OSError:
                continue  # vanished, in use, or not actually empty — leave it
    except OSError:
        pass
    return removed


class Cleanup:
    def _gc_sandboxes(self, keep: Optional[int] = None) -> dict:
        """Delete old per-session sandbox scratch folders so they don't accumulate
        without bound. KEEPS: every sandbox belonging to a still-active/paused
        session (its files may still be needed to resume or promote), plus the
        `keep` most-recently-touched of the rest (so recent runs stay openable in
        the dashboard). Only session sandboxes; the CLI scratch root is swept by
        _gc_cli_scratch. Best-effort — never raises.

        A session's quarantined ungoverned writes live inside its sandbox, so
        they are retired with it and need no separate bound."""
        import shutil

        keep = config.SANDBOX_KEEP if keep is None else keep
        root = config.SANDBOX_ROOT
        removed = 0
        try:
            if not root.is_dir():
                return {"removed": 0}
            active = {s.get("session_id") for s in self.store.list_sessions(limit=None)
                      if s.get("status") not in ("done", "cancelled")}
            dirs = [d for d in root.iterdir() if d.is_dir() and d.name.startswith("s_")]
            dirs.sort(key=lambda d: _dir_mtime(d), reverse=True)
            kept = 0
            for d in dirs:
                if d.name in active:
                    continue  # in use — never GC (and doesn't count toward `keep`)
                kept += 1
                if kept <= keep:
                    # Retained for inspection — but the tree inside it still
                    # collects empty folders that no size or age rule notices.
                    # The session is finished, so nothing is writing here.
                    removed += _prune_empty_dirs(d)
                    continue
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
        except OSError:
            pass
        if removed:
            self._sys_log("sandboxes_gc", {"removed": removed, "kept": keep})
        return {"removed": removed}

    @staticmethod
    def _gc_goal_workspace_root(
        root: Path, live: set[str], grace: float, cutoff: float,
    ) -> int:
        """Prune one goal-workspace root without touching live goals."""
        import shutil

        removed = 0
        if not root.is_dir():
            return removed
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name in live:
                continue
            if grace and _dir_mtime(entry) > cutoff:
                continue
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        for goal_id in live:
            goal_dir = root / goal_id
            if goal_dir.is_dir():
                removed += _prune_empty_dirs(
                    goal_dir, protect={"stage"}, min_age_s=grace * 3600)
        return removed

    def _gc_goal_workspaces(self, grace_hours: Optional[float] = None) -> dict:
        """Delete per-goal staging directories whose goal no longer exists.

        Every other scratch space here has a bound — sandboxes keep the newest
        SANDBOX_KEEP, CLI scratch expires by age. Goal staging had none, and
        clearing history removes the goal ROW while leaving its directory on
        disk, so orphans accumulated permanently (21 dirs / 4.5 MB observed).

        A directory is removed only when no goal row owns it. Live goals are
        never touched whatever their age or size, and a grace window protects
        a goal whose row is being written right now, so this can never delete
        staging out from under a starting run. Best-effort — never raises.

        `grace_hours=0` skips that wait, for the one caller that has already
        deleted every goal row on purpose: after "clear history" there is no
        row left to settle, and honouring the window there would strand the
        staging of the run the user just cleared."""
        import shutil
        import time as _time

        root = self._data_dir / "goal-workspaces"
        removed = 0
        try:
            if not root.is_dir():
                root = config.GOAL_WORKSPACE_ROOT.resolve()
            live = {g.goal_id for g in self.goals.list()}
            grace = (config.GOAL_WORKSPACE_GRACE_HOURS
                     if grace_hours is None else grace_hours)
            cutoff = _time.time() - grace * 3600
            for entry in root.iterdir():
                if not entry.is_dir() or entry.name in live:
                    continue
                if grace and _dir_mtime(entry) > cutoff:
                    continue  # too fresh to be sure its goal row is settled
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
            # A live goal keeps its directory, but the tree under it still
            # collects empty folders as packages are staged and promoted.
            # Its own dir and its `stage` root are protected — a running
            # package expects both to exist.
            for goal_id in live:
                goal_dir = root / goal_id
                if goal_dir.is_dir():
                    removed += _prune_empty_dirs(
                        goal_dir, protect={"stage"}, min_age_s=grace * 3600)
        except OSError:
            pass
        external = config.GOAL_WORKSPACE_ROOT.resolve()
        if external != root.resolve():
            try:
                removed += self._gc_goal_workspace_root(
                    external, live, grace, cutoff,
                )
            except OSError:
                pass
        if removed:
            self._sys_log("goal_workspaces_gc", {"removed": removed})
        return {"removed": removed}

    def _gc_cli_scratch(self) -> dict:
        """Sweep SANDBOX_ROOT/cli-neutral, the root every local CLI seat runs in.

        Three things collect there and none of them used to be cleaned:

        - `call-*` — one per agent call. Normally removed the moment the call
          ends; a killed server or a hard crash strands them. Swept once they
          are older than CLI_SCRATCH_MAX_AGE_HOURS and no live call owns them.
        - `_ungoverned` — writes that could not be attributed to a session.
          Bounded to the newest UNGOVERNED_ORPHAN_KEEP.
        - anything else — legacy debris from when every call shared this one
          directory, plus whatever a seat drops straight into the root.

        Never deletes a directory a running call still owns, whatever its age:
        a call has no fixed duration, so an age threshold alone would eventually
        delete live scratch out from under a working seat. Best-effort."""
        import shutil
        import time as _time

        from .adapters.cli import live_call_dirs

        root = config.SANDBOX_ROOT / "cli-neutral"
        removed = 0
        try:
            if not root.is_dir():
                return {"removed": 0}
            live = live_call_dirs()
            cutoff = _time.time() - config.CLI_SCRATCH_MAX_AGE_HOURS * 3600
            keep_orphans = config.UNGOVERNED_ORPHAN_KEEP
            for entry in root.iterdir():
                if str(entry) in live:
                    continue
                if entry.name == "_ungoverned":
                    if not entry.is_dir():
                        continue
                    kids = sorted((k for k in entry.iterdir()),
                                  key=_dir_mtime, reverse=True)
                    for stale in kids[keep_orphans:]:
                        shutil.rmtree(stale, ignore_errors=True) if stale.is_dir()                             else stale.unlink(missing_ok=True)
                        removed += 1
                    continue
                if config.CLI_SCRATCH_MAX_AGE_HOURS and _dir_mtime(entry) > cutoff:
                    continue  # recent — a call may be about to use it
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            # No empty-directory sweep belongs here. Every entry under this
            # root is already governed: stale ones are deleted above whether
            # or not they hold files, recent ones must survive because a call
            # may be about to write into them, and `_ungoverned` children are
            # bounded by UNGOVERNED_ORPHAN_KEEP rather than by emptiness.
            # A blanket prune would override all three.
        except OSError:
            pass
        if removed:
            self._sys_log("cli_scratch_gc", {"removed": removed})
        return {"removed": removed}
