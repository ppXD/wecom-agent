"""End-to-End Stability Suite: Real Daemon Subprocess, Fresh-Clone Isolation, MCP Proxy, SSE Replay & Burst Load."""

from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from wecom_agent import init_plugin

REPO_ROOT = Path(__file__).resolve().parent.parent


def _repo_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    if extra:
        env.update(extra)
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _mcp_rpc(proc: subprocess.Popen, payload: dict) -> dict:
    assert proc.stdin and proc.stdout
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP subprocess closed stdout unexpectedly"
    return json.loads(line)


class TestE2EDaemonAndFreshInstall(unittest.TestCase):
    def test_e2e_real_daemon_mcp_sse_replay_and_concurrent_burst(self) -> None:
        """Full multi-process E2E running from an isolated temp CWD (no editable install required)."""
        port = _free_port()
        base = f"http://127.0.0.1:{port}"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Isolate HOME so shadow.db & config never touch the real user's ~/.wecom-agent
            env = _repo_env({"HOME": str(tmp_path)})

            daemon = subprocess.Popen(
                [sys.executable, "-m", "wecom_agent.cli", "--adapter", "mock", "daemon", "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(tmp_path),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            mcp = None
            try:
                # 1. Wait until real daemon process passes /v1/health
                healthy = False
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if daemon.poll() is not None:
                        out_err = (daemon.stderr.read() if daemon.stderr else "") + (daemon.stdout.read() if daemon.stdout else "")
                        self.fail(f"Daemon exited prematurely ({daemon.returncode}): {out_err}")
                    try:
                        with urllib.request.urlopen(f"{base}/v1/health", timeout=1.0) as r:
                            if r.status == 200:
                                h = json.loads(r.read().decode("utf-8"))
                                self.assertTrue(h["ok"])
                                healthy = True
                                break
                    except Exception:
                        time.sleep(0.08)
                self.assertTrue(healthy, "Real daemon subprocess did not become healthy in time")

                # 1b. Verify daemon auto-created 0600 bearer token and rejects unauthenticated/CSRF/DNS-rebinding calls!
                token_file = tmp_path / ".wecom-agent" / "daemon.token"
                self.assertTrue(token_file.is_file(), "Daemon did not create daemon.token")
                mode_bits = stat.S_IMODE(token_file.stat().st_mode)
                self.assertEqual(mode_bits, 0o600, f"Expected 0600 on daemon.token, got {oct(mode_bits)}")
                token = token_file.read_text(encoding="utf-8").strip()
                self.assertGreaterEqual(len(token), 32)
                auth_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

                # Unauthenticated /v1/execute -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                    req_noauth = urllib.request.Request(
                        f"{base}/v1/execute",
                        data=json.dumps({"action": "system.status", "params": {}}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req_noauth, timeout=5)
                self.assertEqual(ctx_401.exception.code, 401)
                ctx_401.exception.close()

                # Cross-origin CSRF POST -> 403
                with self.assertRaises(urllib.error.HTTPError) as ctx_csrf:
                    req_csrf = urllib.request.Request(
                        f"{base}/v1/execute",
                        data=json.dumps({"action": "system.status", "params": {}}).encode("utf-8"),
                        headers={**auth_headers, "Origin": "https://evil.example"},
                        method="POST",
                    )
                    urllib.request.urlopen(req_csrf, timeout=5)
                self.assertEqual(ctx_csrf.exception.code, 403)
                ctx_csrf.exception.close()

                # DNS rebinding Host header -> 403
                with self.assertRaises(urllib.error.HTTPError) as ctx_host:
                    req_host = urllib.request.Request(
                        f"{base}/v1/health",
                        headers={"Host": "rebind.evil.example"},
                        method="GET",
                    )
                    urllib.request.urlopen(req_host, timeout=5)
                self.assertEqual(ctx_host.exception.code, 403)
                ctx_host.exception.close()

                # 2. Enable & start listener on mock chat and open live SSE stream
                for act, prm in (
                    ("listener.add", {"target": "文件传输助手"}),
                    ("listener.start", {"interval": 0.15}),
                ):
                    req_l = urllib.request.Request(
                        f"{base}/v1/execute",
                        data=json.dumps({"action": act, "params": prm}).encode("utf-8"),
                        headers=auth_headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_l, timeout=5) as r:
                        self.assertEqual(r.status, 200)

                sse_events: list[tuple[str, dict]] = []
                sse_ready = threading.Event()

                def _read_sse() -> None:
                    req_sse = urllib.request.Request(f"{base}/v1/events/stream", headers={"Authorization": f"Bearer {token}"})
                    with urllib.request.urlopen(req_sse, timeout=8) as resp:
                        cur_id = ""
                        for raw in resp:
                            line = raw.decode("utf-8").strip()
                            if line == ": connected":
                                sse_ready.set()
                            elif line.startswith("id: "):
                                cur_id = line[4:].strip()
                            elif line.startswith("data: "):
                                sse_events.append((cur_id, json.loads(line[6:])))
                                if len(sse_events) >= 1:
                                    break

                sse_thread = threading.Thread(target=_read_sse, daemon=True)
                sse_thread.start()
                self.assertTrue(sse_ready.wait(timeout=4.0), "SSE stream did not connect")

                # 3. Spawn real MCP stdio proxy subprocess pointing at the real daemon process
                #    (automatically reads $HOME/.wecom-agent/daemon.token!)
                mcp = subprocess.Popen(
                    [sys.executable, "-m", "wecom_agent.cli", "--adapter", "mock", "mcp", "--daemon-url", base],
                    cwd=str(tmp_path),
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                init_res = _mcp_rpc(mcp, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                self.assertEqual(init_res["result"]["serverInfo"]["name"], "wecom-agent")

                tools_res = _mcp_rpc(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tool_names = {t["name"] for t in tools_res["result"]["tools"]}
                self.assertIn("wecom_send_message", tool_names)
                self.assertIn("wecom_search_history", tool_names)
                self.assertIn("wecom_shadow_status", tool_names)

                send_res = _mcp_rpc(
                    mcp,
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "wecom_send_message", "arguments": {"target": "文件传输助手", "content": "e2e-mcp-hello-001"}},
                    },
                )
                self.assertFalse(send_res["result"]["isError"])

                # SSE must have received the real-time event pushed by MCP -> Daemon
                sse_thread.join(timeout=4.0)
                self.assertEqual(len(sse_events), 1)
                first_id, first_ev = sse_events[0]
                self.assertTrue(first_id.isdigit())
                self.assertEqual(first_ev["message"]["content"], "e2e-mcp-hello-001")

                # 4. Send a second message while SSE is disconnected, then verify Last-Event-ID replay!
                send2_res = _mcp_rpc(
                    mcp,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "wecom_send_message", "arguments": {"target": "文件传输助手", "content": "e2e-replay-002"}},
                    },
                )
                self.assertFalse(send2_res["result"]["isError"])

                replayed: list[dict] = []
                req_replay = urllib.request.Request(
                    f"{base}/v1/events/stream",
                    headers={"Last-Event-ID": first_id, "Authorization": f"Bearer {token}"},
                )
                with urllib.request.urlopen(req_replay, timeout=5) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8").strip()
                        if line.startswith("data: "):
                            replayed.append(json.loads(line[6:]))
                            break
                self.assertEqual(len(replayed), 1)
                self.assertEqual(replayed[0]["message"]["content"], "e2e-replay-002")

                # 5. Run a 30-way synchronized HTTP burst against the REAL daemon subprocess (zero RSTs!)
                barrier = threading.Barrier(30)

                def _burst_hit(i: int) -> tuple[int, bool]:
                    barrier.wait(timeout=5.0)
                    if i % 3 == 0:
                        req = urllib.request.Request(
                            f"{base}/v1/execute",
                            data=json.dumps({"action": "message.send", "params": {"target": "文件传输助手", "content": f"e2e-burst-{i}"}}).encode("utf-8"),
                            headers=auth_headers,
                            method="POST",
                        )
                    elif i % 3 == 1:
                        req = urllib.request.Request(
                            f"{base}/v1/sessions?limit=10",
                            headers={"Authorization": f"Bearer {token}"},
                            method="GET",
                        )
                    else:
                        req = urllib.request.Request(f"{base}/v1/health", method="GET")
                    with urllib.request.urlopen(req, timeout=8) as r:
                        body = json.loads(r.read().decode("utf-8"))
                        return r.status, bool(body.get("ok"))

                with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
                    results = list(pool.map(_burst_hit, range(30)))
                self.assertEqual(len(results), 30)
                self.assertTrue(all(st == 200 and ok for st, ok in results))

                # 6. Verify MCP readback sees messages persisted through the burst
                msgs_res = _mcp_rpc(
                    mcp,
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "wecom_get_messages", "arguments": {"target": "文件传输助手", "limit": 50}},
                    },
                )
                self.assertFalse(msgs_res["result"]["isError"])
                msgs_body = json.loads(msgs_res["result"]["content"][0]["text"])
                contents = {m["content"] for m in msgs_body["data"]["messages"]}
                self.assertIn("e2e-mcp-hello-001", contents)
                self.assertIn("e2e-replay-002", contents)
                self.assertIn("e2e-burst-0", contents)

                # 7. Verify scaffolded custom adapter runs cleanly from an isolated temp dir (no pip install -e . needed)
                plug_dir = tmp_path / "isolated-adapter"
                init_plugin("custom_adapter", str(plug_dir))
                out = subprocess.check_output(
                    [sys.executable, str(plug_dir / "my_adapter.py")],
                    cwd=str(tmp_path),
                    env=env,
                    text=True,
                    timeout=10,
                )
                self.assertIn("MyCustomIMAdapter", out)
            finally:
                for proc in (mcp, daemon):
                    if proc is not None:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                proc.wait(timeout=5)
                        for stream in (proc.stdin, proc.stdout, proc.stderr):
                            if stream:
                                stream.close()


if __name__ == "__main__":
    unittest.main()
