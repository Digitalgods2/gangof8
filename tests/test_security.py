from __future__ import annotations

import pytest

from gangof8 import security


def test_localhost_is_accepted_without_remote_opt_in(monkeypatch):
    monkeypatch.delenv("GANGOF8_ALLOW_REMOTE", raising=False)
    security.validate_bind_host("127.0.0.1")
    security.validate_bind_host("::1")
    security.validate_bind_host("localhost")
    assert security.local_request_allowed("127.0.0.1") is True
    assert security.local_request_allowed("testclient") is True


def test_non_local_bind_requires_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("GANGOF8_ALLOW_REMOTE", raising=False)
    with pytest.raises(ValueError, match="GANGOF8_ALLOW_REMOTE"):
        security.validate_bind_host("0.0.0.0")
    assert security.local_request_allowed("192.168.1.10") is False


def test_remote_opt_in_allows_network_requests_but_not_sensitive_actions(monkeypatch):
    monkeypatch.setenv("GANGOF8_ALLOW_REMOTE", "1")
    security.validate_bind_host("0.0.0.0")
    assert security.local_request_allowed("192.168.1.10") is True
    assert security.sensitive_local_action_allowed("192.168.1.10") is False


# --- requests a browser sends on another website's behalf ---------------------

@pytest.fixture()
def api(tmp_path, monkeypatch):
    """The real app, seen from this machine, with one stored key."""
    from fastapi.testclient import TestClient

    from gangof8 import main as main_mod
    from gangof8.service import GangOf8Service

    monkeypatch.delenv("GANGOF8_ALLOW_REMOTE", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    service = GangOf8Service(data_dir=tmp_path / "data", backend="mock")
    service.set_api_key("openrouter", "sk-or-fake-key")
    monkeypatch.setattr(main_mod, "service", service)
    return TestClient(main_mod.app, base_url="http://127.0.0.1:8790",
                      client=("127.0.0.1", 50000))


REVEAL = "/settings/api-keys/openrouter/reveal"


@pytest.mark.parametrize("host", ["127.0.0.1:8790", "localhost:8790", "[::1]:8790"])
def test_the_dashboard_itself_is_served(api, host):
    same = {"host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"}
    assert api.get("/", headers={"host": host, "sec-fetch-site": "none"}).status_code == 200
    assert api.post(REVEAL, headers=same).json()["value"] == "sk-or-fake-key"
    # scripts and older browsers send no fetch metadata
    assert api.post(REVEAL, headers={"host": host}).status_code == 200
    assert api.post(REVEAL, headers={"host": host, "origin": f"http://{host}"}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example:8790", "evil.example", "testserver", ""])
def test_a_foreign_name_pointed_at_this_machine_is_refused(api, host):
    """DNS rebinding: the attacker's own domain resolves to 127.0.0.1, so the
    browser treats the request as same-origin. Only the Host gives it away."""
    headers = {"host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"}
    for response in (api.get("/settings", headers=headers), api.post(REVEAL, headers=headers)):
        assert response.status_code == 403
        assert "sk-or" not in response.text


@pytest.mark.parametrize("headers", [
    {"origin": "https://evil.example", "sec-fetch-site": "cross-site"},
    {"origin": "http://localhost:3000", "sec-fetch-site": "same-site"},
    {"origin": "null", "sec-fetch-site": "cross-site"},  # sandboxed frame or local file
    {"origin": "https://evil.example"},  # no fetch metadata: Origin decides
    {"origin": "null"},
    {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"},
])
def test_another_website_cannot_act_through_the_browser(api, monkeypatch, headers):
    from gangof8 import main as main_mod

    emptied = []
    monkeypatch.setattr(main_mod.service, "empty_workspace", lambda *a: emptied.append(1) or {})
    assert api.post("/workspaces/empty", headers=headers).status_code == 403
    assert api.post(REVEAL, headers=headers).status_code == 403
    assert emptied == []


def test_another_website_may_link_to_the_dashboard_but_not_frame_it(api):
    visit = {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate"}
    assert api.get("/", headers={**visit, "sec-fetch-dest": "document"}).status_code == 200
    assert api.get("/", headers={**visit, "sec-fetch-dest": "iframe"}).status_code == 403


def test_remote_mode_serves_other_names_but_keeps_local_actions_local(api, monkeypatch):
    monkeypatch.setenv("GANGOF8_ALLOW_REMOTE", "1")
    lan = {"host": "my-pc:8790", "origin": "http://my-pc:8790"}
    assert api.get("/settings", headers=lan).status_code == 200
    assert api.post("/settings/profile/default",
                    headers={**lan, "origin": "https://evil.example"}).status_code == 403
    # even from this machine: a rebound name also arrives over loopback
    assert api.post(REVEAL, headers=lan).status_code == 403
    assert api.post(REVEAL).status_code == 200


def test_a_key_is_never_revealed_by_a_plain_link(api):
    assert api.get(REVEAL).status_code == 405
