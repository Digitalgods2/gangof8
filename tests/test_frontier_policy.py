"""Frontier implementation ownership, recovery, and release-quality policy."""

from __future__ import annotations

import re

import pytest

from gangof8 import agent_calls, best_of, config, goals, rounds
from gangof8.artifacts import canonical_protocol_filename, parse_proposals
from gangof8.logstore import LogStore
from gangof8.models import (
    AcceptanceCriterion, Classification, Complexity, Council, CouncilMember, Contribution,
    GoalMilestone, ProposedAction, Risk, Role, Session, Task, TaskType,
    ReviewStatus,
)
from gangof8.service import GangOf8Service
from gangof8.workbench import OutcomeContract


def _code_session() -> Session:
    session = Session(
        session_id="s_frontier", task=Task(
            task_id="t_frontier", session_id="s_frontier",
            text="Build game.html; it must support keyboard controls and pause.",
        ),
    )
    session.classification = Classification(
        task_type=TaskType.code, complexity=Complexity.complex,
        risk=Risk.none, produces_output=True,
    )
    return session


def test_protocol_filenames_strip_all_outer_presentation_quotes():
    text = (
        "ARTIFACT: `'arcade_portal.html'`\n<!doctype html><html></html>\n"
        "EDIT: \"src/app.js\"\n<<<<<<< OLD\nold\n=======\nnew\n>>>>>>> NEW\n"
        "PROMOTE: ‘arcade_portal.html’\n"
    )
    actions = parse_proposals("s", text)
    assert [action.filename for action in actions] == [
        "arcade_portal.html", "src/app.js", "arcade_portal.html",
    ]
    assert canonical_protocol_filename("'assets/Benny\'s-theme.css'") == "assets/Benny's-theme.css"


def test_frontier_implementation_has_bounded_package_deadline():
    session = _code_session()
    session.cli_timeouts = {"claude": 30}
    assert agent_calls._effective_agent_timeout(
        session, "claude", config.FRONTIER_AUTHOR_TIMEOUT) == config.FRONTIER_AUTHOR_TIMEOUT
    assert config.FRONTIER_AUTHOR_TIMEOUT == 0
    assert config.PACKAGE_AUTHOR_DEADLINE == 2700
    assert config.FRONTIER_VERIFY_TIMEOUT == 0


def test_settings_timeout_never_caps_any_coding_stage():
    session = _code_session()
    session.cli_timeouts = {"claude": 320, "codex": 320, "gemini": 320}
    assert agent_calls._effective_agent_timeout(session, "claude", config.LEAD_TIMEOUT) == 0
    assert agent_calls._effective_agent_timeout(session, "codex", config.JUDGE_TIMEOUT) == 0
    assert agent_calls._effective_agent_timeout(session, "gemini", config.PANEL_AUTHOR_TIMEOUT) == 0
    assert agent_calls._effective_agent_timeout(session, "gemini", config.JUDGE_TIMEOUT) == 0


def test_substantial_build_auto_routes_but_small_fix_does_not():
    brief = (
        "Build a production-ready single-file game application. It must include "
        "responsive keyboard and touch controls, audio, persistence, tests, "
        "performance safeguards, accessibility, multiple integrated components, "
        "and a complete acceptance checklist. " * 6
    )
    assert goals.should_auto_route(brief)
    assert goals.should_auto_route(
        "Research heavily and create a searchable indexed PDF cookbook with "
        "100 recipes, citations, and a bibliography."
    )
    assert goals.should_auto_route(
        "research heavily and create a searchable indexed PDF with 100 of his "
        "most notable and popular recipes still used today"
    )
    assert not goals.should_auto_route("Fix the typo in README.md")
    assert not goals.should_auto_route(brief, has_attachments=True)


def test_normalizer_moves_claude_and_codex_onto_code_packages(tmp_path):
    service = GangOf8Service(data_dir=tmp_path / "data")
    service.panel = ["gemini", "claude", "codex"]
    service.role_agents[Role.code_generator] = "codex"
    packages = [
        # review.md is a released artifact too: two natural artifacts keep
        # this a legitimately multi-package plan under Phase 1 right-sizing.
        GoalMilestone(index=0, title="review", task_text="review", owner="claude",
                      required_files=["review.md"], release_files=["review.md"],
                      release_declared=True, contract_declared=True),
        GoalMilestone(index=1, title="engine", task_text="implement", owner="gemini",
                      required_files=["src/engine.js"], contract_declared=True),
        GoalMilestone(index=2, title="release", task_text="integrate", owner="gemini",
                      required_files=["index.html"], release_files=["index.html"],
                      release_declared=True, contract_declared=True),
    ]
    normalized, errors = service._normalize_work_packages(packages, "Build the application")
    assert not errors
    code_owners = {
        package.owner for package in normalized
        if any(name.endswith((".js", ".html")) for name in package.required_files)
    }
    assert {"claude", "codex"} <= code_owners
    assert normalized[2].owner == "codex", "configured coder owns final integration"


def test_configured_code_generator_owns_single_file_build(tmp_path):
    """Regression: a planner-authored Claude OWNER must not override Codex in
    Settings for the sole source package in a single-file build."""
    service = GangOf8Service(data_dir=tmp_path / "data")
    service.role_agents[Role.code_generator] = "codex"
    package = GoalMilestone(
        index=0, title="game", task_text="author the complete game",
        owner="claude", required_files=["ms-pacman.html"],
        release_files=["ms-pacman.html"], release_declared=True,
        contract_declared=True,
    )

    normalized, errors = service._normalize_work_packages(
        [package], "Build a complete single-file HTML arcade game",
        roster=["claude", "codex"],
    )

    assert not errors
    assert normalized[0].owner == "codex"


def test_default_build_roster_puts_configured_code_generator_first(
        tmp_path, monkeypatch):
    service = GangOf8Service(data_dir=tmp_path / "data")
    service.panel = ["claude", "codex", "gemini"]
    service.role_agents[Role.code_generator] = "codex"
    monkeypatch.setattr(config, "GOAL_FULL_ROSTER", False)

    assert service._default_build_roster() == ["codex", "claude", "gemini"]


def test_service_role_remap_does_not_mutate_backend_defaults(tmp_path):
    service = GangOf8Service(data_dir=tmp_path / "data")
    configured_default = config.ROLE_AGENTS_BY_BACKEND[
        service.backend
    ][Role.code_generator]

    service.role_agents[Role.code_generator] = "temporary-test-seat"

    assert config.ROLE_AGENTS_BY_BACKEND[
        service.backend
    ][Role.code_generator] == configured_default


def test_missing_frontier_candidate_is_a_hard_gate(tmp_path):
    session = _code_session()
    session.required_frontier_authors = ["claude", "codex"]
    session.proposed_actions.append(ProposedAction(
        session_id=session.session_id, kind="write_file", role=Role.panelist,
        filename="claude__game.html", content="<!doctype html><html></html>",
        args={"filename": "claude__game.html", "content": "<!doctype html><html></html>"},
    ))
    council = Council(members=[])
    with pytest.raises(agent_calls.QualityGateFailed, match="codex"):
        best_of._run_best_of_n(
            session, council, [], lambda *args: None, lambda *args: None,
            LogStore(tmp_path),
        )


def test_independent_frontier_gate_requires_every_acceptance_id(tmp_path):
    session = _code_session()
    session.required_frontier_authors = ["claude", "codex"]
    lead = CouncilMember(role=Role.lead, agent="gemini", active=True)
    claude = CouncilMember(role=Role.panelist, agent="claude", active=True)
    codex = CouncilMember(role=Role.panelist, agent="codex", active=True)
    council = Council(members=[lead, claude, codex])
    session.council = council

    def call(member, prompt, timeout_s=None):
        requirement_ids = re.findall(r"^R(\d+):", prompt, re.MULTILINE)
        body = "\n".join(
            f"CHECK R{number}: PASS - verified in source" for number in requirement_ids
        ) + "\nVERDICT: PASS"
        return Contribution(round=0, role=member.role, agent=member.agent, content=body)

    content, edits, verifier = best_of._independent_frontier_release_gate(
        session, council, "gemini", "game.html",
        "<!doctype html><html><body><script>let paused=false;</script></body></html>",
        call, LogStore(tmp_path),
    )
    assert content
    assert edits == 0
    assert verifier == "claude"
    assert session.quality_gate["verdict"] == "PASS"
    assert not session.quality_gate["missing_checks"]


def test_release_check_falls_back_when_winner_and_chair_are_the_frontier(tmp_path):
    """Live: a Council run's six reports were judged, codex won, claude chaired,
    and the run failed with "no independent frontier release engineer
    remained" while gemini, which had just judged them, was idle. Another seat
    that worked in the run is independent of both; a dropped seat is not."""
    session = _code_session()
    session.required_frontier_authors = ["claude", "codex"]
    session.frontier_author_seats = ["claude", "codex"]
    members = [
        CouncilMember(role=Role.lead, agent="codex", active=True),
        CouncilMember(role=Role.panelist, agent="deepseek", active=True),
        CouncilMember(role=Role.panelist, agent="gemini", active=True),
        CouncilMember(role=Role.summarizer, agent="claude", active=True),
    ]
    council = Council(members=members)
    session.council = council
    # deepseek was dropped (no contribution); gemini worked in this run.
    session.contributions.append(
        Contribution(round=0, role=Role.panelist, agent="gemini", content="report"))

    def call(member, prompt, timeout_s=None):
        ids = re.findall(r"^R(\d+):", prompt, re.MULTILINE)
        body = "\n".join(f"CHECK R{n}: PASS - verified" for n in ids) + "\nVERDICT: PASS"
        return Contribution(round=0, role=member.role, agent=member.agent, content=body)

    store = LogStore(tmp_path)
    _, _, verifier = best_of._independent_frontier_release_gate(
        session, council, "codex", "report.txt", "the report", call, store)
    assert verifier == "gemini"
    assert "release_verifier_fallback" in store.session_log_path(
        session.session_id).read_text(encoding="utf-8")


def test_frontier_verdict_without_checks_is_never_a_pass():
    verdict, checks, defects = rounds.parse_frontier_verdict("VERDICT: PASS")
    assert verdict == "FAIL"
    assert checks == []
    assert defects == []


def test_markdown_wrapped_pass_is_a_valid_semantic_review():
    """Regression: the verified PDF was discarded because closing Markdown
    emphasis after PASS made a successful reviewer response unparsable."""
    criteria = [AcceptanceCriterion(criterion_id="R1", text="searchable title")]
    report = rounds.parse_frontier_review(
        "**CHECK R1: PASS** - title found in extracted text\n**VERDICT: PASS**",
        criteria,
        checkpoint_id="cp_good",
        reviewer="claude",
    )

    assert report.status == ReviewStatus.passed
    assert report.checkpoint_id == "cp_good"
    assert report.criteria[0].detail == "title found in extracted text"


def test_labelled_advisory_defects_under_pass_do_not_block_release():
    """Regression: a live reviewer passed every check, ended 'VERDICT: PASS' and
    listed two defects it labelled NON-BLOCKING and COSMETIC. Every DEFECT was
    parsed as blocking, which failed a verified 113-page PDF."""
    criteria = [AcceptanceCriterion(criterion_id="R1", text="searchable")]
    advisory = rounds.parse_frontier_review(
        "CHECK R1: PASS - text layer present\n"
        "DEFECT: NON-BLOCKING - could not open the outline dictionary\n"
        "DEFECT: COSMETIC - placeholder CreationDate\n"
        "VERDICT: PASS",
        criteria,
    )
    assert advisory.status == ReviewStatus.nonblocking
    assert not any(item["blocks_release"] for item in advisory.defects)

    blocking = rounds.parse_frontier_review(
        "CHECK R1: PASS - text layer present\n"
        "DEFECT: BLOCKING - xref table is corrupt\n"
        "VERDICT: PASS",
        criteria,
    )
    assert blocking.status == ReviewStatus.blocking_fail

    failed = rounds.parse_frontier_review(
        "CHECK R1: FAIL - no text layer\nDEFECT: pages are images\nVERDICT: FAIL",
        criteria,
    )
    assert failed.status == ReviewStatus.blocking_fail


def test_compile_a_counted_pdf_auto_routes_but_small_asks_do_not():
    """'compile' + a named PDF + a quantity is a build; neither a verb nor a
    format alone is. The operator's Escoffier brief used 'compile a ... PDF'."""
    assert goals.should_auto_route(
        "research heavily the works of Auguste Escoffier and compile a searchable, "
        "indexed PDF of 100 of his most notable and popular recipes"
    )
    assert not goals.should_auto_route("compile a short list of three facts about Paris")
    assert not goals.should_auto_route("generate a haiku")


@pytest.mark.parametrize("ask", [
    "Summarize this email for me and tell me what I need to answer.\n\n{}",
    "Write a reply to this email:\n\n{}",
    "What should I answer?\n\n{}",
    "{}\n\nPlease translate this into French.",
])
def test_a_long_pasted_email_takes_the_lean_route(tmp_path, ask):
    """GO8-068: the words of the email, and its length, started a build team."""
    email = (
        "Hi Sam,\nThe new web supplier will create the first file for the project on "
        "Monday, and legal want to write to the customers about the service agreement. "
        "We run multiple tests of the API integration in March.\n\n" * 9 + "Alex"
    )
    service = GangOf8Service(data_dir=tmp_path, panel=["claude", "codex", "gemini"])
    assert service.preview_task(ask.format(email))["routing_decision"]["selected_route"] == "focused"


def test_read_only_portfolio_report_does_not_auto_route_as_build():
    brief = (
        "Recursively scan every subfolder and evaluate each app. Give its "
        "purpose, completeness, market, and exact run instructions. Do not "
        "modify, run, or install anything. Write App_Evaluation_Report.txt. "
    ) * 12
    assert not goals.should_auto_route(brief)


def test_jev_negative_build_signals_can_veto_auto_build_team(tmp_path, monkeypatch):
    service = GangOf8Service(
        data_dir=tmp_path / "data", panel=["claude", "codex"]
    )
    text = (
        "Create a comprehensive report.txt describing the available portfolio "
        "and its commercial context. " * 40
    )
    monkeypatch.setattr(service, "_jev_routing_review", lambda *a, **kw: {
        "status": "ok", "model": "typesafe/jev-test",
        "task_type": "research", "task_type_confidence": 0.51,
        "task_type_probabilities": {"research": 0.59, "content": 0.41},
        "output_required": 0.98, "parallel_perspectives": 0.45,
        "decomposable_build": 0.31, "competing_candidates": 0.33,
        "substantial_build": 0.40, "genuine_ambiguity": 0.1,
        "elevated_risk": 0.08, "shadow_mode": False,
    })
    decision = service._routing_decision(
        text,
        OutcomeContract(outcome=text, deliverables=["report.txt"]),
        "auto",
        has_attachments=False,
    )
    assert decision["selected_route"] != "build_team"
    build = next(
        item for item in decision["candidates"]
        if item["route"] == "build_team"
    )
    assert build["eligible"] is False


def test_explicit_portfolio_units_override_jev_negative_decomposition(tmp_path, monkeypatch):
    service = GangOf8Service(
        data_dir=tmp_path / "data", panel=["claude", "codex"]
    )
    text = (
        "Recursively scan every subfolder. Evaluate each top-level app and "
        "write App_Evaluation_Report.txt. Do not modify, run, or install it."
    )
    monkeypatch.setattr(service, "_jev_routing_review", lambda *a, **kw: {
        "status": "ok", "model": "typesafe/jev-test",
        "task_type": "research", "task_type_confidence": 0.51,
        "task_type_probabilities": {"research": 0.59, "content": 0.41},
        "output_required": 0.98, "parallel_perspectives": 0.45,
        "decomposable_build": 0.31, "competing_candidates": 0.33,
        "substantial_build": 0.40, "genuine_ambiguity": 0.1,
        "elevated_risk": 0.08, "shadow_mode": False,
    })
    decision = service._routing_decision(
        text,
        OutcomeContract(
            outcome=text, deliverables=["App_Evaluation_Report.txt"]
        ),
        "auto",
        has_attachments=False,
    )
    assert decision["task_type"] == "research"
    assert decision["selected_route"] == "build_team"


def test_release_review_excludes_delivery_and_response_only_criteria():
    session = _code_session()
    session.criteria = [
        AcceptanceCriterion(criterion_id="R1", text="Ground every claim in source files."),
        AcceptanceCriterion(
            criterion_id="R2",
            text=("Deliverable: Write report.txt in C:\\Users\\me\\Desktop "
                  "so the user can read it."),
        ),
        AcceptanceCriterion(
            criterion_id="R3", text="Include a ranked executive summary."
        ),
        AcceptanceCriterion(
            criterion_id="R4",
            text="Once written, reply with its full path and ranked summary.",
        ),
    ]
    assert [(item.criterion_id, item.gate) for item in
            rounds.canonical_acceptance_criteria(session)] == [
        ("R1", "semantic"), ("R2", "delivery"),
        ("R3", "semantic"), ("R4", "response"),
    ]
    assert [item.criterion_id for item in
            rounds.frontier_acceptance_criteria(session)] == ["R1", "R3"]
