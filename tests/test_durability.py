"""Runs are not lost or left stuck by a restart, a second worker, a bad setting or
a long history."""

import json
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from gangof8 import config
from gangof8.logstore import LogStore
from gangof8.models import (ApprovalRequest, FinalAnswer, Goal, GoalMilestone, InputRequest,
                            ProposedAction, Role, Session, SessionStatus, Task)
from gangof8.run_actions import _execute_actions
from gangof8.service import GangOf8Service


def _session(session_id, goal=None, index=0, status=SessionStatus.deliberating, **kw):
    return Session(
        session_id=session_id, status=status, goal_id=goal.goal_id if goal else None,
        goal_milestone=index if goal else None, goal_epoch=goal.epoch if goal else 0,
        task=Task(task_id=f"t_{session_id}", session_id=session_id, text="write a summary"), **kw)


def _goal(*statuses, **kw):
    return Goal(
        text="summarize the results", status=kw.pop("status", "running"), epoch=1,
        collaboration_mode="build_team", delivery_mode="final_batch", milestones=[
            GoalMilestone(index=i, package_id=f"wp_{i + 1}", owner="mock", title=f"part {i + 1}",
                          task_text="summarize", status=status, requires_delivery=False,
                          contract_declared=True,
                          session_id=f"s_{i}" if status in ("running", "done") else None)
            for i, status in enumerate(statuses)], **kw)


def _until(check, seconds=5):
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return check()


# ---- restart ----------------------------------------------------------------


def test_a_restart_with_two_running_packages_leaves_a_goal_that_can_resume(tmp_path):
    first = GangOf8Service(data_dir=tmp_path)
    goal = _goal("running", "running", "pending")
    goal.milestones[2].depends_on = [0, 1]
    for i in (0, 1):
        first.store.save_session(_session(f"s_{i}", goal, i))
    goal.worker_lease = "held by the dead process"
    first.goals.save(goal)

    restarted = GangOf8Service(data_dir=tmp_path)
    assert _until(lambda: restarted.goals.get(goal.goal_id).status == "paused"), (
        restarted.goals.get(goal.goal_id).status)
    assert [m.status for m in restarted.goals.get(goal.goal_id).milestones] == ["pending"] * 3
    assert restarted.resume_goal(goal.goal_id)["status"] != "paused"


def test_a_restart_during_the_final_review_saves_what_the_retry_decides(tmp_path, monkeypatch):
    first = GangOf8Service(data_dir=tmp_path)
    goal = _goal("done", status="awaiting_release", worker_lease="held by the dead process")
    first.goals.save(goal)

    def rejected(self, goal):
        goal.status, goal.last_error = "paused", "the reviewer found a defect"

    monkeypatch.setattr(GangOf8Service, "_prepare_goal_release", rejected)
    restarted = GangOf8Service(data_dir=tmp_path)
    assert _until(lambda: restarted.goals.get(goal.goal_id).status == "paused")
    assert restarted.goals.get(goal.goal_id).last_error == "the reviewer found a defect"
    assert not restarted.goals.get(goal.goal_id).worker_lease


def test_a_restart_does_not_pay_for_a_review_that_only_waits_for_a_folder(tmp_path, monkeypatch):
    first = GangOf8Service(data_dir=tmp_path)
    goal = _goal("done", status="awaiting_release", release_session_id="s_release")
    first.store.save_session(_session("s_release", goal, status=SessionStatus.awaiting_input))
    first.goals.save(goal)
    prepared = []
    monkeypatch.setattr(GangOf8Service, "_prepare_goal_release",
                        lambda self, goal: prepared.append(goal))
    restarted = GangOf8Service(data_dir=tmp_path)
    restarted._pool.shutdown(wait=True)
    assert prepared == []
    assert restarted.goals.get(goal.goal_id).status == "awaiting_release"


def test_a_restart_keeps_a_package_that_waits_for_the_user(tmp_path):
    first = GangOf8Service(data_dir=tmp_path)
    goal = _goal("running")
    waiting = _session("s_0", goal, status=SessionStatus.awaiting_input)
    waiting.input_requests.append(InputRequest(
        session_id="s_0", agent="system", role=Role.coordinator, round=0,
        purpose="continue_rounds", resume_token="", question="More?"))
    first.store.save_session(waiting)
    first.goals.save(goal)
    restarted = GangOf8Service(data_dir=tmp_path)
    restarted._pool.shutdown(wait=True)
    kept = restarted.goals.get(goal.goal_id)
    assert (kept.status, kept.epoch) == ("running", 1), "its answer must still count"
    assert kept.milestones[0].session_id == "s_0"


def test_one_unreadable_goal_does_not_stop_the_others_from_recovering(tmp_path, monkeypatch):
    first = GangOf8Service(data_dir=tmp_path)
    broken, fine = _goal("running"), _goal("running")
    first.goals.save(broken)
    first.goals.save(fine)
    real = GangOf8Service._reconcile_goal_orphan

    def reconcile(self, goal):
        if goal.goal_id == broken.goal_id:
            raise RuntimeError("bad record")
        real(self, goal)

    monkeypatch.setattr(GangOf8Service, "_reconcile_goal_orphan", reconcile)
    restarted = GangOf8Service(data_dir=tmp_path)
    assert restarted.goals.get(fine.goal_id).status == "paused"


# ---- two workers ------------------------------------------------------------


def test_only_one_worker_can_claim_a_session(tmp_path):
    store = LogStore(tmp_path)
    for attempt in range(20):
        store.save_session(_session(f"s_{attempt}"))
        start = threading.Barrier(8)

        def claim(_):
            start.wait()
            return store.claim_worker_lease(f"s_{attempt}")

        with ThreadPoolExecutor(8) as pool:
            assert len([t for t in pool.map(claim, range(8)) if t]) == 1


def test_packages_that_finish_together_are_all_recorded(tmp_path, monkeypatch):
    svc = GangOf8Service(data_dir=tmp_path)
    count = 6
    goal = _goal(*["running"] * count)
    svc.goals.save(goal)
    finished = []
    for i in range(count):
        session = _session(f"s_{i}", goal, i, SessionStatus.done, outcome="succeeded",
                           final=FinalAnswer(answer=f"part {i}", confidence="high"))
        svc.store.save_session(session)
        finished.append(session)
    real = svc._goal_acceptance
    monkeypatch.setattr(svc, "_goal_acceptance", lambda *a: time.sleep(0.5) or real(*a))
    released = []
    monkeypatch.setattr(svc, "_prepare_goal_release", lambda goal: released.append(goal.goal_id))
    with ThreadPoolExecutor(count) as pool:
        list(pool.map(svc._maybe_advance_goal, finished))
    stored = svc.goals.get(goal.goal_id)
    assert [m.status for m in stored.milestones] == ["done"] * count, "the wait was 2 seconds"
    assert released == [goal.goal_id]


def test_starting_a_package_while_another_finishes_keeps_both(tmp_path, monkeypatch):
    svc = GangOf8Service(data_dir=tmp_path)
    goal = _goal("running", "pending")
    svc.goals.save(goal)
    done = _session("s_0", goal, 0, SessionStatus.done, outcome="succeeded",
                    final=FinalAnswer(answer="part 1", confidence="high"))
    svc.store.save_session(done)
    accepting, real = threading.Event(), svc._goal_acceptance

    def slow(*args):
        accepting.set()
        time.sleep(0.4)
        return real(*args)

    monkeypatch.setattr(svc, "_goal_acceptance", slow)
    started = []
    real_bind = svc._bind_milestone_session

    def bind(goal, index):
        result = real_bind(goal, index)
        if result:
            started.append(result[1].session_id)
        return result

    monkeypatch.setattr(svc, "_bind_milestone_session", bind)
    monkeypatch.setattr(svc, "_run_owned", lambda session, *a, **k: session)
    advancing = threading.Thread(target=svc._maybe_advance_goal, args=(done, True))
    advancing.start()
    accepting.wait(5)
    svc._start_ready_packages(goal, background=True)
    advancing.join(10)
    stored = svc.goals.get(goal.goal_id)
    assert [m.status for m in stored.milestones] == ["done", "running"]
    assert started == [stored.milestones[1].session_id], "started once, so paid for once"


def test_a_save_from_before_a_cancel_does_not_revive_the_goal(tmp_path):
    svc = GangOf8Service(data_dir=tmp_path)
    goal = _goal("running")
    svc.goals.save(goal)
    stale = svc.goals.get(goal.goal_id)
    svc.goals.cancel(goal.goal_id)
    svc.goals.save(stale)
    assert svc.goals.get(goal.goal_id).status == "cancelled"


# ---- stopping a model -------------------------------------------------------


_SERVER = """
import subprocess, sys
from gangof8 import cancellation
helper = "import time; time.sleep(60)"
seat = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', sys.argv[1]]); "
        "print(p.pid, flush=True); p.wait()")
p = subprocess.Popen([sys.executable, "-c", seat, helper], stdout=subprocess.PIPE)
p.stdout.readline()
cancellation.kill_tree(p)
p.stdout.read()  # returns only once the helper, which also holds it, is gone
print("server still running")
"""


def test_stopping_a_call_kills_its_helpers_but_not_the_server():
    # In a process of its own: on macOS/Linux, stopping a call killed the server.
    done = subprocess.run([sys.executable, "-c", _SERVER], capture_output=True, text=True,
                          timeout=30, start_new_session=True)
    assert done.stdout.strip() == "server still running", done


# ---- settings ---------------------------------------------------------------


@pytest.mark.parametrize("patch", [
    {"role_agents": {"wizard": "codex"}},
    {"backend": "cloud"},
    {"risk_boundary": "extreme"},
    {"rounds_per_consent": 0},
    {"budgets": {"trivial": {"max_agent_calls": -1}}},
])
def test_a_bad_setting_is_refused_and_the_app_still_starts(tmp_path, patch):
    svc = GangOf8Service(data_dir=tmp_path)
    svc.update_settings({"cli_enabled": {"codex": False}})
    with pytest.raises(ValueError):
        svc.update_settings(patch)
    assert svc.settings.cli_enabled == {"codex": False}
    assert GangOf8Service(data_dir=tmp_path).settings == svc.settings


def test_a_bad_value_already_on_disk_does_not_reset_the_others(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({
        "settings_version": 2, "role_agents": {"wizard": "codex"},
        "cli_enabled": {"codex": False}}), encoding="utf-8")
    settings = GangOf8Service(data_dir=tmp_path).settings
    assert settings.role_agents == {} and settings.cli_enabled == {"codex": False}


# ---- long histories ---------------------------------------------------------


def test_an_approval_is_still_listed_after_many_newer_sessions(tmp_path):
    svc = GangOf8Service(data_dir=tmp_path)
    old = _session("s_old", status=SessionStatus.awaiting_approval)
    old.created_at = "2020-01-01T00:00:00+00:00"
    old.approvals.append(ApprovalRequest(
        approval_id="a_old", session_id="s_old", action="promote: a.txt", category="promote"))
    svc.store.save_session(old)
    for i in range(120):
        svc.store.save_session(_session(f"s_{i}", status=SessionStatus.done))
    assert [a["approval_id"] for a in svc.pending_approvals()] == ["a_old"]


def test_a_finished_session_is_parsed_once_and_changes_still_show(tmp_path, monkeypatch):
    store = LogStore(tmp_path)
    done, live = _session("s_done", status=SessionStatus.done), _session("s_live")
    store.save_session(done)
    store.save_session(live)
    store.list_sessions()
    parsed, real = [], json.loads
    monkeypatch.setattr("gangof8.logstore.json.loads",
                        lambda text: parsed.append(real(text)["session_id"]) or real(text))
    store.list_sessions()
    assert parsed == ["s_live"]
    done.outcome = "partial"
    store.save_session(done)
    assert {s["session_id"]: s["outcome"] for s in store.list_sessions()}["s_done"] == "partial"
    store.delete_session("s_done")
    assert [s["session_id"] for s in store.list_sessions()] == ["s_live"]


# ---- delivering one file ----------------------------------------------------


def _waiting_promote(tmp_path, old="the user's version\n", new="the council's version\n"):
    """A session paused on the approval of one file, as the dashboard shows it."""
    svc = GangOf8Service(data_dir=tmp_path / "data")
    workspace, project = tmp_path / "workspace", tmp_path / "project"
    workspace.mkdir()
    project.mkdir()
    (workspace / "a.txt").write_text(new, encoding="utf-8")
    (project / "a.txt").write_text(old, encoding="utf-8")
    session = _session("s_promote", workspace_root=str(workspace), established_root=str(project))
    session.proposed_actions.append(ProposedAction(
        session_id="s_promote", kind="promote", role=Role.implementer, filename="a.txt",
        args={"filename": "a.txt"}))
    svc.store.save_session(session)
    assert _run_actions(svc, session), "it waits for the user"
    return svc, session, project / "a.txt"


def _run_actions(svc, session):
    if session.status != SessionStatus.deliberating:
        svc.manager.transition(session, SessionStatus.deliberating)
    return _execute_actions(session, svc.manager, svc.governance, svc.store)


def _approve(svc, session, **kw):
    pending = next(a for a in session.approvals if a.status == "pending")
    svc.governance.resolve(session, pending.approval_id, True, **kw)


@pytest.mark.parametrize("approve_all", [False, True])
def test_a_file_edited_after_the_approval_is_not_overwritten(tmp_path, approve_all):
    svc, session, target = _waiting_promote(tmp_path)
    target.write_text("edited while the approval was waiting\n", encoding="utf-8")
    _approve(svc, session, approve_all=approve_all)
    assert _run_actions(svc, session), "it asks again"
    assert target.read_text(encoding="utf-8") == "edited while the approval was waiting\n"
    again = next(a for a in session.approvals if a.status == "pending")
    assert "changed after you approved" in again.action
    assert "-edited while the approval was waiting" in again.details
    _approve(svc, session)
    assert not _run_actions(svc, session)
    assert target.read_text(encoding="utf-8") == "the council's version\n"


def test_an_unchanged_file_is_delivered_on_the_first_approval(tmp_path):
    svc, session, target = _waiting_promote(tmp_path)
    _approve(svc, session)
    assert not _run_actions(svc, session)
    assert target.read_text(encoding="utf-8") == "the council's version\n"
    assert [p.name for p in target.parent.iterdir()] == ["a.txt"]


def test_a_failed_delivery_leaves_the_users_file_whole(tmp_path, monkeypatch):
    svc, session, target = _waiting_promote(tmp_path)

    def full_disk(src, dst):
        with open(dst, "w") as out:
            out.write("the cou")
        raise OSError("No space left on device")

    monkeypatch.setattr("gangof8.skills.shutil.copyfile", full_disk)
    _approve(svc, session)
    _run_actions(svc, session)
    assert session.proposed_actions[0].status == "failed"
    assert target.read_text(encoding="utf-8") == "the user's version\n"
    assert [p.name for p in target.parent.iterdir()] == ["a.txt"]


# ---- these tests themselves -------------------------------------------------


def test_the_tests_do_not_open_the_users_own_data():
    from gangof8.main import service
    home = Path(tempfile.gettempdir()).resolve()
    assert home in service._data_dir.resolve().parents
    assert home in config.GOAL_WORKSPACE_ROOT.resolve().parents
