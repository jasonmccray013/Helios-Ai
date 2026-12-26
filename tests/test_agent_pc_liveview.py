"""Agent-PC live view + dashboard API (Phase 1, workstream 3).

Covers: admin-token auth (fail-closed like the gateway), honest
not-running state with no fabricated data, approval decide flow against
the in-memory reference session, pause/resume/takeover/stop transitions,
bounded screenshot payloads, and artifact-name path safety.
"""

import base64

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard.agent_pc_liveview import (
    MAX_FRAME_BYTES,
    AgentPcError,
    InMemoryAgentPcSession,
    mount_agent_pc,
    set_agent_pc_session,
)

ADMIN = {"X-Admin-Token": "test-admin-token"}


def make_client(session=None, *, admin_token="test-admin-token",
                dashboard_token_error=None):
    app = FastAPI()
    mount_agent_pc(
        app,
        session_provider=lambda: session,
        admin_token_provider=lambda: admin_token,
        dashboard_token_error=dashboard_token_error,
        page_html_provider=lambda: "<html>agent pc</html>",
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_registry():
    yield
    set_agent_pc_session(None)


# ── auth ─────────────────────────────────────────────────────────────────


def test_admin_token_unconfigured_fails_closed_503():
    client = make_client(InMemoryAgentPcSession(), admin_token="")
    assert client.get("/api/agent-pc/status").status_code == 503
    # Even presenting some token cannot open an unconfigured control plane.
    assert client.get("/api/agent-pc/status", headers=ADMIN).status_code == 503
    assert client.post("/api/agent-pc/control/stop", headers=ADMIN).status_code == 503


def test_missing_or_wrong_admin_token_401():
    client = make_client(InMemoryAgentPcSession())
    assert client.get("/api/agent-pc/status").status_code == 401
    assert client.get(
        "/api/agent-pc/status", headers={"X-Admin-Token": "wrong"}
    ).status_code == 401
    assert client.get("/api/agent-pc/status", headers=ADMIN).status_code == 200
    # Bearer form is accepted, matching the gateway.
    assert client.get(
        "/api/agent-pc/status",
        headers={"Authorization": "Bearer test-admin-token"},
    ).status_code == 200


def test_dashboard_session_required_in_addition_when_mounted_on_dashboard():
    def token_error(tok):
        return "" if tok == "dash-ok" else "TOKEN_INVALID"

    client = make_client(
        InMemoryAgentPcSession(), dashboard_token_error=token_error
    )
    # Admin token alone is not enough on the dashboard mount.
    assert client.get("/api/agent-pc/status", headers=ADMIN).status_code == 401
    # Dashboard token alone is not enough either.
    assert client.get(
        "/api/agent-pc/status", headers={"X-Dashboard-Token": "dash-ok"}
    ).status_code == 401
    assert client.get(
        "/api/agent-pc/status",
        headers={**ADMIN, "X-Dashboard-Token": "dash-ok"},
    ).status_code == 200


def test_page_shell_served_without_data():
    client = make_client(InMemoryAgentPcSession())
    page = client.get("/agent-pc")
    assert page.status_code == 200
    assert "agent pc" in page.text


# ── honest not-running state ─────────────────────────────────────────────


def test_not_running_is_honest_and_empty():
    from dashboard.agent_pc_liveview import get_agent_pc_session

    client = make_client(get_agent_pc_session())  # nothing registered
    status = client.get("/api/agent-pc/status", headers=ADMIN).json()
    assert status["state"] == "not_running"
    assert status["running"] is False
    assert status["session_id"] is None
    assert status["pending_approvals"] == 0

    shot = client.get(
        "/api/agent-pc/screenshot?format=base64", headers=ADMIN
    ).json()
    assert shot["frame"] is None and shot["running"] is False

    assert client.get("/api/agent-pc/steps", headers=ADMIN).json()["steps"] == []
    assert client.get("/api/agent-pc/approvals", headers=ADMIN).json()["approvals"] == []
    assert client.get(
        "/api/agent-pc/workspace/files", headers=ADMIN
    ).json()["files"] == []

    for action in ("pause", "resume", "stop", "takeover"):
        resp = client.post(f"/api/agent-pc/control/{action}", headers=ADMIN)
        assert resp.status_code == 409
        assert resp.json()["error_code"] == "SESSION_NOT_RUNNING"

    resp = client.post(
        "/api/agent-pc/approvals/whatever/decide",
        headers=ADMIN,
        json={"decision": "approve"},
    )
    assert resp.status_code == 409


# ── approval decide flow (reference implementation) ──────────────────────


def running_session():
    session = InMemoryAgentPcSession()
    session.begin("Book a table", session_id="sess-1")
    return session


def test_approval_decide_flow_is_one_shot():
    session = running_session()
    approval = session.request_approval("Submit the booking form", kind="submit")
    client = make_client(session)

    listed = client.get("/api/agent-pc/approvals", headers=ADMIN).json()
    assert [a["id"] for a in listed["approvals"]] == [approval["id"]]
    assert listed["approvals"][0]["status"] == "pending"
    assert client.get("/api/agent-pc/status", headers=ADMIN).json()[
        "pending_approvals"
    ] == 1

    decided = client.post(
        f"/api/agent-pc/approvals/{approval['id']}/decide",
        headers=ADMIN,
        json={"decision": "approve", "note": "go ahead"},
    )
    assert decided.status_code == 200
    assert decided.json()["approval"]["status"] == "approved"
    assert decided.json()["approval"]["note"] == "go ahead"

    again = client.post(
        f"/api/agent-pc/approvals/{approval['id']}/decide",
        headers=ADMIN,
        json={"decision": "reject"},
    )
    assert again.status_code == 409
    assert again.json()["error_code"] == "APPROVAL_ALREADY_DECIDED"

    missing = client.post(
        "/api/agent-pc/approvals/nope/decide",
        headers=ADMIN,
        json={"decision": "approve"},
    )
    assert missing.status_code == 404

    bad = session.request_approval("Send email")
    resp = client.post(
        f"/api/agent-pc/approvals/{bad['id']}/decide",
        headers=ADMIN,
        json={"decision": "maybe"},
    )
    assert resp.status_code == 400
    # The bad decision did not consume the approval.
    assert session.approvals()[-1]["status"] == "pending"


def test_reject_path():
    session = running_session()
    approval = session.request_approval("Pay $50", kind="payment")
    client = make_client(session)
    resp = client.post(
        f"/api/agent-pc/approvals/{approval['id']}/decide",
        headers=ADMIN,
        json={"decision": "reject"},
    )
    assert resp.json()["approval"]["status"] == "rejected"


# ── pause / resume / takeover / stop transitions ─────────────────────────


def test_control_transitions():
    session = running_session()
    client = make_client(session)

    def control(action):
        return client.post(f"/api/agent-pc/control/{action}", headers=ADMIN)

    assert control("resume").status_code == 409  # already running
    assert control("pause").json()["state"] == "paused"
    assert control("pause").status_code == 409  # already paused
    assert control("takeover").json()["state"] == "takeover"
    assert control("pause").status_code == 409  # human is driving
    assert control("resume").json()["state"] == "running"
    assert control("takeover").json()["state"] == "takeover"
    assert control("stop").json()["state"] == "stopped"
    assert control("stop").status_code == 200  # stop is idempotent
    assert control("pause").status_code == 409
    assert control("resume").status_code == 409
    assert control("explode").status_code == 400

    status = client.get("/api/agent-pc/status", headers=ADMIN).json()
    assert status["state"] == "stopped" and status["running"] is False


def test_control_via_body():
    session = running_session()
    client = make_client(session)
    resp = client.post(
        "/api/agent-pc/control", headers=ADMIN, json={"action": "pause"}
    )
    assert resp.json()["state"] == "paused"


# ── screenshot bounding, steps, artifacts ────────────────────────────────


def test_screenshot_ref_and_bounded_base64():
    session = running_session()
    client = make_client(session)

    # Running but no frame yet: honest null, not a placeholder image.
    shot = client.get("/api/agent-pc/screenshot", headers=ADMIN).json()
    assert shot["running"] is True and shot["frame"] is None

    png = b"\x89PNG-fake-frame-bytes"
    session.set_frame(png, ref="frame-1", width=1280, height=800)
    ref = client.get("/api/agent-pc/screenshot", headers=ADMIN).json()
    assert ref["frame"]["ref"] == "frame-1"
    assert "data_base64" not in ref["frame"]

    inline = client.get(
        "/api/agent-pc/screenshot?format=base64", headers=ADMIN
    ).json()
    assert base64.b64decode(inline["frame"]["data_base64"]) == png

    session.set_frame(b"x" * (MAX_FRAME_BYTES + 1), ref="frame-huge")
    too_big = client.get(
        "/api/agent-pc/screenshot?format=base64", headers=ADMIN
    )
    assert too_big.status_code == 413
    assert too_big.json()["frame"]["ref"] == "frame-huge"
    # Reference form still works for the oversized frame.
    assert client.get("/api/agent-pc/screenshot", headers=ADMIN).status_code == 200


def test_steps_and_artifacts_listing():
    session = running_session()
    session.record_step("navigate", "Opened example.com")
    session.record_step("click", "Clicked Sign in")
    session.add_artifact("reports/summary.md", kind="report", size_bytes=123)
    client = make_client(session)

    steps = client.get("/api/agent-pc/steps?after=1", headers=ADMIN).json()["steps"]
    assert [s["seq"] for s in steps] == [2]

    files = client.get("/api/agent-pc/workspace/files", headers=ADMIN).json()["files"]
    assert files[0]["name"] == "reports/summary.md"
    alias = client.get("/api/agent-pc/artifacts", headers=ADMIN).json()["files"]
    assert alias == files


def test_artifact_names_cannot_escape_workspace():
    session = running_session()
    for bad in ("../secret.txt", "/etc/passwd", "a/../../b", "C:\\Windows\\x", ""):
        with pytest.raises(AgentPcError):
            session.add_artifact(bad)


def test_registered_session_is_served_by_default_provider():
    session = running_session()
    set_agent_pc_session(session)
    app = FastAPI()
    mount_agent_pc(app, admin_token_provider=lambda: "test-admin-token")
    client = TestClient(app)
    status = client.get("/api/agent-pc/status", headers=ADMIN).json()
    assert status["session_id"] == "sess-1" and status["state"] == "running"
