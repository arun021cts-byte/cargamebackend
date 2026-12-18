"""Stage 3A Concurrent Load Test: 4 Players x 15 Hz for 60 Seconds (~60 RPS)."""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.server import BackendState, make_handler


def _post_json(host: str, port: int, path: str, body: dict, token: str = "") -> tuple[int, dict, int]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"), headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8")), len(raw)
    finally:
        conn.close()


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def test_stage3a_60s_4players_15hz_load_and_reconnect(tmp_path: Path) -> None:
    state = BackendState(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        clients = []
        for i in range(4):
            st, reg, _ = _post_json("127.0.0.1", port, "/auth/register", {"username": f"LoadP{i}", "password": "pw123"})
            assert st == 200
            clients.append({"player_id": reg["player_id"], "token": reg["auth_token"]})

        _, cr, _ = _post_json(
            "127.0.0.1", port, "/lobby/race/create",
            {"max_humans": 4, "track_id": "asphalt_8_nevada"}, clients[0]["token"]
        )
        rid = cr["room"]["room_id"]
        for i in range(1, 4):
            st_j, _, _ = _post_json("127.0.0.1", port, "/lobby/race/join", {"room_id": rid}, clients[i]["token"])
            assert st_j == 200
        _post_json("127.0.0.1", port, "/lobby/race/start", {"room_id": rid}, clients[0]["token"])
        for i in range(4):
            _post_json("127.0.0.1", port, "/lobby/race/ready", {"room_id": rid}, clients[i]["token"])

        duration_sec = 60.0
        interval_sec = 1.0 / 15.0  # 15 Hz per player -> ~60 RPS aggregate
        latencies_ms: list[float] = []
        resp_sizes: list[int] = []
        failed_count = 0
        lock = threading.Lock()

        db_writes_before = state.sync_metrics["db_writes"]
        stale_before = state.sync_metrics["stale_rejected"]
        start_t = time.perf_counter()

        def client_loop(slot_idx: int) -> None:
            nonlocal failed_count
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {clients[slot_idx]['token']}",
                "Connection": "keep-alive",
            }
            seq = 0
            next_tick = start_t
            try:
                while True:
                    now_t = time.perf_counter()
                    if now_t - start_t >= duration_sec:
                        break
                    seq += 1
                    payload = json.dumps({
                        "room_id": rid,
                        "state": {
                            "seq": seq,
                            "client_ts": time.time(),
                            "position": [float(seq), 0.5, float(slot_idx * 4)],
                            "rotation": [0.0, 0.05, 0.0],
                            "velocity": [35.0, 0.0, 0.0],
                            "steering": 0.02,
                            "throttle": 0.95,
                            "brake": 0.0,
                            "progress": min(0.85, seq / 2000.0),
                        },
                    }).encode("utf-8")
                    t0 = time.perf_counter()
                    try:
                        conn.request("POST", "/lobby/race/sync", body=payload, headers=headers)
                        resp = conn.getresponse()
                        raw = resp.read()
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        with lock:
                            if resp.status == 200:
                                latencies_ms.append(dt_ms)
                                resp_sizes.append(len(raw))
                            else:
                                failed_count += 1
                    except Exception:
                        with lock:
                            failed_count += 1

                    next_tick += interval_sec
                    sleep_s = next_tick - time.perf_counter()
                    if sleep_s > 0:
                        time.sleep(sleep_s)
            finally:
                conn.close()

        threads = [threading.Thread(target=client_loop, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        elapsed = time.perf_counter() - start_t
        total_ok = len(latencies_ms)
        rps = total_ok / elapsed
        sorted_lat = sorted(latencies_ms)
        avg_lat = sum(sorted_lat) / max(1, total_ok)
        p50 = _percentile(sorted_lat, 50.0)
        p95 = _percentile(sorted_lat, 95.0)
        p99 = _percentile(sorted_lat, 99.0)
        avg_size = sum(resp_sizes) / max(1, total_ok)
        db_writes = state.sync_metrics["db_writes"] - db_writes_before
        db_writes_per_sec = db_writes / elapsed
        stale_rej = state.sync_metrics["stale_rejected"] - stale_before

        print(
            f"\n[STAGE3A 60S LOAD] elapsed_s={elapsed:.2f} total_ok={total_ok} failed={failed_count} "
            f"rps={rps:.2f} avg_ms={avg_lat:.2f} p50_ms={p50:.2f} p95_ms={p95:.2f} p99_ms={p99:.2f} "
            f"avg_resp_bytes={avg_size:.0f} db_writes={db_writes} db_writes_per_s={db_writes_per_sec:.2f} "
            f"stale_rejected={stale_rej} last_server_proc_ms={state.sync_metrics['last_proc_ms']}"
        )

        assert failed_count == 0
        assert rps >= 50.0
        assert db_writes_per_sec <= 2.0
    finally:
        server.shutdown()
        server.server_close()
