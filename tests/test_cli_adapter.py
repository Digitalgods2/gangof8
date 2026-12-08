"""Direct local-CLI agent adapter (the `cli` backend).

Subprocess is stubbed so no real CLI runs: we verify claude JSON parsing, error
handling, and that the `cli` backend wires CliAdapters into the registry. This
is the path that lets Gang of 8 generate real file content itself instead of
descriptions.
"""

import json
from pathlib import Path

import pytest

from gangof8.adapters import cli as cli_mod
from gangof8.adapters.cli import CliAdapter
from gangof8.models import Role
from gangof8.registry import AgentError
from gangof8.service import GangOf8Service


def test_claude_model_id_normalizes_openrouter_dotted_slug():
    # OpenRouter's public catalog offers claude-opus-4.8 (dots); the claude CLI
    # needs claude-opus-4-8 (dashes). A dotted pin must be corrected so the seat
    # runs instead of dropping every round with "model may not exist".
    assert CliAdapter("claude", model="claude-opus-4.8")._claude_model_id() == "claude-opus-4-8"
    assert CliAdapter("claude", model="claude-opus-4.6")._claude_model_id() == "claude-opus-4-6"
    # already-correct and empty ids pass through unchanged
    assert CliAdapter("claude", model="claude-sonnet-5")._claude_model_id() == "claude-sonnet-5"
    assert CliAdapter("claude", model=None)._claude_model_id() is None


def test_auth_status_uses_non_generative_claude_and_codex_commands(stub_run):
    stub_run(_Proc(stdout=json.dumps({"loggedIn": True})))
    assert CliAdapter("claude").auth_status() == (True, "logged in")

    stub_run(_Proc(returncode=1, stdout="Not logged in"))
    available, detail = CliAdapter("codex").auth_status()
    assert available is False and "Not logged in" in detail

    assert CliAdapter("gemini").auth_status()[0] is None


class _Proc:
    """Fake subprocess.Popen — _exec now uses Popen().communicate()."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self._stdout, self._stderr = returncode, stdout, stderr
        self._calls = None

    def communicate(self, input=None, timeout=None):
        if self._calls is not None:
            self._calls["input"] = input
        return self._stdout, self._stderr

    def kill(self):
        if self._calls is not None:
            self._calls["killed"] = True


@pytest.fixture()
def stub_run(monkeypatch):
    calls = {}

    def _set(proc):
        proc._calls = calls

        def fake_popen(cmd, **kwargs):
            calls["cmd"] = cmd
            calls["cwd"] = kwargs.get("cwd")
            return proc
        monkeypatch.setattr(cli_mod.subprocess, "Popen", fake_popen)
        # resolve any CLI name to a fake path so tests don't need a real install
        monkeypatch.setattr(cli_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
        return calls

    return _set


def _hide_agy(monkeypatch):
    """Pin a gemini test to the machine without the Antigravity CLI, so it
    neither depends on nor reaches a real install."""
    real = cli_mod.shutil.which
    monkeypatch.setattr(
        cli_mod.shutil, "which",
        lambda name: None if name == "agy" else real(name))


def test_claude_returns_result_field(stub_run):
    calls = stub_run(_Proc(stdout=json.dumps({"subtype": "success", "is_error": False,
                                              "result": "from fastapi import FastAPI\n"})))
    out = CliAdapter("claude").call(Role.implementer, "make main.py", timeout_s=60)
    assert out.content == "from fastapi import FastAPI"
    assert calls["cmd"][0].endswith("claude")  # resolved via PATH
    assert calls["cmd"][1] == "-p"
    assert "--tools" in calls["cmd"]  # tools disabled — no side effects
    assert calls["input"] == "make main.py"  # prompt goes on stdin


def test_pinned_model_is_passed_and_reported(stub_run):
    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "hi"})))
    out = CliAdapter("claude", model="claude-opus-4-8").call(Role.lead, "q", timeout_s=60)
    cmd = calls["cmd"]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-4-8", "pin reaches the CLI"
    assert out.model == "claude-opus-4-8", "the result is attributable to the pinned model"


def test_role_model_pin_beats_seat_pin_for_that_role_only(stub_run):
    """Per-role model pins: role pin › seat pin › CLI default. Pinning
    code_generator to opus must not change what the same seat runs as lead —
    and the shared adapter instance must not be mutated by the override."""
    adapter = CliAdapter("claude", model="claude-sonnet-5",
                         role_models={"code_generator": "claude-opus-4-8"})
    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "hi"})))
    out = adapter.call(Role.code_generator, "write it", timeout_s=60)
    cmd = calls["cmd"]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-4-8", "role pin reaches the CLI"
    assert out.model == "claude-opus-4-8", "attribution names the role-pinned model"
    assert adapter.model == "claude-sonnet-5", "shared adapter not mutated (thread safety)"
    # the SAME adapter as lead still runs the seat pin
    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "hi"})))
    out = adapter.call(Role.lead, "synthesize", timeout_s=60)
    cmd = calls["cmd"]
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5"
    assert out.model == "claude-sonnet-5"


def test_error_detail_shows_the_tail_not_the_banner(stub_run):
    """CLIs print banners first and the real error LAST — codex's banner alone
    exceeds the cap, so head-truncation hid every actual error. The AgentError
    detail must carry the END of the output."""
    banner = "OpenAI Codex v0.142.5 -------- workdir: sandbox " * 20
    stub_run(_Proc(returncode=1, stdout="", stderr=banner + "ERROR: the real cause"))
    with pytest.raises(AgentError) as e:
        CliAdapter("codex").call(Role.code_generator, "q", timeout_s=60)
    assert "ERROR: the real cause" in str(e.value)


def test_unpinned_claude_reports_the_model_the_cli_ran(stub_run):
    stub_run(_Proc(stdout=json.dumps({
        "is_error": False, "result": "hi",
        "modelUsage": {"claude-sonnet-5": {"inputTokens": 10}},
    })))
    out = CliAdapter("claude").call(Role.lead, "q", timeout_s=60)
    assert out.model == "claude-sonnet-5", "modelUsage names what actually ran"


def test_unpinned_claude_without_usage_reports_no_model(stub_run):
    stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "hi"})))
    out = CliAdapter("claude").call(Role.lead, "q", timeout_s=60)
    assert out.model is None


def test_stored_gemini_key_routes_the_sdk_path_without_env(monkeypatch):
    """A key pasted in Settings (no env var anywhere) must still unlock the
    gemini SDK path — env vars are not the only way in."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    _hide_agy(monkeypatch)
    seen = {}

    def fake_sdk(self, prompt, images, api_key=None, model=None):
        seen["key"] = api_key
        return "sdk answer"

    monkeypatch.setattr(CliAdapter, "_run_gemini_sdk", fake_sdk)
    adapter = CliAdapter("gemini", api_key_getter=lambda: "stored-key-1")
    out = adapter.call(Role.researcher, "q", timeout_s=60)
    assert out.content == "sdk answer"
    assert seen["key"] == "stored-key-1", "the stored key reaches the SDK client"
    assert out.model == "gemini-2.5-flash (API key)", "paid route and model are named"


def test_no_gemini_key_anywhere_falls_back_to_the_cli(stub_run, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    calls = stub_run(_Proc(stdout="cli answer"))
    _hide_agy(monkeypatch)
    out = CliAdapter("gemini").call(Role.researcher, "q", timeout_s=60)
    assert out.content == "cli answer"
    assert calls["cmd"][0].endswith("gemini"), "went through the CLI, not the SDK"


def test_cli_subprocess_runs_from_a_neutral_cwd(stub_run):
    """The agent CLI must never inherit the server's cwd (the repo): a model
    with latent tool instincts would perceive — and could ungovernedly read —
    whatever folder the server runs in. It runs from a fresh empty dir under
    the neutral root, and an empty one is removed when the call ends."""
    from gangof8 import config

    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "ok"})))
    CliAdapter("claude").call(Role.lead, "hello", timeout_s=60)
    cwd = Path(calls["cwd"])
    assert cwd.parent == config.SANDBOX_ROOT / "cli-neutral"
    assert cwd != config.SANDBOX_ROOT / "cli-neutral", "not the shared root"
    assert Path.cwd() != cwd, "must not be the server's own cwd"
    assert not cwd.exists(), "an empty call dir is cleaned up"


def test_each_cli_call_gets_its_own_directory(stub_run):
    """REGRESSION: every call used to share one persistent 'cli-neutral' dir,
    so one session's agent could read what another session's agent had left
    behind (live: 36 accumulated files, including an unrelated task's
    index.html and a whole manuscript/ tree)."""
    seen = []
    for _ in range(2):
        calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "ok"})))
        CliAdapter("claude").call(Role.lead, "hello", timeout_s=60)
        seen.append(calls["cwd"])
    assert seen[0] != seen[1]


def test_files_a_cli_writes_itself_are_quarantined_and_reported(stub_run, monkeypatch):
    """REGRESSION: the CLIs write into their cwd despite the no-side-effect
    flags (codex's --sandbox read-only is unenforced on Windows). Such a file
    never passed the executor or the approval kernel, so it must not stay in
    the shared root, and the run must not be able to present it as delivered
    output. Live: a 'succeeded' answer linked a 431KB PDF that no proposed
    action had ever produced."""
    from gangof8 import cancellation, config
    from gangof8.adapters import cli as cli_mod

    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "ok"})))

    real_popen = cli_mod.subprocess.Popen

    def writing_popen(*args, **kwargs):
        # the "agent" writes a file into its working directory, as codex did
        Path(kwargs["cwd"], "output").mkdir(parents=True, exist_ok=True)
        Path(kwargs["cwd"], "output", "sneaky.pdf").write_bytes(b"%PDF-1.4 ...")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(cli_mod.subprocess, "Popen", writing_popen)
    monkeypatch.setattr(cancellation, "current_session", lambda: "s_test")

    result = CliAdapter("claude").call(Role.lead, "hello", timeout_s=60)

    assert result.ungoverned_writes == [str(Path("output/sneaky.pdf"))]
    assert not Path(calls["cwd"]).exists(), "moved out of the neutral root"
    quarantine = config.SANDBOX_ROOT / "s_test" / "_ungoverned"
    survivors = [f for f in quarantine.rglob("sneaky.pdf")]
    assert survivors, "quarantined into the session sandbox, never deleted"
    assert survivors[0].read_bytes() == b"%PDF-1.4 ..."


def test_claude_is_error_raises(stub_run):
    stub_run(_Proc(stdout=json.dumps({"is_error": True, "result": "rate limited"})))
    with pytest.raises(AgentError, match="claude CLI error"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_claude_empty_result_raises(stub_run):
    stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": ""})))
    with pytest.raises(AgentError, match="empty output"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_nonzero_exit_raises(stub_run):
    stub_run(_Proc(returncode=1, stdout="", stderr="boom"))
    with pytest.raises(AgentError, match="exited 1"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_non_json_raises(stub_run):
    stub_run(_Proc(stdout="not json"))
    with pytest.raises(AgentError, match="non-JSON"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_claude_vision_sends_image_content_block(stub_run, tmp_path):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG fake")
    stream_out = "\n".join([
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "VISIONTEST"}]}}),
        json.dumps({"type": "result", "is_error": False, "result": "VISIONTEST"}),
    ])
    calls = stub_run(_Proc(stdout=stream_out))
    out = CliAdapter("claude").call(
        Role.researcher, "read the text", timeout_s=60,
        images=[{"path": str(img), "media_type": "image/png"}],
    )
    assert out.content == "VISIONTEST"
    # vision uses the stream-json input/output path
    assert "stream-json" in calls["cmd"]
    assert "--input-format" in calls["cmd"]
    # the image is sent as a base64 content block in the message on stdin
    msg = json.loads(calls["input"])
    blocks = msg["message"]["content"]
    assert any(b.get("type") == "image" for b in blocks)
    assert any(b.get("type") == "text" for b in blocks)


@pytest.mark.parametrize("with_image", [False, True])
def test_claude_seat_never_loads_the_users_own_setup(stub_run, tmp_path, with_image):
    """``--tools ""`` only removes built-in tools. Without safe mode the seat
    also loads the user's hooks, skills and connectors (mail included)."""
    images = None
    if with_image:
        img = tmp_path / "pic.png"
        img.write_bytes(b"\x89PNG fake")
        images = [{"path": str(img), "media_type": "image/png"}]
    calls = stub_run(_Proc(stdout=json.dumps(
        {"type": "result", "is_error": False, "result": "ok"})))
    CliAdapter("claude").call(Role.researcher, "x", timeout_s=30, images=images)
    assert ("stream-json" in calls["cmd"]) is with_image
    assert "--safe-mode" in calls["cmd"]
    assert "--no-session-persistence" in calls["cmd"]


def test_codex_vision_attaches_image_flag(monkeypatch, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG fake")
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        # codex writes its final message to the --output-last-message path
        outfile = cmd[cmd.index("--output-last-message") + 1]
        Path(outfile).write_text("CODE-READ", encoding="utf-8")
        return _Proc(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cli_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli_mod.shutil, "which", lambda n: f"/usr/bin/{n}")
    out = CliAdapter("codex").call(
        Role.critic, "read it", timeout_s=60,
        images=[{"path": str(img), "media_type": "image/png"}],
    )
    assert out.content == "CODE-READ"
    assert any(a == f"--image={img}" for a in captured["cmd"])


@pytest.mark.parametrize("role, on_folder, sandbox", [
    (Role.critic, False, "read-only"),
    (Role.critic, True, "read-only"),
    (Role.implementer, True, "workspace-write"),
])
def test_codex_seat_never_loads_the_users_own_setup(
        monkeypatch, tmp_path, role, on_folder, sandbox):
    """A live "read-only" seat wrote outside its sandbox: the user's config let
    an automatic reviewer approve the escalation. The seat was also offered the
    user's ChatGPT connectors, which --ignore-user-config alone leaves on."""
    (tmp_path / "config.toml").write_text(
        'model = "gpt-home"\nmodel_reasoning_effort = "medium"\n'
        'approval_policy = "on-failure"\napprovals_reviewer = "auto_review"\n'
        '[windows]\nsandbox = "elevated"\n'
        '[mcp_servers.mail]\ncommand = "mail-server"\n', encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text("ok", encoding="utf-8")
        return _Proc(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cli_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli_mod.shutil, "which", lambda n: f"/usr/bin/{n}")
    folder = tmp_path / "package"
    folder.mkdir()
    CliAdapter("codex", model="gpt-pinned").call(
        role, "x", timeout_s=30, cwd=str(folder) if on_folder else None)

    cmd = captured["cmd"]
    disabled = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"}
    settings = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-c"}
    assert {"--ignore-user-config", "--ignore-rules", "--ephemeral"} <= set(cmd)
    assert {"apps", "plugins", "hooks"} <= disabled
    assert {"approval_policy=never", "agents.enabled=false"} <= settings
    assert cmd[cmd.index("--sandbox") + 1] == sandbox
    # Only a seat given a folder to work on has any use for a shell.
    assert ("shell_tool" in disabled) is not on_folder
    # What the seat still needs from the user's config, and nothing more.
    assert {"model_reasoning_effort=medium", "windows.sandbox=elevated"} <= settings
    assert cmd[cmd.index("-m") + 1] == "gpt-pinned"
    assert not any("mail" in arg or "auto_review" in arg for arg in cmd)


def test_claude_without_images_uses_plain_json(stub_run):
    calls = stub_run(_Proc(stdout=json.dumps({"is_error": False, "result": "hi"})))
    CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)  # no images
    assert "stream-json" not in calls["cmd"]


def test_gemini_vision_uses_genai_sdk(monkeypatch, tmp_path):
    img = tmp_path / "p.png"
    img.write_bytes(b"\x89PNG fake")
    monkeypatch.setenv("GEMINI_API_KEY", "testkey")
    from google import genai as genai_mod

    captured = {}

    class FakeResp:
        text = "SDK-VISION"

    class FakeModels:
        def generate_content(self, model, contents):
            captured["model"] = model
            captured["contents"] = contents
            return FakeResp()

    class FakeClient:
        def __init__(self, *a, **k):
            self.models = FakeModels()

    monkeypatch.setattr(genai_mod, "Client", FakeClient)
    out = CliAdapter("gemini").call(
        Role.researcher, "read it", timeout_s=60,
        images=[{"path": str(img), "media_type": "image/png"}],
    )
    assert out.content == "SDK-VISION"
    assert captured["model"] == "gemini-2.5-flash"
    assert len(captured["contents"]) == 2          # one image Part + the prompt
    assert captured["contents"][-1] == "read it"   # prompt is the last content


def test_gemini_text_without_key_falls_back_to_cli(stub_run, monkeypatch):
    # no API key → gemini text uses the CLI
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    calls = stub_run(_Proc(stdout="cli answer"))
    _hide_agy(monkeypatch)
    out = CliAdapter("gemini").call(Role.researcher, "x", timeout_s=30)  # no images
    assert out.content == "cli answer"
    assert calls["cmd"][0].endswith("gemini")
    assert "-p" in calls["cmd"]


def test_gemini_text_uses_sdk_when_key_present(monkeypatch):
    # with a key, gemini text goes through the SDK (NOT the flaky CLI) — no
    # subprocess, no command-line-length limit, no headless hang.
    monkeypatch.setenv("GEMINI_API_KEY", "testkey")
    _hide_agy(monkeypatch)
    from google import genai as genai_mod

    captured = {}

    class FakeResp:
        text = "SDK-TEXT"

    class FakeModels:
        def generate_content(self, model, contents):
            captured["contents"] = contents
            return FakeResp()

    class FakeClient:
        def __init__(self, *a, **k):
            self.models = FakeModels()

    monkeypatch.setattr(genai_mod, "Client", FakeClient)
    # Popen must NOT be called — if it is, the test fails loudly
    monkeypatch.setattr(cli_mod.subprocess, "Popen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("CLI used despite key")))
    out = CliAdapter("gemini").call(Role.researcher, "summarize this", timeout_s=30)
    assert out.content == "SDK-TEXT"
    assert captured["contents"] == ["summarize this"]  # text-only: just the prompt


def test_unknown_agent_raises():
    with pytest.raises(AgentError, match="unknown CLI agent"):
        CliAdapter("llama").call(Role.researcher, "x", timeout_s=30)


def test_killed_subprocess_surfaces_as_cancellation(stub_run):
    """When a cancel kills the CLI process, _exec raises SessionCancelled (not a
    generic AgentError), so the loop treats it as a cancel, not a seat failure."""
    from gangof8 import cancellation
    from gangof8.cancellation import SessionCancelled

    cancellation.set_current_session("s_test")
    cancellation.request("s_test")  # simulate the cancel having fired
    try:
        # process returns nonzero (as a killed process would)
        stub_run(_Proc(returncode=1, stdout="", stderr=""))
        with pytest.raises(SessionCancelled):
            CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)
    finally:
        cancellation.clear("s_test")
        cancellation.set_current_session(None)


def test_cli_backend_registers_cli_adapters(tmp_path):
    svc = GangOf8Service(data_dir=tmp_path, backend="cli")
    assert svc.backend == "cli"
    assert "claude" in svc.registry.names()
    # the registered adapter is a CliAdapter, not the mock one
    assert isinstance(svc.registry._adapters["claude"], CliAdapter)


# --- resilience: claude can exit non-zero with a valid result or a real error ---


def test_claude_recovers_valid_result_on_nonzero_exit(stub_run):
    """The claude CLI can exit non-zero AFTER emitting a valid result (a
    post-generation hiccup). Use the result instead of failing the whole seat."""
    stub_run(_Proc(returncode=1, stdout=json.dumps({
        "is_error": False, "result": "<!DOCTYPE html><html></html>",
        "modelUsage": {"claude-sonnet-5": {}}})))
    out = CliAdapter("claude").call(Role.lead, "build it", timeout_s=60)
    assert out.content == "<!DOCTYPE html><html></html>"
    assert out.model == "claude-sonnet-5"


def test_claude_nonzero_with_json_error_surfaces_the_message(stub_run):
    stub_run(_Proc(returncode=1, stdout=json.dumps(
        {"is_error": True, "result": "usage limit reached"})))
    with pytest.raises(AgentError, match="usage limit reached"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_claude_nonzero_nonjson_surfaces_stdout_not_blank(stub_run):
    """The real error lives on stdout; an empty stderr must not hide it behind a
    blank 'exited 1:' — the bug that made claude failures undiagnosable."""
    stub_run(_Proc(returncode=1, stdout="Error: model overloaded", stderr=""))
    with pytest.raises(AgentError, match="exited 1.*overloaded"):
        CliAdapter("claude").call(Role.researcher, "x", timeout_s=30)


def test_exec_error_detail_falls_back_to_stdout(stub_run):
    stub_run(_Proc(returncode=2, stdout="real detail on stdout", stderr=""))
    with pytest.raises(AgentError, match="exited 2: real detail on stdout"):
        CliAdapter("codex")._exec(["codex"], "p", 30)


def _agy_stream(*events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def _agy_result(response, status="SUCCESS", error=""):
    return {"event": "result", "result": {
        "status": status, "response": response, "error": error}}


def test_gemini_runs_on_antigravity_first_with_every_tool_denied(stub_run, monkeypatch):
    """Google retired the gemini CLI for personal accounts; the seat runs on
    the Antigravity CLI (the user's subscription) ahead of the paid API key.
    The prompt goes on stdin, and the folder carrying the deny-all tool hook
    is part of the workspace, because agy cannot switch its tools off."""
    monkeypatch.setenv("GEMINI_API_KEY", "testkey")
    monkeypatch.setattr(CliAdapter, "_run_gemini_sdk", lambda *a, **k: (
        _ for _ in ()).throw(AssertionError("paid API used while agy works")))
    calls = stub_run(_Proc(stdout=_agy_stream(
        {"event": "init"},
        {"event": "step_update", "step_update": {
            "step_type": "tool", "tool_name": "search_web", "state": "ERROR"}},
        _agy_result("PONG\n"))))
    out = CliAdapter("gemini").call(Role.critic, "long prompt " * 5000, timeout_s=60)
    assert out.content == "PONG"
    assert out.model == "Antigravity default"
    cmd = calls["cmd"]
    assert cmd[0].endswith("agy") and cmd[-1] == "-p="
    assert "long prompt" not in " ".join(cmd), "the prompt never goes on argv"
    assert json.loads(calls["input"])["message"]["content"].startswith("long prompt")
    guard = Path(cmd[cmd.index("--add-dir") + 1])
    hooks = json.loads((guard / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    assert hooks["gangof8-no-tools"]["PreToolUse"][0]["matcher"] == "*"


def test_gemini_tool_that_ran_discards_the_reply_and_falls_back(stub_run, monkeypatch):
    """A tool step that COMPLETES means the deny hook did not load: the reply
    is not trusted, and the call falls back to the API key, labelled so."""
    monkeypatch.setenv("GEMINI_API_KEY", "testkey")
    monkeypatch.setattr(CliAdapter, "_run_gemini_sdk",
                        lambda self, prompt, images, key, model=None: "sdk answer")
    monkeypatch.setattr(cli_mod, "agy_models", lambda *a, **k: ["gemini-3.1-pro-high"])
    stub_run(_Proc(stdout=_agy_stream(
        {"event": "step_update", "step_update": {
            "step_type": "tool", "tool_name": "run_command", "state": "DONE"}},
        _agy_result("did it with tools"))))
    out = CliAdapter("gemini", model="gemini-3.1-pro-high").call(
        Role.critic, "q", timeout_s=60)
    assert out.content == "sdk answer"
    assert out.model == "gemini-3.1-pro (API key fallback)"


def test_gemini_antigravity_failure_without_a_key_is_an_error(stub_run, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    stub_run(_Proc(returncode=1, stdout=_agy_stream(
        _agy_result("", status="ERROR", error="quota exhausted"))))
    with pytest.raises(AgentError, match="quota exhausted"):
        CliAdapter("gemini").call(Role.critic, "q", timeout_s=60)


def test_gemini_pin_reaches_antigravity_only_when_it_lists_it(stub_run, monkeypatch):
    monkeypatch.setattr(cli_mod, "agy_models", lambda *a, **k: ["gemini-3.1-pro-high"])
    calls = stub_run(_Proc(stdout=_agy_stream(_agy_result("ok"))))
    out = CliAdapter("gemini", model="gemini-3.1-pro-high").call(
        Role.critic, "q", timeout_s=60)
    assert calls["cmd"][calls["cmd"].index("--model") + 1] == "gemini-3.1-pro-high"
    assert out.model == "gemini-3.1-pro-high (Antigravity)"
    # An API-style pin agy would refuse runs on agy's default instead.
    calls = stub_run(_Proc(stdout=_agy_stream(_agy_result("ok"))))
    CliAdapter("gemini", model="gemini-3.5-flash").call(Role.critic, "q", timeout_s=60)
    assert "--model" not in calls["cmd"]
