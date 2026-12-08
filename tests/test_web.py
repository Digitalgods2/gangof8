"""Council web access: web_search (Gemini grounding) + web_fetch (URL → text),
governed as no-approval 'web' skills usable mid-deliberation. SSRF-guarded.
"""

import http.server
import socket
import threading
import urllib.request

import pytest

from gangof8 import config, web


@pytest.fixture(autouse=True)
def _web_on(monkeypatch):
    monkeypatch.setattr(config, "WEB_ENABLED", True)
from gangof8.executor import ExecutionError, execute
from gangof8.governance import Governance
from gangof8.logstore import LogStore
from gangof8.models import ProposedAction, Role
from gangof8.sessions import SessionManager
from gangof8.skills import get_skill


@pytest.fixture()
def session(tmp_path):
    return SessionManager(LogStore(tmp_path)).create("web task", source="test")


# --- registry metadata --------------------------------------------------------


def test_web_skill_metadata():
    for name, arg in (("web_search", "query"), ("web_fetch", "url")):
        s = get_skill(name)
        assert s.category == "web"
        assert s.requires_approval is False
        assert s.inputs == [arg]
        assert Role.researcher in s.allowed_roles


# --- SSRF guard ---------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "http://localhost/x", "http://127.0.0.1/x", "https://127.0.0.1:8790/secret",
    "http://10.0.0.5/", "http://192.168.1.1/", "http://169.254.1.1/",
    "http://127%2e0%2e0%2e1/", "http://100.64.0.1/",  # encoded; shared (VPN) range
    "file:///etc/passwd", "ftp://example.com/x",
])
def test_web_fetch_refuses_internal_and_non_http(bad):
    with pytest.raises(web.WebError):
        web._guard_url(bad)


def test_web_fetch_skill_blocks_localhost(session, tmp_path):
    action = ProposedAction(
        session_id=session.session_id, kind="web_fetch", role=Role.researcher,
        args={"url": "http://127.0.0.1:8790/sessions"},
    )
    with pytest.raises(ExecutionError):
        execute(session, action, tmp_path)


# --- handlers call the web module (network stubbed) ---------------------------


def test_web_search_handler_returns_grounded_answer(session, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "web_search", lambda q, data_dir=None: f"ANSWER about {q}\nSources:\n- ex: http://ex")
    action = ProposedAction(
        session_id=session.session_id, kind="web_search", role=Role.researcher,
        args={"query": "latest Go version"},
    )
    out = execute(session, action, tmp_path)
    assert "ANSWER about latest Go version" in out and "Sources:" in out


def test_web_fetch_handler_returns_text(session, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "web_fetch", lambda u: f"text of {u}")
    action = ProposedAction(
        session_id=session.session_id, kind="web_fetch", role=Role.researcher,
        args={"url": "https://example.com"},
    )
    assert execute(session, action, tmp_path) == "text of https://example.com"


def test_html_to_text_strips_tags_and_scripts():
    html = "<html><head><style>x{}</style></head><body><h1>Hi</h1><script>bad()</script><p>Body &amp; more</p></body></html>"
    text = web._html_to_text(html)
    assert "Hi" in text and "Body & more" in text
    assert "bad()" not in text and "<" not in text


# --- governed mid-deliberation (web is allowed alongside read) ----------------


def test_web_overview_proactively_researches_factual_questions(tmp_path, monkeypatch):
    """Internet access being AVAILABLE isn't enough — the coordinator proactively
    web-searches a fact-needing question so the council has real data even if the
    researcher seat fails. A linked local folder does not suppress it, and verified
    research already retrieved is reused instead of searched again."""
    from gangof8 import loop
    from gangof8.models import Classification, Complexity, Risk, TaskType

    searches = []

    def fake_search(q, data_dir=None):
        searches.append(q)
        return "Current: M51 is well placed tonight.\nSources:\n- ex: http://e"

    monkeypatch.setattr(web, "web_search", fake_search)
    s = SessionManager(LogStore(tmp_path)).create("what galaxies are visible tonight?", source="test")
    s.classification = Classification(
        task_type=TaskType.question, complexity=Complexity.standard, risk=Risk.none, needs_facts=True)
    s.established_root = str(tmp_path)
    ov = loop._web_overview(s, tmp_path)
    assert "WEB RESEARCH" in ov and "M51 is well placed" in ov
    # a second pass reuses the verified research instead of paying for another search
    again = loop._web_overview(s, tmp_path)
    assert "VERIFIED RESEARCH REUSED" in again and "M51 is well placed" in again
    assert len(searches) == 1


def test_web_search_runs_mid_deliberation(session, tmp_path, monkeypatch):
    from gangof8 import loop
    from gangof8.models import Contribution, CouncilMember

    monkeypatch.setattr(web, "web_search", lambda q, data_dir=None: "web result for " + q)
    store = LogStore(tmp_path)
    gov = Governance(store)
    member = CouncilMember(role=Role.researcher, agent="mock", active=True)
    contribution = Contribution(round=0, role=Role.researcher, agent="mock",
                                content="Let me check.\nSKILL: web_search latest fastapi release")
    prompts = []

    def call(m, p):
        prompts.append(p)
        return Contribution(round=0, role=m.role, agent="mock", content="informed")

    loop._resolve_skill_requests(session, member, "P", contribution, call, gov, store)
    assert "web result for latest fastapi release" in prompts[0]
    assert any(a.kind == "web_search" and a.status == "executed" for a in session.proposed_actions)


# --- the address actually reached, not just the one in the link ---------------

@pytest.fixture()
def internal(monkeypatch):
    """A service on this machine that records every request it receives."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path.startswith("/redirect?"):
                self.send_response(302)
                self.send_header("Location", self.path.partition("?")[2])
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"internal secret")

        def log_message(self, *args):
            pass

    # a proxy configured on the test machine must not answer for it
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port, hits
    server.shutdown()
    server.server_close()


def test_web_fetch_refuses_an_encoded_local_address(internal):
    """The URL check saw an unresolvable name; urllib decoded it to 127.0.0.1."""
    port, hits = internal
    with pytest.raises(web.WebError, match="internal"):
        web.web_fetch(f"http://127%2e0%2e0%2e1:{port}/reveal")
    assert hits == []


def test_web_fetch_refuses_a_name_that_moves_after_the_check(internal, monkeypatch):
    port, hits = internal
    real, lookups = socket.getaddrinfo, []

    def moving(host, *args, **kwargs):
        if host == "moving.example":
            lookups.append(host)
            host = "93.184.215.14" if len(lookups) == 1 else "127.0.0.1"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", moving)
    with pytest.raises(web.WebError, match="internal"):
        web.web_fetch(f"http://moving.example:{port}/reveal")
    assert len(lookups) == 2 and hits == []


@pytest.mark.parametrize("target", ["http://localhost:{port}/reveal", "ftp://example.com/x"])
def test_web_fetch_checks_every_redirect(internal, monkeypatch, target):
    port, hits = internal
    # Stand in for a public site: its address passes, "localhost" still must not.
    monkeypatch.setattr(web, "_refuse_internal", lambda address: None)
    start = f"http://127.0.0.1:{port}/redirect?"
    with pytest.raises(web.WebError):
        web.web_fetch(start + target.format(port=port))
    assert "/reveal" not in hits
    # an ordinary redirect still works
    assert web.web_fetch(start + f"http://127.0.0.1:{port}/page") == "internal secret"
