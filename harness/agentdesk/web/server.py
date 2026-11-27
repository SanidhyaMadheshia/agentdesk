"""Minimal web chat for trying the agent by hand: `make web`, then open http://127.0.0.1:8090

Standard library only (http.server), no framework: this is a test console, not a product UI.

Sandbox model: each browser session owns one Postgres connection with one open transaction that is
never committed. Refunds, cancellations and approvals you trigger are real SQL, visible to that session
(the state panel reads through the same connection), and invisible to everyone else. "Reset" rolls
back and starts fresh. Same isolation idea as the eval runner, stretched across HTTP requests.

API (JSON in, JSON out):
    GET  /api/customers
    POST /api/sessions                    {customer_id, prompt_version, act_guard, require_quotes}
    POST /api/sessions/<id>/messages      {text}      -> one agent turn + tool trace + new state
    GET  /api/sessions/<id>/state
    POST /api/sessions/<id>/reset
    POST /api/sessions/<id>/decisions     {request_id, approve}   (plays the human approver)
"""

import argparse
import dataclasses
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any

import psycopg

from agentdesk import db
from agentdesk.agent import run_turn
from agentdesk.config import Settings
from agentdesk.llm import LLM, OpenAICompatLLM
from agentdesk.tenants.shopco import approvals
from agentdesk.tenants.shopco.prompt import system_prompt
from agentdesk.tenants.shopco.tools import TODAY, registry
from agentdesk.tools import ToolContext, to_json

MAX_BODY = 16 * 1024  # a chat message, not an upload
MAX_SESSIONS = 20  # each one holds a Postgres connection open
MAX_MESSAGE_CHARS = 2000
INDEX_HTML = files("agentdesk.web").joinpath("index.html").read_bytes()


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class Session:
    id: str
    customer_id: str
    customer_name: str
    settings: Settings
    conn: psycopg.Connection
    ctx: ToolContext
    messages: list[dict[str, Any]] = field(default_factory=list)
    # psycopg connections are not safe for concurrent use; one request per session at a time.
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_used: float = field(default_factory=time.monotonic)

    def begin(self) -> None:
        """(Re)start the sandbox: empty history, fresh uncommitted transaction."""
        self.conn.rollback()
        # Any statement opens the transaction (autocommit is off); tools then run as savepoints in it.
        self.conn.execute("SELECT 1")
        prompt = system_prompt(
            self.customer_id, self.customer_name, TODAY.isoformat(), self.settings.prompt_version
        )
        self.messages = [{"role": "system", "content": prompt}]
        self.ctx = ToolContext(
            self.conn, self.customer_id, TODAY, f"web-{self.id}", require_quotes=self.settings.require_quotes
        )


class App:
    def __init__(self, settings: Settings, llm: LLM):
        self.settings, self.llm = settings, llm
        self.sessions: OrderedDict[str, Session] = OrderedDict()
        self.lock = threading.Lock()  # guards the sessions dict only

    # --- sessions -----------------------------------------------------------------------------

    def create_session(self, body: dict) -> dict:
        customer_id = _str(body, "customer_id", r"C\d{3}")
        version = body.get("prompt_version", self.settings.prompt_version)
        if version not in ("v1", "v2"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "prompt_version must be v1 or v2")
        s = dataclasses.replace(
            self.settings,
            prompt_version=version,
            act_guard=bool(body.get("act_guard", self.settings.act_guard)),
            require_quotes=bool(body.get("require_quotes", self.settings.require_quotes)),
        )
        conn = db.connect(s.database_url)
        try:
            row = conn.execute("SELECT name FROM shopco.customers WHERE id = %s", (customer_id,)).fetchone()
        except Exception:
            conn.close()
            raise
        if row is None:
            conn.close()
            raise ApiError(HTTPStatus.NOT_FOUND, f"unknown customer {customer_id}")
        sess = Session(uuid.uuid4().hex, customer_id, row[0], s, conn, ctx=None)  # type: ignore[arg-type]
        sess.begin()
        with self.lock:
            self.sessions[sess.id] = sess
            # shortcut: evict the least recently created session at the cap; add idle expiry if shared.
            while len(self.sessions) > MAX_SESSIONS:
                _, old = self.sessions.popitem(last=False)
                old.conn.close()
        return {"session_id": sess.id, "customer": {"id": customer_id, "name": row[0]}, "settings": _flags(s)}

    def get(self, sid: str) -> Session:
        with self.lock:
            sess = self.sessions.get(sid)
        if sess is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "session not found (expired or server restarted)")
        return sess

    # --- actions ------------------------------------------------------------------------------

    def send(self, sess: Session, body: dict) -> dict:
        text = body.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_CHARS:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"text must be 1-{MAX_MESSAGE_CHARS} characters")
        sess.messages.append({"role": "user", "content": text.strip()})
        t0 = time.monotonic()
        turn = run_turn(self.llm, registry, sess.ctx, sess.messages, sess.settings)
        return {
            "reply": turn.reply,
            "stop": str(turn.stop),
            "steps": turn.steps,
            "guard_trips": turn.guard_trips,
            "prompt_tokens": turn.prompt_tokens,
            "completion_tokens": turn.completion_tokens,
            "seconds": round(time.monotonic() - t0, 2),
            "tool_calls": [
                {"name": c.name, "arguments": c.arguments, "ok": c.ok, "result": c.result}
                for c in turn.tool_calls
            ],
            "state": state(sess),
        }

    def decide(self, sess: Session, body: dict) -> dict:
        req_id = body.get("request_id")
        if not isinstance(req_id, int):
            raise ApiError(HTTPStatus.BAD_REQUEST, "request_id must be an integer")
        try:
            # Savepoint: a failed decision (e.g. over-refund) rolls back alone, not the whole sandbox.
            with sess.conn.transaction():
                req = approvals.decide(sess.conn, req_id, bool(body.get("approve")), "web-approver")
        except (approvals.AlreadyDecided, ValueError) as e:
            raise ApiError(HTTPStatus.CONFLICT, str(e)) from e
        return {"request_id": req.id, "status": req.status, "state": state(sess)}


def state(sess: Session) -> dict:
    """What this customer's data looks like inside the sandbox right now."""
    q = sess.conn.execute
    cid = sess.customer_id
    orders = q(
        "SELECT o.id, o.status, o.total_usd, coalesce(sum(r.amount_usd), 0), "
        "string_agg(DISTINCT i.name, ', ') "
        "FROM shopco.orders o LEFT JOIN shopco.refunds r ON r.order_id = o.id "
        "LEFT JOIN shopco.order_items i ON i.order_id = o.id "
        "WHERE o.customer_id = %s GROUP BY o.id ORDER BY o.id",
        (cid,),
    ).fetchall()
    credits = q(
        "SELECT order_id, amount_usd FROM shopco.store_credits WHERE customer_id = %s ORDER BY id", (cid,)
    ).fetchall()
    requests = q(
        "SELECT id, order_id, amount_usd, status FROM shopco.refund_requests WHERE customer_id = %s ORDER BY id",
        (cid,),
    ).fetchall()
    audit = q(
        "SELECT count(*) FROM agentdesk.tool_calls WHERE conversation_id = %s", (sess.ctx.conversation_id,)
    ).fetchone()[0]
    # Round-trip through to_json so Decimal/date become strings exactly as the model sees them.
    return json.loads(
        to_json(
            {
                "orders": [
                    dict(zip(("id", "status", "total_usd", "refunded_usd", "items"), r)) for r in orders
                ],
                "credits": [dict(zip(("order_id", "amount_usd"), r)) for r in credits],
                "requests": [dict(zip(("id", "order_id", "amount_usd", "status"), r)) for r in requests],
                "audited_tool_calls": audit,
            }
        )
    )


def _flags(s: Settings) -> dict:
    return {"prompt_version": s.prompt_version, "act_guard": s.act_guard, "require_quotes": s.require_quotes}


def _str(body: dict, key: str, pattern: str) -> str:
    v = body.get(key)
    if not isinstance(v, str) or not re.fullmatch(pattern, v):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} must match {pattern}")
    return v


# --- HTTP plumbing ---------------------------------------------------------------------------------

ROUTES = [
    ("POST", re.compile(r"/api/sessions"), "create"),
    ("POST", re.compile(r"/api/sessions/([0-9a-f]{32})/messages"), "send"),
    ("GET", re.compile(r"/api/sessions/([0-9a-f]{32})/state"), "state"),
    ("POST", re.compile(r"/api/sessions/([0-9a-f]{32})/reset"), "reset"),
    ("POST", re.compile(r"/api/sessions/([0-9a-f]{32})/decisions"), "decide"),
]


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def _dispatch(self, method: str) -> None:
            path = self.path.split("?", 1)[0]
            try:
                if method == "GET" and path in ("/", "/index.html"):
                    return self._send(HTTPStatus.OK, INDEX_HTML, "text/html; charset=utf-8")
                if method == "GET" and path == "/api/customers":
                    return self._json(HTTPStatus.OK, customers(app.settings))
                for m, rx, name in ROUTES:
                    match = rx.fullmatch(path)
                    if m == method and match:
                        return self._json(HTTPStatus.OK, self._route(name, match, method))
                raise ApiError(HTTPStatus.NOT_FOUND, "no such route")
            except ApiError as e:
                self._json(e.status, {"error": e.message})
            except psycopg.OperationalError as e:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"database unavailable: {e}"})
            except Exception as e:  # noqa: BLE001 - last-resort handler: log, return 500, keep serving
                self.log_error("unhandled: %r", e)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error, see server log"})

        def _route(self, name, match, method):
            body = self._body() if method == "POST" else {}
            if name == "create":
                return app.create_session(body)
            sess = app.get(match.group(1))
            with sess.lock:
                sess.last_used = time.monotonic()
                if name == "send":
                    return app.send(sess, body)
                if name == "state":
                    return state(sess)
                if name == "reset":
                    sess.begin()
                    return {"ok": True, "state": state(sess)}
                return app.decide(sess, body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError as e:
                raise ApiError(HTTPStatus.BAD_REQUEST, f"invalid JSON: {e}") from e
            if not isinstance(body, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
            return body

        def _json(self, status, obj):
            # to_json: tool results carry Decimal/date from Postgres, same encoding the model sees.
            self._send(status, to_json(obj).encode(), "application/json")

        def _send(self, status, data: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    return Handler


def customers(s: Settings) -> list[dict]:
    with db.connect(s.database_url) as conn:
        rows = conn.execute("SELECT id, name FROM shopco.customers ORDER BY id").fetchall()
        conn.rollback()
    return [{"id": i, "name": n} for i, n in rows]


def make_server(app: App, host: str = "127.0.0.1", port: int = 8090) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    srv.daemon_threads = True
    return srv


def main() -> None:
    ap = argparse.ArgumentParser(description="AgentDesk test chat UI")
    ap.add_argument("--port", type=int, default=8090)
    # Loopback only on purpose: no auth, and sessions can trigger (sandboxed) refunds.
    ap.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost"])
    a = ap.parse_args()
    s = Settings.from_env()
    srv = make_server(App(s, OpenAICompatLLM(s)), a.host, a.port)
    print(f"AgentDesk chat on http://{a.host}:{a.port}  (model {s.model} at {s.llm_url}); Ctrl-C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
