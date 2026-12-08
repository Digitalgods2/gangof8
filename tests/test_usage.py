"""Every model call is recorded with what the provider reported, including the ones
made outside a run: Enhance, routing and web search."""

import base64
import json
import sys
import types

import pytest

from gangof8 import config, usage, web
from gangof8.adapters import cli
from gangof8.adapters.cli import CliAdapter
from gangof8.jev import JevError, JevResult
from gangof8.models import Role
from gangof8.registry import AdapterResult, AgentError, AgentRegistry
from gangof8.service import GangOf8Service


def _reply(monkeypatch, out, err="", rc=0, last_message=None):
    def fake(self, cmd, prompt, timeout_s):
        if last_message is not None:
            path = cmd[cmd.index("--output-last-message") + 1]
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(last_message)
        return out, err, rc
    monkeypatch.setattr(CliAdapter, "_exec_raw", fake)


CLAUDE = {"result": "ok", "is_error": False, "total_cost_usd": 0.0123, "modelUsage": {"m": {}},
          "usage": {"input_tokens": 10, "cache_creation_input_tokens": 2000,
                    "cache_read_input_tokens": 1000, "output_tokens": 5}}
# captured from codex-cli 0.173.0
CODEX = ('{"type":"turn.started"}\n{"type":"turn.completed","usage":{"input_tokens":8465,'
         '"cached_input_tokens":2688,"output_tokens":5,"reasoning_output_tokens":0}}\n')
CODEX_FAILED = ('{"type":"error","message":"Reconnecting... 2/5"}\n'
                '{"type":"turn.failed","error":{"message":"You have hit your usage limit"}}\n')


def test_claude_usage_counts_cached_input_and_keeps_the_reported_price(monkeypatch):
    _reply(monkeypatch, json.dumps(CLAUDE))
    used = CliAdapter("claude").call(Role.lead, "q", 60).usage
    assert (used.input_tokens, used.output_tokens, used.cost_usd) == (3010, 5, 0.0123)
    assert not used.billed, "the CLI gives the list price even on a subscription"


def test_a_failed_claude_call_still_reports_what_it_used(monkeypatch):
    _reply(monkeypatch, json.dumps({**CLAUDE, "is_error": True, "result": "overloaded"}))
    with pytest.raises(AgentError) as failed:
        CliAdapter("claude").call(Role.lead, "q", 60)
    assert failed.value.usage.cost_usd == 0.0123


def test_codex_usage_and_errors_come_from_its_json_events(monkeypatch):
    _reply(monkeypatch, CODEX, last_message="ok")
    result = CliAdapter("codex").call(Role.lead, "q", 60)
    assert result.content == "ok"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (8465, 5)
    assert result.usage.cost_usd is None

    _reply(monkeypatch, CODEX_FAILED, err="noise", rc=1, last_message="")
    with pytest.raises(AgentError, match="hit your usage limit"):
        CliAdapter("codex").call(Role.lead, "q", 60)


def test_one_calls_usage_is_never_carried_into_the_next(monkeypatch):
    _reply(monkeypatch, json.dumps(CLAUDE))
    CliAdapter("claude").call(Role.lead, "q", 60)
    _reply(monkeypatch, json.dumps({"result": "ok", "is_error": False}))
    assert CliAdapter("claude").call(Role.lead, "q", 60).usage is None


def test_antigravity_usage_includes_thinking(monkeypatch, tmp_path):
    monkeypatch.setattr(cli.shutil, "which", lambda name: name)
    monkeypatch.setattr(cli, "agy_models", lambda: [])
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    _reply(monkeypatch, json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "response": "ok", "usage": {
            "input_tokens": 100, "output_tokens": 20, "thinking_tokens": 30,
            "cache_read_tokens": 400, "total_tokens": 550}}}))
    used = CliAdapter("gemini").call(Role.lead, "q", 60).usage
    assert (used.input_tokens, used.output_tokens) == (500, 50)


def test_a_seat_that_reports_nothing_is_estimated_from_prompt_and_answer():
    class Quiet:
        name = "quiet"

        def call(self, role, prompt, timeout_s, images=None):
            return AdapterResult(content="b" * 40)

    registry = AgentRegistry()
    registry.register(Quiet())
    result = registry.call("quiet", Role.lead, "a" * 4000)
    assert result.usage.estimated and result.usage.input_tokens == 1000
    assert result.tokens == 1010, "the prompt used to be left out"


class Seat:
    name = "alpha"

    def __init__(self, fail=False):
        self.fail = fail

    def call(self, role, prompt, timeout_s, images=None):
        used = usage.Usage(input_tokens=1000, output_tokens=200, cost_usd=0.02, billed=True)
        if self.fail:
            error = AgentError("cut off")
            error.usage = used
            raise error
        return AdapterResult(content="ANSWER: Blue light scatters most.\nCONFIDENCE: high",
                             usage=used)


def _service(tmp_path, **kwargs):
    svc = GangOf8Service(data_dir=tmp_path / "data", panel=[],
                         role_agents={Role.lead: "alpha", Role.summarizer: "alpha"})
    svc.registry.register(Seat(**kwargs))
    return svc


def test_enhance_is_recorded_and_names_its_model(tmp_path):
    svc = _service(tmp_path)
    assert svc.usage_overview()["enhance_seat"] == "alpha", "shown before the click"
    assert svc.enhance_prompt("make a site")["usage"]["cost_usd"] == 0.02
    today = svc.usage_overview()["today"]
    assert (today["calls"], today["billed_usd"]) == (1, 0.02)
    assert today["seats"][0]["kind"] == usage.ENHANCE


def test_a_run_shows_its_own_calls_and_survives_deletion_in_the_totals(tmp_path):
    svc = _service(tmp_path)
    svc.enhance_prompt("make a site")
    session = svc.run("Why is the sky blue?", source="test")
    stored = svc.get(session.session_id)
    spent = svc.run_usage(stored)
    assert spent["calls"] == session.agent_call_attempts, "Enhance is not part of the run"
    assert spent["input_tokens"] == 1000 * spent["calls"]
    svc.delete_session(session.session_id)
    assert svc.usage_overview()["today"]["calls"] == spent["calls"] + 1


def test_failed_calls_are_counted_with_their_cost(tmp_path):
    svc = _service(tmp_path, fail=True)
    with pytest.raises(AgentError):
        svc.enhance_prompt("make a site")
    today = svc.usage_overview()["today"]
    assert (today["calls"], today["failed"], today["billed_usd"]) == (1, 1, 0.02)


def test_routing_calls_are_recorded_even_when_they_fail(tmp_path, monkeypatch):
    svc = _service(tmp_path)
    monkeypatch.setattr(svc.secrets, "has", lambda name: True)

    class Jev:
        model = "jev-test"

        def evaluate(self, state, questions):
            if "break" in state["user_request"]:
                raise JevError("down")
            return JevResult(model="jev-test", answers={}, input_tokens=900, cost_usd=0.001)

    svc.jev = Jev()
    assert svc.usage_overview()["routing_model"] == "jev-test"
    svc.preview_task("Why is the sky blue?")
    svc.preview_task("Why does it break?")
    row = svc.usage_overview()["today"]["seats"][0]
    assert (row["seat"], row["kind"], row["calls"], row["failed"]) == ("JEV", "routing", 2, 1)


def test_web_search_is_recorded_for_the_run_that_asked(tmp_path, monkeypatch):
    class Client:
        def __init__(self, **_kw):
            self.models = self

        def generate_content(self, **_kw):
            counts = types.SimpleNamespace(prompt_token_count=40, candidates_token_count=60,
                                           thoughts_token_count=None)
            return types.SimpleNamespace(text="found", candidates=[], usage_metadata=counts)

    genai = types.ModuleType("google.genai")
    genai.Client = Client
    genai.types = types.SimpleNamespace(
        GenerateContentConfig=lambda **_kw: None, Tool=lambda **_kw: None, GoogleSearch=lambda: None)
    google = types.ModuleType("google")
    google.genai = genai
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setenv("GEMINI_API_KEY", "fake")
    with usage.for_run("s_1"):
        assert web.web_search("q", data_dir=tmp_path) == "found"
    spent = usage.summary(tmp_path, run_ids=["s_1"])
    assert (spent["calls"], spent["input_tokens"], spent["output_tokens"]) == (1, 40, 60)
    assert spent["seats"][0]["kind"] == usage.WEB_SEARCH and spent["calls_without_cost"] == 1
    assert usage.summary(tmp_path, run_ids=["s_2"])["calls"] == 0


@pytest.mark.parametrize("task, searches", [
    ("What are the main risks in this?", 0),
    ("Research current case law on the clause in this and cite sources.", 1),
])
def test_an_attachment_is_never_sent_to_a_search_engine(tmp_path, monkeypatch, task, searches):
    queries = []
    monkeypatch.setattr(config, "WEB_ENABLED", True)
    monkeypatch.setattr(web, "web_search", lambda q, data_dir=None: queries.append(q) or
                        "found\nSources:\n- ex: http://ex")
    svc = _service(tmp_path)
    upload = svc.save_upload("contract.txt", base64.b64encode(b"PRIVATE salary 90000").decode())
    svc.run(task, source="test", attachments=[upload["id"]])
    assert len(queries) == searches
    assert not any("PRIVATE" in q for q in queries)
