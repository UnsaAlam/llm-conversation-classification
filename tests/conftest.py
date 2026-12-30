import shutil
import socket
import sqlite3
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from api_clients.quo_client import QuoClient  # noqa: E402
from mock_services.mock_quo import create_app  # noqa: E402

SCHEMA_PATH = PROJECT_ROOT / "src" / "database" / "schema.sql"
API_KEY = "test-quo-key"

# Sizes of the small source database used by the Quo tests
N_CONTACTS, N_MESSAGES, N_CALLS = 25, 200, 40


def build_source_db(path):
    """A small, deterministic stand-in for the upstream Quo data."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text())
    for i in range(N_CONTACTS):
        phone = None if i == 3 else ("123" if i == 4 else "+1555000%04d" % i)
        conn.execute(
            "INSERT INTO contacts (stable_id, phone_number, email, full_name, language) VALUES (?, ?, ?, ?, ?)",
            ("contact_%03d" % i, phone, "c%d@example.com" % i, "Person %d" % i, "es" if i % 5 == 0 else "en"),
        )
    for i in range(N_MESSAGES):
        conn.execute(
            "INSERT INTO messages (stable_id, contact_id, direction, body, language, is_noisy, received_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("msg_%04d" % i, (i % N_CONTACTS) + 1, "inbound" if i % 3 else "outbound",
             "Message number %d" % i, "en", 1 if i % 11 == 0 else 0, "2026-07-01 10:%02d:%02d" % (i % 60, i // 60)),
        )
    for i in range(N_CALLS):
        answered = i % 3 != 0
        conn.execute(
            "INSERT INTO calls (stable_id, contact_id, direction, duration_seconds, status, called_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("call_%03d" % i, (i % N_CONTACTS) + 1, "inbound", 120 if answered else 5,
             "completed" if answered else "no_answer", "2026-07-02 09:%02d:00" % (i % 60)),
        )
    answered_ids = [i + 1 for i in range(N_CALLS) if i % 3 != 0]
    for call_id in answered_ids[:15]:
        conn.execute("INSERT INTO transcripts (call_id, raw_text, is_noisy, language) VALUES (?, ?, 0, 'en')",
                     (call_id, "Transcript for call %d" % call_id))
    for call_id in answered_ids[:25]:
        conn.execute("INSERT INTO call_summaries (call_id, summary_text) VALUES (?, ?)",
                     (call_id, "Summary for call %d" % call_id))
    missed_ids = [i + 1 for i in range(N_CALLS) if i % 3 == 0]
    for n, call_id in enumerate(missed_ids[:8]):
        conn.execute(
            "INSERT INTO voicemails (stable_id, contact_id, call_id, transcript_text, duration_seconds, is_noisy, "
            "language, received_at) VALUES (?, ?, ?, ?, 20, 0, 'en', ?)",
            ("vm_%03d" % n, ((call_id - 1) % N_CONTACTS) + 1, call_id, "Voicemail %d" % n, "2026-07-02 10:00:00"),
        )
    conn.commit()
    conn.close()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _QuietServer(uvicorn.Server):
    def install_signal_handlers(self):  # not allowed outside the main thread
        pass


class QuoServer:
    def __init__(self, base_url, app, db_path):
        self.base_url, self.app, self.db_path = base_url, app, db_path


def _start_server(db_path):
    """Starts a mock Quo server in a background thread. Returns (QuoServer, uvicorn server, thread)."""
    app = create_app(str(db_path), api_key=API_KEY)
    port = _free_port()
    server = _QuietServer(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("Mock Quo server did not start")
        time.sleep(0.02)
    return QuoServer("http://127.0.0.1:%d" % port, app, db_path), server, thread


@pytest.fixture(scope="module")
def quo_server(tmp_path_factory):
    db_path = tmp_path_factory.mktemp("quo") / "source.db"
    build_source_db(db_path)
    quo_server_obj, server, thread = _start_server(db_path)
    yield quo_server_obj
    server.should_exit = True
    thread.join(timeout=5)


class QuoEnv:
    """What each test gets: a client factory (no real sleeping) and a fault injector."""

    def __init__(self, server):
        self.server = server
        self.sleeps = []
        self._http = []

    def client(self, api_key=API_KEY, base_url=None, **kwargs):
        http = httpx.Client(base_url=base_url or self.server.base_url)
        self._http.append(http)
        kwargs.setdefault("jitter", 0)
        return QuoClient(http, api_key, sleep=self.sleeps.append, **kwargs)

    def fault(self, fault, resource="*", times=1, **params):
        self.server.app.state.faults.add(fault, resource=resource, times=times, **params)

    def source_count(self, table):
        conn = sqlite3.connect(self.server.db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0]
        finally:
            conn.close()

    def close(self):
        for http in self._http:
            http.close()


@pytest.fixture
def quo(quo_server):
    quo_server.app.state.faults.clear()
    env = QuoEnv(quo_server)
    yield env
    env.close()
    quo_server.app.state.faults.clear()


@pytest.fixture
def start_quo(tmp_path, quo_server):
    """Starts an extra mock Quo server on its own private copy of the source data (or an empty one).
    Use it for tests that change the source, so other tests are never affected."""
    started, envs = [], []

    def start(empty=False, name="private_source.db"):
        db_path = tmp_path / name
        if empty:
            conn = sqlite3.connect(db_path)
            conn.executescript(SCHEMA_PATH.read_text())
            conn.close()
        else:
            shutil.copy(quo_server.db_path, db_path)
        server_obj, server, thread = _start_server(db_path)
        started.append((server, thread))
        env = QuoEnv(server_obj)
        envs.append(env)
        return env

    yield start
    for env in envs:
        env.close()
    for server, thread in started:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def target_db(tmp_path):
    """A fresh, empty pipeline database built from schema.sql."""
    path = tmp_path / "target.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_PATH.read_text())
    conn.close()
    return path




# ---------------------------------------------------------------- Monday.com fixtures
import sys as _sys
_sys.path.insert(0, str(PROJECT_ROOT / "src"))
from mock_services.mock_monday import create_app as _create_monday_app  # noqa: E402
from api_clients.monday_client import MondayClient  # noqa: E402

MONDAY_API_KEY = "test-monday-key"
MONDAY_BOARD_ID = "5031625278"


class MondayEnv:
    def __init__(self, server_obj, server, thread):
        self._server_obj = server_obj
        self._server = server
        self._thread = thread
        self.base_url = server_obj.base_url
        self.app = server_obj.app
        self.sleeps = []
        self._http = []

    def client(self, api_key=MONDAY_API_KEY, **kwargs):
        http = httpx.Client(base_url=self.base_url)
        self._http.append(http)
        kwargs.setdefault("max_attempts", 3)
        c = MondayClient(http, api_key, MONDAY_BOARD_ID,
                         sleep=self.sleeps.append, **kwargs)

        def _patched_request(query, variables=None):
            payload = {"query": query}
            if variables:
                payload["variables"] = variables
            resp = c.http.post("/v2", headers=c._headers(), json=payload, timeout=c.timeout)
            if resp.status_code == 403:
                from api_clients.monday_client import MondayAuthError
                raise MondayAuthError("Authentication failed (HTTP 403).", resp.status_code)
            if resp.status_code >= 500:
                from api_clients.monday_client import MondayTransientError
                raise MondayTransientError("Server error (HTTP %d)" % resp.status_code)
            try:
                body = resp.json()
            except ValueError:
                from api_clients.monday_client import MondayTransientError
                raise MondayTransientError("Invalid JSON response")
            if "errors" in body and body["errors"]:
                err = body["errors"][0]
                msg = err.get("message", str(err))
                code = err.get("extensions", {}).get("code", "")
                from api_clients.monday_client import (
                    MondayColumnError, MondayBoardNotFoundError,
                    MondayAuthError, MondayTransientError)
                if "invalidColumnId" in code or "InvalidColumnIdError" in msg:
                    raise MondayColumnError("Invalid column id: %s" % msg)
                if "ResourceNotFound" in code:
                    raise MondayBoardNotFoundError("Not found: %s" % msg)
                if "Unauthenticated" in msg or "unauthorized" in msg.lower():
                    raise MondayAuthError("Auth error: %s" % msg)
                raise MondayTransientError("Monday.com API error: %s" % msg)
            return body.get("data", {})

        c._request = _patched_request
        return c

    def fault(self, fault, times=1, **params):
        self.app.state.faults.add(fault, times=times, **params)

    def reset_items(self):
        self.app.state.items.reset()

    def close(self):
        for http in self._http:
            http.close()
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture
def monday(tmp_path):
    app = _create_monday_app(api_key=MONDAY_API_KEY)
    port = _free_port()
    server = _QuietServer(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("Mock Monday server did not start")
        time.sleep(0.02)

    class _Srv:
        def __init__(self, base_url, app):
            self.base_url = base_url
            self.app = app

    env = MondayEnv(_Srv("http://127.0.0.1:%d" % port, app), server, thread)
    yield env
    env.close()
    app.state.faults.clear()