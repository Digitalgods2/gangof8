"""The dashboard in a real browser: what the user sees, presses and types."""

import os
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from gangof8 import main
from gangof8.browser_acceptance import _launch_browser
from gangof8.models import (ApprovalRequest, FinalAnswer, Goal, GoalMilestone, Session,
                            SessionStatus, Task)
from gangof8.service import GangOf8Service


def _session(svc, session_id, status=SessionStatus.done, **kw):
    session = Session(
        session_id=session_id, status=status,
        task=Task(task_id=f"t_{session_id}", session_id=session_id, text=session_id), **kw)
    if status == SessionStatus.done:
        session.outcome, session.final = "succeeded", FinalAnswer(answer="x", confidence="high")
    svc.store.save_session(session)
    return session


@pytest.fixture(scope="module")
def chrome():
    with sync_playwright() as playwright:
        browser, _, failures = _launch_browser(playwright, 15_000)
        if browser is None:
            # Only a missing browser on a developer's machine is a reason to skip.
            (pytest.fail if os.environ.get("CI") else pytest.skip)(f"no browser: {failures}")
        yield browser
        browser.close()


@pytest.fixture
def svc(tmp_path, monkeypatch):
    service = GangOf8Service(data_dir=tmp_path)
    monkeypatch.setattr(main, "service", service)
    return service


@pytest.fixture
def page(chrome, svc):
    server = uvicorn.Server(uvicorn.Config(main.app, port=0, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.02)
    page = chrome.new_page(viewport={"width": 1400, "height": 950})
    page.crashes = []
    page.on("pageerror", lambda error: page.crashes.append(str(error)))
    page.home = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/"
    yield page
    assert page.crashes == []
    page.close()
    server.should_exit = True


def _open(page, session_id):
    page.evaluate("id => select(id)", session_id)
    page.wait_for_function("id => document.getElementById('right').dataset.session === id",
                           arg=session_id)


@pytest.mark.parametrize("width", [360, 800])
def test_a_narrow_screen_has_the_message_box_and_no_sideways_scroll(page, svc, width):
    _session(svc, "s_one")
    page.set_viewport_size({"width": width, "height": 800})
    page.goto(page.home)
    _open(page, "s_one")
    assert page.evaluate("document.documentElement.scrollWidth") == width
    composer = page.locator("#composer")
    for control in (page.locator("#task"), composer.get_by_role("button", name="Send")):
        box = control.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width
        assert box["y"] + box["height"] <= 800


def test_a_refused_approval_says_why_and_keeps_the_first_decision(page, svc):
    waiting = _session(svc, "s_wait", SessionStatus.awaiting_approval)
    waiting.approvals.append(ApprovalRequest(
        approval_id="a_1", session_id="s_wait", action="promote: a.txt", category="promote"))
    svc.store.save_session(waiting)
    page.goto(page.home)
    _open(page, "s_wait")
    svc.governance.resolve(waiting, "a_1", False)  # decided in another window
    with page.expect_event("dialog") as shown:
        page.once("dialog", lambda dialog: dialog.accept())
        page.evaluate("void resolveApproval('a_1', true)")
    assert shown.value.message == "Could not approve this: this was already denied"
    assert svc.manager.load("s_wait").approvals[0].status == "denied"


def test_an_opened_package_stays_open_while_the_goal_works(page, svc):
    goal = Goal(text="a long build", status="running", epoch=1, current_index=1, milestones=[
        GoalMilestone(index=i, package_id=f"wp_{i}", title=f"part {i}", task_text="t",
                      status=status, session_id=f"s_{i}")
        for i, status in enumerate(("done", "running"))])
    for i, status in enumerate((SessionStatus.done, SessionStatus.deliberating)):
        _session(svc, f"s_{i}", status, goal_id=goal.goal_id, work_package_id=f"wp_{i}")
    svc.goals.save(goal)
    page.goto(page.home)
    page.wait_for_function("current === 's_1'")  # follows the active package by itself
    page.locator("#goals [data-row=s_0]").click()
    page.evaluate("refresh()")
    page.evaluate("refresh()")
    assert page.evaluate("current") == "s_0"
    page.locator("#goals [data-row=s_1]").click()  # back to following
    page.evaluate("refresh()")
    assert page.evaluate("_picked") is None


def test_what_was_typed_for_one_session_stays_with_it(page, svc):
    _session(svc, "s_one")
    _session(svc, "s_two")
    page.goto(page.home)
    _open(page, "s_one")
    typed = "[evalNotes.value, followupText.value, fuAttachments.length]"
    page.evaluate("evalNotes.value = 'good'; followupText.value = 'shorter, please';"
                  "fuAttachments.push({id: 'u_1', name: 'a.pdf', kind: 'document'})")
    _open(page, "s_two")
    assert page.evaluate(typed) == ["", "", 0]
    _open(page, "s_one")
    assert page.evaluate(typed) == ["good", "shorter, please", 1]


def test_the_keyboard_opens_rows_and_closes_dialogs(page, svc):
    _session(svc, "s_one")
    page.goto(page.home)
    page.locator("#sessions [data-row=s_one]").focus()
    page.keyboard.press("Enter")
    page.wait_for_function("document.getElementById('right').dataset.session === 's_one'")
    assert page.evaluate("document.activeElement.dataset.row") == "s_one"
    for label, overlay in (("Help", "helpOverlay"), ("Settings", "settingsOverlay")):
        page.locator("header").get_by_role("button", name=label).click()
        on_top = page.evaluate(
            "id => document.getElementById(id).contains("
            "document.elementFromPoint(innerWidth / 2, innerHeight - 60))", overlay)
        assert on_top, f"{label} opens above the message box"
        page.keyboard.press("Escape")
        assert not page.locator(f"#{overlay}").is_visible()


def test_a_seat_that_is_not_set_up_says_what_it_needs(page, svc, monkeypatch):
    monkeypatch.setattr("gangof8.seat_setup.cli_available", lambda seat: seat == "claude")
    monkeypatch.setattr(svc.secrets, "has", lambda name: False)
    page.goto(page.home)
    page.wait_for_selector("#aiSeatToggles label.missing")
    shown = dict(page.evaluate("[...document.querySelectorAll('#aiSeatToggles label')].map("
                               "l => [l.querySelector('input').dataset.seat, l.innerText])"))
    assert shown["claude"] == "Anthropic"
    assert "not installed" in shown["codex"] and "needs a key" in shown["kimi"]
