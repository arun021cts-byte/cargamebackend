"""Phase 3C.2B hardening tests: lifecycle/shutdown, socket timeout, rate limiting, and trusted proxies."""

from __future__ import annotations

import http.client
import json
import signal
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.server import (
    AuthRateLimiter,
    BackendHTTPServer,
    BackendState,
    _parse_socket_timeout,
    _parse_trusted_proxies,
    extract_client_ip,
    make_handler,
    run_server,
)


def _http_post(
    port: int,
    path: str,
    body: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
) -> tuple[int, Dict[str, Any], Dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        data = json.loads(raw.decode("utf-8")) if raw else {}
        return resp.status, data, resp_headers
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Shutdown & Lifecycle Tests
# ---------------------------------------------------------------------------


def test_shutdown_sigterm_and_db_dispose_once(tmp_path: Path) -> None:
    dispose_calls = 0
    stop_event = threading.Event()
    observed: Dict[str, Any] = {}

    def _state_factory(d: Optional[Path]) -> BackendState:
        st = BackendState(d)
        orig_dispose = st.db.dispose

        def _tracked_dispose() -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            orig_dispose()

        st.db.dispose = _tracked_dispose  # type: ignore[method-assign]
        return st

    def _on_ready(srv: BackendHTTPServer, st: BackendState) -> None:
        observed["port"] = srv.server_address[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{observed['port']}/health", timeout=3.0) as resp:
            assert resp.status == 200
        sigterm = getattr(signal, "SIGTERM", None)
        if sigterm is not None:
            handler = signal.getsignal(sigterm)
            assert callable(handler)
            handler(sigterm, None)
        else:
            stop_event.set()

    run_server(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path,
        stop_event=stop_event,
        install_signals=True,
        on_ready=_on_ready,
        state_factory=_state_factory,
    )
    assert dispose_calls == 1


def test_shutdown_sigint_no_deadlock(tmp_path: Path) -> None:
    dispose_calls = 0
    stop_event = threading.Event()

    def _state_factory(d: Optional[Path]) -> BackendState:
        st = BackendState(d)
        orig_dispose = st.db.dispose

        def _tracked_dispose() -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            orig_dispose()

        st.db.dispose = _tracked_dispose  # type: ignore[method-assign]
        return st

    def _on_ready(_srv: BackendHTTPServer, _st: BackendState) -> None:
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)

    run_server(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path,
        stop_event=stop_event,
        install_signals=True,
        on_ready=_on_ready,
        state_factory=_state_factory,
    )
    assert dispose_calls == 1


def test_shutdown_waits_for_active_request_before_db_dispose(tmp_path: Path) -> None:
    events: List[str] = []
    request_entered = threading.Event()
    allow_request_finish = threading.Event()
    stop_event = threading.Event()

    state = BackendState(tmp_path)
    orig_health = state.health_status
    orig_dispose = state.db.dispose

    def _slow_health() -> tuple[int, Dict[str, Any]]:
        events.append("request_start")
        request_entered.set()
        allow_request_finish.wait(timeout=3.0)
        res = orig_health()
        events.append("request_end")
        return res

    def _tracked_dispose() -> None:
        events.append("db_dispose")
        orig_dispose()

    state.health_status = _slow_health  # type: ignore[method-assign]
    state.db.dispose = _tracked_dispose  # type: ignore[method-assign]

    req_result: Dict[str, int] = {}

    def _on_ready(srv: BackendHTTPServer, _st: BackendState) -> None:
        port = srv.server_address[1]

        def _client_call() -> None:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5.0) as resp:
                req_result["status"] = resp.status

        t = threading.Thread(target=_client_call, daemon=True)
        t.start()
        assert request_entered.wait(timeout=2.0)

        def _release_soon() -> None:
            threading.Event().wait(0.05)
            allow_request_finish.set()

        threading.Thread(target=_release_soon, daemon=True).start()
        stop_event.set()

    run_server(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path,
        stop_event=stop_event,
        install_signals=False,
        drain_timeout_sec=3.0,
        state_factory=lambda _d: state,
        on_ready=_on_ready,
    )

    assert req_result["status"] == 200
    assert events == ["request_start", "request_end", "db_dispose"]


def test_shutdown_cleanup_on_startup_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dispose_calls = 0

    def _state_factory(d: Optional[Path]) -> BackendState:
        st = BackendState(d)
        orig_dispose = st.db.dispose

        def _tracked_dispose() -> None:
            nonlocal dispose_calls
            dispose_calls += 1
            orig_dispose()

        st.db.dispose = _tracked_dispose  # type: ignore[method-assign]
        return st

    def _fail_server(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("Simulated bind failure")

    monkeypatch.setattr("backend.server.BackendHTTPServer", _fail_server)
    with pytest.raises(OSError, match="Simulated bind failure"):
        run_server(
            host="127.0.0.1",
            port=0,
            data_dir=tmp_path,
            install_signals=False,
            state_factory=_state_factory,
        )
    assert dispose_calls == 1


def test_server_shutdown_idempotent(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        assert srv.wait_for_active_requests(timeout=0.5) is True
        srv.shutdown()
        srv.shutdown()
        srv.server_close()
        srv.server_close()
    finally:
        state.db.dispose()


# ---------------------------------------------------------------------------
# 2. HTTP Socket Timeout Tests
# ---------------------------------------------------------------------------


def test_socket_timeout_default_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HTTP_SOCKET_TIMEOUT_SEC", raising=False)
    assert _parse_socket_timeout() == 15.0

    for bad in ("0", "-1", "-0.5", "abc", "nan", "inf", "-inf"):
        monkeypatch.setenv("HTTP_SOCKET_TIMEOUT_SEC", bad)
        with pytest.raises(ValueError):
            _parse_socket_timeout()


def test_accepted_socket_receives_configured_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_SOCKET_TIMEOUT_SEC", "3.5")
    state = BackendState(tmp_path)
    observed_timeouts: List[Optional[float]] = []

    base_handler_cls = make_handler(state)

    class InspectingHandler(base_handler_cls):  # type: ignore[valid-type, misc]
        def setup(self) -> None:
            super().setup()
            observed_timeouts.append(self.connection.gettimeout())

    srv = BackendHTTPServer(("127.0.0.1", 0), InspectingHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3.0) as resp:
            assert resp.status == 200
        assert observed_timeouts == [3.5]
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


# ---------------------------------------------------------------------------
# 3. Authentication Rate Limiting Tests
# ---------------------------------------------------------------------------


def test_rate_limiter_login_user_and_ip_limits_and_cleanup() -> None:
    now = [100.0]
    limiter = AuthRateLimiter(
        enabled=True,
        login_max=3,
        login_window_sec=60.0,
        login_ip_max=5,
        register_max=2,
        register_window_sec=300.0,
        clock=lambda: now[0],
    )

    # Per-(ip, username) limit = 3
    for _ in range(3):
        allowed, retry = limiter.check_login("10.0.0.1", "Alice")
        assert allowed is True and retry == 0
    allowed, retry = limiter.check_login("10.0.0.1", "alice")
    assert allowed is False
    assert retry == 60

    # Different username from same IP still allowed up to login_ip_max (5 total)
    assert limiter.check_login("10.0.0.1", "Bob") == (True, 0)
    assert limiter.check_login("10.0.0.1", "Charlie") == (True, 0)
    allowed_ip, retry_ip = limiter.check_login("10.0.0.1", "Dave")
    assert allowed_ip is False
    assert retry_ip == 60

    # Separate IP has independent bucket
    assert limiter.check_login("10.0.0.2", "Alice") == (True, 0)

    # Advance clock past window and verify cleanup removes expired buckets
    now[0] += 61.0
    removed = limiter.cleanup_expired()
    assert removed >= 4
    assert limiter._buckets == {}


def test_rate_limiter_disabled_and_concurrency() -> None:
    disabled = AuthRateLimiter(enabled=False, login_max=1, login_ip_max=1, register_max=1)
    for _ in range(10):
        assert disabled.check_login("1.1.1.1", "u") == (True, 0)
        assert disabled.check_register("1.1.1.1") == (True, 0)

    limiter = AuthRateLimiter(enabled=True, login_max=5, login_ip_max=20, clock=lambda: 500.0)
    results: List[bool] = []
    lock = threading.Lock()
    barrier = threading.Barrier(12)

    def _worker() -> None:
        barrier.wait()
        ok, _ = limiter.check_login("203.0.113.5", "racer")
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=_worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 5
    assert results.count(False) == 7


def test_http_login_and_register_rate_limiting_429(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SEC", "60")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_MAX", "10")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SEC", "300")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,::1")

    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Registration limit (2 per IP)
        st1, _, _ = _http_post(port, "/auth/register", {"username": "P1_reg", "password": "pw123"}, {"X-Forwarded-For": "198.51.100.1"})
        st2, _, _ = _http_post(port, "/auth/register", {"username": "P2_reg", "password": "pw123"}, {"X-Forwarded-For": "198.51.100.1"})
        st3, body3, hdr3 = _http_post(port, "/auth/register", {"username": "P3_reg", "password": "pw123"}, {"X-Forwarded-For": "198.51.100.1"})
        assert st1 == 200 and st2 == 200
        assert st3 == 429
        assert body3["ok"] is False
        assert int(hdr3["retry-after"]) >= 1

        # Different IP can still register
        st_other, _, _ = _http_post(port, "/auth/register", {"username": "P4_reg", "password": "pw123"}, {"X-Forwarded-For": "198.51.100.2"})
        assert st_other == 200

        # Login limit (2 per IP+username)
        for _ in range(2):
            st_l, _, _ = _http_post(port, "/auth/login", {"username": "P1_reg", "password": "wrong"}, {"X-Forwarded-For": "198.51.100.1"})
            assert st_l == 401
        st_l3, body_l3, hdr_l3 = _http_post(port, "/auth/login", {"username": "P1_reg", "password": "wrong"}, {"X-Forwarded-For": "198.51.100.1"})
        assert st_l3 == 429
        assert body_l3["ok"] is False
        assert int(hdr_l3["retry-after"]) >= 1
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


# ---------------------------------------------------------------------------
# 4. Trusted Proxy IP Extraction Tests
# ---------------------------------------------------------------------------


def test_trusted_proxy_ip_extraction() -> None:
    trusted = _parse_trusted_proxies("127.0.0.1, ::1, 10.0.0.0/8")

    # Forwarded headers ignored when disabled
    assert extract_client_ip("127.0.0.1", {"X-Forwarded-For": "203.0.113.5"}, False, trusted) == "127.0.0.1"

    # Untrusted peer cannot spoof X-Forwarded-For
    assert extract_client_ip("198.51.100.42", {"X-Forwarded-For": "203.0.113.5"}, True, trusted) == "198.51.100.42"

    # Trusted proxy + single forwarded IPv4
    assert extract_client_ip("127.0.0.1", {"X-Forwarded-For": "203.0.113.5"}, True, trusted) == "203.0.113.5"

    # Multiple forwarded addresses: right-to-left skips trusted proxies
    assert extract_client_ip(
        "127.0.0.1",
        {"X-Forwarded-For": "198.51.100.9, 203.0.113.7, 10.1.2.3"},
        True,
        trusted,
    ) == "203.0.113.7"

    # Invalid IPs ignored safely; valid rightmost untrusted IP selected
    assert extract_client_ip(
        "127.0.0.1",
        {"X-Forwarded-For": "bad-ip, 203.0.113.8, not_an_ip"},
        True,
        trusted,
    ) == "203.0.113.8"

    # All invalid falls back to peer IP
    assert extract_client_ip("127.0.0.1", {"X-Forwarded-For": "garbage"}, True, trusted) == "127.0.0.1"

    # IPv6 trusted proxy & client IPv6
    assert extract_client_ip("::1", {"X-Forwarded-For": "[2001:db8::1]"}, True, trusted) == "2001:db8::1"


# ---------------------------------------------------------------------------
# 5. Phase 3C.2D Corrective Tests (M1, M2, M3, M4)
# ---------------------------------------------------------------------------


def test_drain_timeout_skips_db_dispose_while_active(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    dispose_calls = 0
    request_entered = threading.Event()
    allow_request_finish = threading.Event()
    request_done = threading.Event()
    stop_event = threading.Event()

    state = BackendState(tmp_path)
    orig_health = state.health_status
    orig_dispose = state.db.dispose

    def _blocked_health() -> tuple[int, Dict[str, Any]]:
        request_entered.set()
        allow_request_finish.wait(timeout=3.0)
        try:
            return orig_health()
        finally:
            request_done.set()

    def _tracked_dispose() -> None:
        nonlocal dispose_calls
        dispose_calls += 1
        orig_dispose()

    state.health_status = _blocked_health  # type: ignore[method-assign]
    state.db.dispose = _tracked_dispose  # type: ignore[method-assign]

    def _on_ready(srv: BackendHTTPServer, _st: BackendState) -> None:
        port = srv.server_address[1]

        def _client_call() -> None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3.0):
                    pass
            except Exception:
                pass

        threading.Thread(target=_client_call, daemon=True).start()
        assert request_entered.wait(timeout=2.0)
        stop_event.set()

    run_server(
        host="127.0.0.1",
        port=0,
        data_dir=tmp_path,
        stop_event=stop_event,
        install_signals=False,
        drain_timeout_sec=0.1,
        state_factory=lambda _d: state,
        on_ready=_on_ready,
    )

    try:
        assert dispose_calls == 0
        captured = capsys.readouterr()
        assert "Shutdown drain timeout" in captured.err
        assert "skipping db.dispose()" in captured.err
    finally:
        allow_request_finish.set()
        request_done.wait(timeout=2.0)
        orig_dispose()


def test_stalled_http_socket_times_out_and_server_stays_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_SOCKET_TIMEOUT_SEC", "0.2")
    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.sendall(
                b"POST /auth/login HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 100\r\n\r\n{"
            )
            data = sock.recv(4096)
            if data:
                assert b"408" in data
        assert srv.wait_for_active_requests(timeout=1.0) is True
        assert srv.active_request_count == 0

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
            assert resp.status == 200
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


def test_four_players_behind_shared_nat_not_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX", "10")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SEC", "60")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_MAX", "30")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_MAX", "10")
    monkeypatch.setenv("REGISTER_RATE_LIMIT_WINDOW_SEC", "300")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1,::1")

    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    nat_headers = {"X-Forwarded-For": "198.51.100.77"}
    try:
        for i in range(4):
            st_r, _, _ = _http_post(
                port,
                "/auth/register",
                {"username": f"NatPlayer_{i}", "password": "pw123"},
                nat_headers,
            )
            assert st_r == 200

        # 4 players * 5 logins each = 20 total (< 30 IP ceiling, 5 < 10 per-user limit)
        for _ in range(5):
            for i in range(4):
                st_l, _, _ = _http_post(
                    port,
                    "/auth/login",
                    {"username": f"NatPlayer_{i}", "password": "pw123"},
                    nat_headers,
                )
                assert st_l == 200
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


def test_http_spoofed_xff_ignored_when_trust_proxy_headers_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTH_RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX", "2")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SEC", "60")
    monkeypatch.setenv("LOGIN_IP_RATE_LIMIT_MAX", "10")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")

    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for idx in range(2):
            st, _, _ = _http_post(
                port,
                "/auth/login",
                {"username": "TargetUser", "password": "wrong"},
                {"X-Forwarded-For": f"203.0.113.{idx + 10}"},
            )
            assert st == 401

        st3, body3, hdr3 = _http_post(
            port,
            "/auth/login",
            {"username": "TargetUser", "password": "wrong"},
            {"X-Forwarded-For": "203.0.113.99"},
        )
        assert st3 == 429
        assert body3["ok"] is False
        assert int(hdr3["retry-after"]) >= 1
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


def test_handler_exception_decrements_active_request_count(tmp_path: Path) -> None:
    state = BackendState(tmp_path)

    def _boom() -> tuple[int, Dict[str, Any]]:
        raise RuntimeError("Simulated handler failure")

    state.health_status = _boom  # type: ignore[method-assign]
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0)
        assert exc_info.value.code == 500
        assert srv.wait_for_active_requests(timeout=1.0) is True
        assert srv.active_request_count == 0
    finally:
        srv.shutdown()
        srv.server_close()
        state.db.dispose()


def test_process_request_thread_start_failure_restores_active_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = BackendState(tmp_path)
    srv = BackendHTTPServer(("127.0.0.1", 0), make_handler(state))
    try:
        def _fail_start(self: threading.Thread) -> None:
            raise RuntimeError("Simulated thread start failure")

        monkeypatch.setattr(threading.Thread, "start", _fail_start)
        with pytest.raises(RuntimeError, match="Simulated thread start failure"):
            srv.process_request(None, ("127.0.0.1", 12345))
        assert srv.active_request_count == 0
        assert srv.wait_for_active_requests(timeout=0.1) is True
    finally:
        srv.server_close()
        state.db.dispose()


def test_rate_limiter_env_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LOGIN_RATE_LIMIT_MAX",
        "LOGIN_IP_RATE_LIMIT_MAX",
        "REGISTER_RATE_LIMIT_MAX",
        "LOGIN_RATE_LIMIT_WINDOW_SEC",
        "REGISTER_RATE_LIMIT_WINDOW_SEC",
    ):
        for bad in ("0", "-5", "abc"):
            monkeypatch.setenv(var, bad)
            with pytest.raises(ValueError):
                AuthRateLimiter.from_env()
        monkeypatch.delenv(var, raising=False)

    for float_var in ("LOGIN_RATE_LIMIT_WINDOW_SEC", "REGISTER_RATE_LIMIT_WINDOW_SEC"):
        for bad in ("nan", "inf", "-inf"):
            monkeypatch.setenv(float_var, bad)
            with pytest.raises(ValueError):
                AuthRateLimiter.from_env()
        monkeypatch.delenv(float_var, raising=False)
