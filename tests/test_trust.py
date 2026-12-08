"""'Succeeded' has to mean it: the reviewer is never an author, failing tests and
dead seats are not successes, and what a model wrote or was given is not cut
short in silence. Every case here was reproduced on real code before the fix."""

import base64
import hashlib
import re
import sys
from pathlib import Path

import pytest

from gangof8 import (
    artifacts, best_of, config, loop, peer_review, run_actions, run_context, validation,
)
from gangof8 import goal_release
from gangof8.classifier import classify
from gangof8.models import (Classification, Complexity, Contribution, Council, CouncilMember,
                            FinalAnswer, Goal, GoalMilestone, ProposedAction, Risk, Role,
                            Session, SessionStatus, Task, TaskType)
from gangof8.registry import AdapterResult, AgentError, AgentInputRequired
from gangof8.service import GangOf8Service

ROLES = {Role.lead: "alpha", Role.code_generator: "beta", Role.summarizer: "beta",
         Role.critic: "beta", Role.fact_validator: "gamma", Role.red_team: "alpha"}


class Seat:
    """A fake model. `reply(role, prompt)` returns text, or raises."""

    def __init__(self, name, reply):
        self.name, self.reply, self.reviewed = name, reply, 0

    def call(self, role, prompt, timeout_s, images=None):
        if "INDEPENDENT REVIEWER" in prompt:
            self.reviewed += 1
            if not hasattr(self, "review"):
                return AdapterResult(content="REVIEW: PASS", duration_ms=1)
            return AdapterResult(content=self.review, duration_ms=1)
        return AdapterResult(content=self.reply(role, prompt), duration_ms=1)


def _service(tmp_path, monkeypatch, panel=(), roles=ROLES, **replies):
    monkeypatch.setattr(config, "REVIEW_MODE", "on")
    svc = GangOf8Service(data_dir=tmp_path / "data", role_agents=dict(roles), panel=list(panel))
    seats = {name: Seat(name, reply) for name, reply in replies.items()}
    for seat in seats.values():
        svc.registry.register(seat)
    monkeypatch.setattr(svc.registry, "names", lambda: sorted(seats))
    return svc, seats


# ---- the reviewer is never an author ----------------------------------------


def test_the_talent_that_wrote_a_delegated_file_does_not_review_it(tmp_path, monkeypatch):
    def lead(role, prompt):
        if "Results from the talents" in prompt:
            return "Integrated the delegated file.\nROUND: DONE"
        return "DELEGATE: code_generator - write greet.py in full"

    svc, seats = _service(
        tmp_path, monkeypatch, alpha=lead,
        beta=lambda role, prompt: "ARTIFACT: greet.py\nprint('hello')\nEND_ARTIFACT",
        gamma=lambda role, prompt: "ok")
    session = svc.run("Write greet.py, a tiny script that prints hello.", source="test")

    write = next(a for a in session.proposed_actions if a.kind == "write_file")
    assert write.authors == ["beta"]
    assert session.review["verdict"] == "pass"
    assert session.review["reviewer"] != "beta", "beta is first in the checking roles, and wrote it"
    assert seats["beta"].reviewed == 0


def test_the_best_of_n_winner_does_not_review_its_own_file(tmp_path):
    session = Session(session_id="s_bon", task=Task(task_id="t", session_id="s_bon", text="x"))
    session.contributions.append(
        Contribution(round=0, role=Role.lead, agent="alpha", content="shipped beta's file"))
    council = Council(members=[CouncilMember(role=Role.lead, agent="alpha", active=True),
                               CouncilMember(role=Role.summarizer, agent="gamma", active=True)])
    session.council = council
    store = loop.LogStore(tmp_path)
    best_of._ship_winner(session, store, "game.py", "print(1)\n", ["beta", "gamma"])
    session.proposed_actions[0].status = "executed"

    class Names:
        def names(self):
            return ["alpha", "beta", "gamma"]

    authors = peer_review._file_authors(session)
    assert authors == ["beta", "gamma"], "the winner and the codifier whose fixes shipped"
    assert [m.agent for m in peer_review._review_seats(session, council, Names(), authors)] == ["alpha"]


def test_a_full_rewrite_replaces_the_earlier_authors_and_an_edit_joins_them():
    session = Session(session_id="s", task=Task(task_id="t", session_id="s", text="x"))

    def add(kind, author, status="executed"):
        session.proposed_actions.append(ProposedAction(
            session_id="s", kind=kind, filename="a.py", authors=[author], status=status))

    add("write_file", "alpha")
    add("edit_file", "beta")
    assert peer_review._file_authors(session) == ["alpha", "beta"]
    add("write_file", "gamma")
    add("edit_file", "alpha", status="failed")
    assert peer_review._file_authors(session) == ["gamma"]


def test_the_seat_that_composed_the_answer_does_not_review_it(tmp_path, monkeypatch):
    svc, seats = _service(
        tmp_path, monkeypatch,
        alpha=lambda role, prompt: "Short note.\nROUND: DONE",
        beta=lambda role, prompt: "ANSWER: Air scatters blue light the most.\nCONFIDENCE: high",
        gamma=lambda role, prompt: "ok")
    session = svc.run("Why is the sky blue?", source="test")

    assert session.final.authors == ["beta"]
    assert session.review["reviewer"] == "gamma", "the lead supplied the substance, so it goes last"
    assert seats["beta"].reviewed == 0


def test_a_reviewer_without_a_verdict_is_replaced_and_a_missing_check_is_disclosed(
        tmp_path, monkeypatch):
    replies = dict(
        alpha=lambda role, prompt: "Short note.\nROUND: DONE",
        beta=lambda role, prompt: "ANSWER: Air scatters blue light the most.\nCONFIDENCE: high",
        gamma=lambda role, prompt: "ok")
    svc, seats = _service(tmp_path / "a", monkeypatch, **replies)
    seats["gamma"].review = "Looks interesting."
    session = svc.run("Why is the sky blue?", source="test")
    assert session.review["verdict"] == "pass" and session.review["reviewer"] == "alpha"
    assert session.final.confidence == "high"

    svc, seats = _service(tmp_path / "b", monkeypatch, **replies)
    seats["gamma"].review = seats["alpha"].review = "Looks interesting."
    session = svc.run("Why is the sky blue?", source="test")
    assert session.review["verdict"] == "skipped"
    assert session.final.confidence == "medium"
    assert any("no other model checked this result" in r for r in session.final.risks_unresolved)


def test_a_release_without_a_frontier_seat_is_still_reviewed(tmp_path, monkeypatch):
    """A panel with neither Claude nor Codex used to ship with the review skipped."""
    asked = []

    def reviewer(current, _registry, _store, member, prompt, timeout_s=None, **_kw):
        asked.append(member.agent)
        ids = sorted(set(re.findall(r"^(R\d+):", prompt, re.MULTILINE)))
        return Contribution(round=0, role=member.role, agent=member.agent, content="\n".join(
            [f"CHECK {i}: PASS - fine" for i in ids] + ["VERDICT: PASS"]))

    monkeypatch.setattr(goal_release, "_agent_call", reviewer)
    service = GangOf8Service(data_dir=tmp_path / "data", panel=["gemini", "glm", "qwen"])
    monkeypatch.setattr(service, "_frontier_seats", lambda: ["claude", "codex"])
    monkeypatch.setattr(service.registry, "names", lambda: ["gemini", "glm", "qwen"])
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "notes.md").write_text("# Notes\n\nComplete.\n", encoding="utf-8")
    digest = hashlib.sha256((stage / "notes.md").read_bytes()).hexdigest()
    goal = Goal(
        text="Write the notes", status="running", current_index=0,
        collaboration_mode="build_team", delivery_mode="final_batch", staging_root=str(stage),
        milestones=[GoalMilestone(
            index=0, package_id="wp_1", owner="gemini", title="notes", task_text="write",
            status="done", contract_declared=True, requires_delivery=True,
            required_files=["notes.md"], release_files=["notes.md"], release_declared=True,
            accepted_hashes={"notes.md": digest},
            output_provenance={"notes.md": {"agent": "gemini", "authors": ["glm"]}})],
    )
    service.goals.save(goal)
    service._prepare_goal_release(goal)

    assert asked == ["qwen"], "gemini owns the package and glm repaired the file"
    release = service.manager.load(goal.release_session_id)
    assert release.quality_gate["verdict"] == "PASS"


# ---- what counts as success -------------------------------------------------


TESTED = ("ARTIFACT: calc.py\ndef add(a, b):\n    return a - b\nEND_ARTIFACT\n"
          "ARTIFACT: test_calc.py\nfrom calc import add\n\ndef test_add():\n"
          "    assert add(2, 2) == 4\nEND_ARTIFACT\nRUNTESTS: {command}\n")


def _run_approved(svc, task):
    session = svc.run(task, source="test")
    while session.status == SessionStatus.awaiting_approval:
        pending = next(a for a in session.approvals if a.status == "pending")
        session = svc.approve(session.session_id, pending.approval_id, True)
    return session


@pytest.mark.parametrize("command", ["python -m pytest -q", "pytest -q test_calc.py"])
def test_a_build_whose_own_tests_fail_is_not_delivered_as_a_success(
        tmp_path, monkeypatch, command):
    svc, _ = _service(
        tmp_path, monkeypatch, gamma=lambda role, prompt: "ok", beta=lambda role, prompt: "ok",
        alpha=lambda role, prompt: ("I cannot see a problem." if "TEST OUTPUT:" in prompt
                                    else TESTED.format(command=command)))
    session = _run_approved(svc, "Write calc.py with an add function and a test, test_calc.py.")

    run = next(a for a in session.proposed_actions if a.kind == "run_tests")
    assert run.status == "executed" and "1 failed" in run.result_path, "pytest really ran"
    assert session.outcome == "failed_verification"
    assert session.status == SessionStatus.failed
    assert session.final.confidence == "low" and "still fail" in session.final.answer


def test_a_repair_must_fix_every_failing_command_not_only_the_last(tmp_path, monkeypatch):
    draft = ("ARTIFACT: a.py\nif True print('x')\nEND_ARTIFACT\n"
             "ARTIFACT: b.py\nprint('fine')\nEND_ARTIFACT\n"
             "RUNTESTS: python -m py_compile a.py\nRUNTESTS: python -m py_compile b.py\n")
    asked = []

    def lead(role, prompt):
        if "TEST OUTPUT:" in prompt:
            asked.append(prompt)
            return "ARTIFACT: a.py\nprint('x')\nEND_ARTIFACT"
        return draft

    svc, _ = _service(tmp_path, monkeypatch, alpha=lead,
                      beta=lambda role, prompt: "ok", gamma=lambda role, prompt: "ok")
    session = svc.run("Write a.py and b.py, two tiny scripts.", source="test")
    assert len(asked) == 1, "a.py failed even though the last command passed"
    assert not run_actions._failing_tests(session)
    assert session.outcome == "succeeded"


def test_a_run_where_every_model_fails_is_a_failure(tmp_path, monkeypatch):
    def dead(role, prompt):
        raise AgentError("not signed in")

    svc, _ = _service(tmp_path, monkeypatch, alpha=dead, beta=dead, gamma=dead)
    session = svc.run("Why is the sky blue?", source="test")
    assert session.outcome == "failed" and session.status == SessionStatus.failed
    assert "No model produced an answer" in session.final.answer
    assert not session.review, "nobody is paid to check an answer that does not exist"


def test_a_leftover_fragment_is_partial_not_succeeded(tmp_path, monkeypatch):
    def summarizer(role, prompt):
        raise AgentError("offline")

    def lead(role, prompt):
        if role == Role.summarizer:
            raise AgentError("offline")
        return "Short note.\nROUND: DONE"

    svc, _ = _service(tmp_path, monkeypatch, alpha=lead, beta=summarizer, gamma=summarizer)
    session = svc.run("Why is the sky blue?", source="test")
    assert session.final.partial and session.final.answer.startswith("Partial result")
    assert session.outcome == "partial"


def test_an_answer_finished_after_a_question_to_the_user_is_still_checked(tmp_path, monkeypatch):
    def summarizer(role, prompt):
        raise AgentInputRequired("Which planet?", resume_token="t1")

    def run(where, resumed):
        svc, seats = _service(
            where, monkeypatch, alpha=lambda role, prompt: "Short note.\nROUND: DONE",
            beta=summarizer, gamma=lambda role, prompt: "ok")
        seats["beta"].resume = lambda token, answer, timeout_s: AdapterResult(
            content=resumed, duration_ms=1)
        session = svc.run("Why is the sky blue?", source="test")
        assert session.status == SessionStatus.awaiting_input
        return svc.answer(session.session_id, session.input_requests[0].input_id, "Earth")

    session = run(tmp_path / "a", "ANSWER: Air scatters blue light the most.\nCONFIDENCE: high")
    assert session.outcome == "succeeded" and session.review["reviewer"] == "gamma"
    assert session.turns[-1]["text"] == session.final.answer
    session = run(tmp_path / "b", "")
    assert session.outcome != "succeeded"


def test_a_question_about_a_finished_goal_reaches_a_model(tmp_path, monkeypatch):
    svc, _ = _service(
        tmp_path, monkeypatch,
        alpha=lambda role, prompt: "Short note.\nROUND: DONE",
        beta=lambda role, prompt: "ANSWER: It stores scores in local storage.\nCONFIDENCE: high",
        gamma=lambda role, prompt: "ok")
    goal = Goal(text="Build the game", status="completed")
    svc.goals.save(goal)
    parent = svc._open("Build the game", "goal", None)
    parent.goal_id = goal.goal_id
    parent.status = SessionStatus.done
    parent.final = FinalAnswer(answer="Delivered.", confidence="high")
    svc.store.save_session(parent)

    child = svc.continue_session(
        parent.session_id, "Where are the scores stored?", background=False)
    assert child.outcome == "succeeded"
    assert "local storage" in child.final.answer


def test_python_tests_use_the_apps_own_python():
    assert validation.approved_test_argv("python -m pytest -q") == [
        sys.executable, "-m", "pytest", "-q"]
    assert validation.approved_test_argv("pytest tests") == [
        sys.executable, "-m", "pytest", "tests"]
    for refused in ("python -c print(1)", "python -m http.server", "python -m pip install x",
                    "python -I -m http.server"):
        with pytest.raises(validation.ValidationCommandError):
            validation.approved_test_argv(refused)


@pytest.mark.parametrize("directive, attached, produces", [
    ("What are the main risks in this contract?", "contract.txt", False),
    ("Explain what this code does", "main.py", False),
    ("What does this do?", "main.py", False),
    ("Fix the bug", "main.py", True),
    ("Write summary.md from the attachment", "contract.txt", True),
    ("Should a small desktop app use SQLite or Postgres?", "", False),
    ("Can you build a small desktop app?", "", True),
    ("What is a good name for it? Build the app.", "", True),
])
def test_a_question_is_not_failed_for_writing_no_file(directive, attached, produces):
    """Words inside an attachment used to turn every question about it into a
    coding task, which then failed because no file was written."""
    body = (f"\n\nAttachments provided by the user:\n--- Attached text file: {attached} ---\n"
            "The application must build and deploy the API function in app.py."
            if attached else "")
    assert classify(directive + body).produces_output is produces


# ---- judging ----------------------------------------------------------------


def _judge(tmp_path, names, replies):
    session = Session(session_id="s_j", task=Task(task_id="t", session_id="s_j", text="x"))
    group = [{"agent": n, "base": "a.py", "namespaced": f"{n}__a.py", "content": f"BODY-{n}"}
             for n in names]
    prompts = {}

    def call(member, prompt, timeout_s=None):
        prompts[member.agent] = prompt
        return Contribution(round=0, role=member.role, agent=member.agent,
                            content=replies[member.agent])

    judges = [CouncilMember(role=Role.panelist, agent=n) for n in replies]
    return best_of._score_candidates(session, judges, group, call, loop.LogStore(tmp_path)), prompts


def test_a_judge_does_not_decide_the_vote_for_its_own_file(tmp_path):
    def scores(a, b, c, winner):
        return (f"SCORE Candidate 1: {a}\nSCORE Candidate 2: {b}\nSCORE Candidate 3: {c}\n"
                f"WINNER: Candidate {winner}\nDEFECT: something")

    (ordered, agg, votes, defects, judged), prompts = _judge(tmp_path, ["a", "b", "c"], {
        "a": scores(10, 6, 2, 1), "b": scores(5, 9, 2, 2), "c": scores(5, 8, 3, 2)})
    assert judged == 3
    assert votes == {1: 1, 2: 2, 3: 0}, "a's vote for itself goes to its best rival, and b's likewise"
    assert agg == {1: 15, 2: 21, 3: 6}, "own scores dropped, then put back on a three-judge scale"
    assert defects[1] == [], "a defect list about its own file is not evidence about a rival"
    first = [re.search(r"BODY-(\w)", prompts[j]).group(1) for j in ("a", "b", "c")]
    assert first == ["a", "b", "c"], "each judge starts reading from a different candidate"


def test_a_tie_is_not_settled_by_file_length():
    ordered = [{"content": "short"}, {"content": "padded " * 500}]
    flipped = list(reversed(ordered))
    agg, votes = {1: 7, 2: 7}, {1: 1, 2: 1}

    def winner(items):
        return max(items, key=lambda c: best_of._candidate_rank(items, agg, votes, items.index(c)))

    assert winner(ordered) is winner(flipped), "the order of the list does not matter either"
    assert winner(ordered)["content"] == "short"


# ---- nothing is cut short in silence ----------------------------------------


@pytest.mark.parametrize("name, body", [
    ("docker-compose.yml", "services:\n  web:\n    build: .\n    image: web"),
    ("Makefile", "all: build\n\nbuild: main.c\n\tcc main.c\n\ninstall: build\n\tcp a /bin"),
    ("menu.ts", "export const menu = {\n  edit: 'Edit',\n  build: 1,\n  promote: true,\n};"),
    ("HOWTO.md", "# How\n\nBUILD: run make\nINSTALL: pip\nPROMOTE: x.txt\n\nDone."),
])
def test_a_file_ends_at_end_artifact_whatever_its_lines_look_like(name, body):
    reply = f"Here.\nARTIFACT: {name}\n{body}\nEND_ARTIFACT\nPROMOTE: {name}\n"
    actions = artifacts.parse_proposals("s", reply)
    assert [a.kind for a in actions] == ["write_file", "promote"], "file text is never a command"
    assert actions[0].content == body


def test_an_edit_can_delete_and_a_broken_edit_does_not_take_the_next_one():
    good = "EDIT: b.py\n<<<<<<< OLD\nx = 1\n=======\nx = 2\n>>>>>>> NEW\n"

    def edits(text):
        return [(a.filename, a.args["old"], a.args["new"])
                for a in artifacts.parse_proposals("s", text)]

    delete = "EDIT: a.py\n<<<<<<< OLD\nprint('gone')\n=======\n>>>>>>> NEW\n\n"
    assert edits(delete + good) == [("a.py", "print('gone')", ""), ("b.py", "x = 1", "x = 2")]
    fenced = "EDIT: a.py\nOLD:\n```\nprint('gone')\n```\nNEW:\n```\n```\n"
    assert edits(fenced) == [("a.py", "print('gone')", "")]
    unclosed = "EDIT: a.py\n<<<<<<< OLD\nfoo\n=======\nbar\n\n"
    assert edits(unclosed + good) == [("b.py", "x = 1", "x = 2")]


@pytest.mark.parametrize("task, expected", [
    ("Create a report about dogs and save it as dogs.pdf", "dogs.pdf"),
    ("Write a guide called Dog Care Guide.pdf please", "Dog Care Guide.pdf"),
    ('Save the report as "my dogs.pdf" for me', "my dogs.pdf"),
    ("Put the summary in out/report.pdf", "out/report.pdf"),
    ("Make me a pdf about dogs", "deliverable.pdf"),
])
def test_a_named_pdf_is_a_filename_not_the_sentence_around_it(task, expected):
    session = Session(session_id="s", task=Task(task_id="t", session_id="s", text=task))
    session.classification = Classification(
        task_type=TaskType.research, complexity=Complexity.standard, risk=Risk.none,
        produces_output=True, deliverable_formats=["pdf"])
    run_context._ensure_session_materialization_plan(session)
    assert session.required_files == [expected]


def test_a_filename_inside_an_attachment_is_not_an_output_to_write(tmp_path):
    svc = GangOf8Service(data_dir=tmp_path / "data")
    body = "The old team kept notes in secrets.py and budget.csv."
    upload = svc.save_upload("history.txt", base64.b64encode(body.encode()).decode())
    session = svc._open("Write summary.md about the attachment", "test", None,
                        attachments=[upload["id"]])
    assert best_of._intended_filenames(session) == ["summary.md", "history.txt"]


def test_a_long_attachment_says_where_it_was_cut_and_the_rest_can_be_read(tmp_path, monkeypatch):
    text = "start " + "x" * 70_000 + " THE-END"
    prompts = []

    def answers(reads):
        def lead(role, prompt):
            prompts.append(prompt)
            if reads and "Skill results" not in prompt:
                return "\n".join(f"SKILL: read_file {n}" for n in dict.fromkeys(
                    re.findall(r"attachment_up_\w+_part\d+\.txt", prompt)))
            return "Short note.\nROUND: DONE"
        return lead

    def run(where, reads):
        prompts.clear()
        svc, _ = _service(
            where, monkeypatch, alpha=answers(reads), gamma=lambda role, prompt: "ok",
            beta=lambda role, prompt: "ANSWER: It ends with a marker.\nCONFIDENCE: high")
        upload = svc.save_upload("notes.txt", base64.b64encode(text.encode()).decode())
        assert "first 20,000 of 70,014 characters" in upload["note"], "said at upload time"
        return svc.run("What does the attached file end with?", source="test",
                       attachments=[upload["id"]])

    session = run(tmp_path / "unread", reads=False)
    assert "CUT HERE: this is the first 20,000 of 70,014 characters" in prompts[0]
    assert session.final.confidence == "medium"
    assert any("notes.txt is long" in r and "2 of its 3 parts were not read" in r
               for r in session.final.risks_unresolved)

    session = run(tmp_path / "read", reads=True)
    assert any("THE-END" in p for p in prompts), "the whole file reached the model"
    assert not any("not read" in r for r in session.final.risks_unresolved)
    sandbox = Path(config.SANDBOX_ROOT) / session.session_id
    parts = "".join((sandbox / n).read_text(encoding="utf-8")
                    for n in session.attachments[0]["parts"])
    assert text[:20_000] + parts == text
