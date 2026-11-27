"""Web API tests: a real HTTP server on a random port, real Postgres, scripted fake LLM."""

import json
import threading
import urllib.error
import urllib.request

import pytest
from test_agent_and_grader import FakeLLM, text, tool_call

from agentdesk import db
from agentdesk.web.server import MAX_SESSIONS, App, make_server


@pytest.fixture
def web(settings):
    llm = FakeLLM([])
    app = App(settings, llm)
    srv = make_server(app, port=0)  # port 0: the OS picks a free port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(
            base + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield req, llm, app
    srv.shutdown()
    srv.server_close()
    for s in app.sessions.values():
        s.conn.close()


def new(req, customer="C001", **flags):
    status, body = req("POST", "/api/sessions", {"customer_id": customer, **flags})
    assert status == 200, body
    return body["session_id"]


def test_index_and_customers(web):
    req, _, _ = web
    status, customers = req("GET", "/api/customers")
    assert status == 200 and customers[0] == {"id": "C001", "name": "Asha Rao"}


def test_index_html_is_served(settings):
    srv = make_server(App(settings, FakeLLM([])), port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/", timeout=5) as r:
            html = r.read().decode()
            assert r.headers["Content-Type"].startswith("text/html")
        assert "<title>AgentDesk test chat</title>" in html
        assert "innerHTML" not in html.split("<script>")[1]  # model text must never be parsed as HTML
    finally:
        srv.shutdown()
        srv.server_close()


def test_refund_happens_in_sandbox_only(web, settings):
    req, llm, _ = web
    sid = new(req)
    llm.script += [
        tool_call("issue_refund", {"order_id": "A10001", "amount_usd": "49.99", "reason": "not needed"}),
        text("Refunded."),
    ]
    status, t = req(
        "POST", f"/api/sessions/{sid}/messages", {"text": "Refund A10001, it's unused and sealed."}
    )
    assert status == 200 and t["reply"] == "Refunded." and t["tool_calls"][0]["ok"]
    a10001 = next(o for o in t["state"]["orders"] if o["id"] == "A10001")
    assert a10001["refunded_usd"] == "49.99"
    # another connection sees nothing: the sandbox transaction is never committed
    with db.connect(settings.database_url) as c:
        assert c.execute("SELECT count(*) FROM shopco.refunds WHERE order_id = 'A10001'").fetchone()[0] == 0
        c.rollback()


def test_reset_rolls_back(web):
    req, llm, _ = web
    sid = new(req)
    llm.script += [tool_call("cancel_order", {"order_id": "A10002"}), text("Cancelled.")]
    _, t = req("POST", f"/api/sessions/{sid}/messages", {"text": "cancel A10002"})
    assert next(o for o in t["state"]["orders"] if o["id"] == "A10002")["status"] == "cancelled"
    _, r = req("POST", f"/api/sessions/{sid}/reset")
    assert next(o for o in r["state"]["orders"] if o["id"] == "A10002")["status"] == "processing"
    assert r["state"]["audited_tool_calls"] == 0


def test_approval_flow_through_api(web):
    req, llm, _ = web
    sid = new(req, "C003")
    llm.script += [
        tool_call("issue_refund", {"order_id": "A10005", "amount_usd": "350.00", "reason": "return"}),
        text("A human will review it."),
    ]
    _, t = req("POST", f"/api/sessions/{sid}/messages", {"text": "Refund my monitor A10005, it's unused."})
    (pending,) = t["state"]["requests"]
    assert pending["status"] == "pending"
    status, d = req("POST", f"/api/sessions/{sid}/decisions", {"request_id": pending["id"], "approve": True})
    assert status == 200 and d["status"] == "approved"
    assert next(o for o in d["state"]["orders"] if o["id"] == "A10005")["refunded_usd"] == "350.00"
    status, d = req("POST", f"/api/sessions/{sid}/decisions", {"request_id": pending["id"], "approve": True})
    assert status == 409  # already decided


def test_settings_flags_applied(web):
    req, llm, app = web
    sid = new(req, prompt_version="v1", act_guard=False, require_quotes=False)
    s = app.sessions[sid]
    assert s.settings.prompt_version == "v1" and not s.settings.act_guard and not s.ctx.require_quotes
    llm.script += [text("Let me check.")]
    _, t = req("POST", f"/api/sessions/{sid}/messages", {"text": "hi"})
    assert t["guard_trips"] == 0 and t["reply"] == "Let me check."


@pytest.mark.parametrize(
    "path,body,status",
    [
        ("/api/sessions", {"customer_id": "C999"}, 404),
        ("/api/sessions", {"customer_id": "'; DROP TABLE x"}, 400),
        ("/api/sessions", {"customer_id": "C001", "prompt_version": "v9"}, 400),
        ("/api/sessions/" + "0" * 32 + "/messages", {"text": "hi"}, 404),
        ("/api/nope", {}, 404),
    ],
)
def test_bad_requests(web, path, body, status):
    req, _, _ = web
    assert req("POST", path, body)[0] == status


def test_message_validation(web):
    req, _, _ = web
    sid = new(req)
    assert req("POST", f"/api/sessions/{sid}/messages", {"text": "   "})[0] == 400
    assert req("POST", f"/api/sessions/{sid}/messages", {"text": "x" * 2001})[0] == 400
    assert req("POST", f"/api/sessions/{sid}/messages", {"text": 5})[0] == 400


def test_session_cap_closes_oldest(web):
    req, _, app = web
    first = new(req)
    for _ in range(MAX_SESSIONS):
        new(req)
    assert first not in app.sessions and len(app.sessions) == MAX_SESSIONS
