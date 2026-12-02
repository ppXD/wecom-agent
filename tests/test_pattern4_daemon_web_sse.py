"""Pattern 4 Rigorous Tests: Headless Daemon vs Web UI, 20-Client Concurrent HTTP Stress, Live SSE & Error Codes."""

from __future__ import annotations

import concurrent.futures
import json
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request

from wecom_agent import WeComAgent
from wecom_agent.transports import create_http_server


class TestPattern4DaemonWebAndSSE(unittest.TestCase):
    def _start_server(self, enable_web_ui: bool = True, **agent_kwargs):
        agent = WeComAgent(adapter="mock", **agent_kwargs)
        srv = create_http_server(agent.bus, host="127.0.0.1", port=0, enable_web_ui=enable_web_ui)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return agent, srv, port

    def test_headless_daemon_vs_official_web_ui_contract(self) -> None:
        _, srv_d, port_d = self._start_server(enable_web_ui=False)
        _, srv_w, port_w = self._start_server(enable_web_ui=True)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port_d}/", timeout=5) as r1:
                self.assertIn("application/json", r1.headers["Content-Type"])
                data = json.loads(r1.read().decode("utf-8"))
                self.assertEqual(data["mode"], "headless_daemon")

            with urllib.request.urlopen(f"http://127.0.0.1:{port_w}/", timeout=5) as r2:
                self.assertIn("text/html", r2.headers["Content-Type"])
                html = r2.read().decode("utf-8")
                self.assertIn("wecom-agent", html)
                self.assertIn("/v1/execute", html)
        finally:
            srv_d.shutdown()
            srv_d.server_close()
            srv_w.shutdown()
            srv_w.server_close()

    def test_concurrent_http_stress_100_requests_across_20_clients(self) -> None:
        agent, srv, port = self._start_server(enable_web_ui=True)
        base = f"http://127.0.0.1:{port}"

        def hit(i: int) -> tuple[int, bool]:
            if i % 3 == 0:
                req = urllib.request.Request(
                    f"{base}/v1/execute",
                    data=json.dumps({"action": "message.send", "params": {"target": "文件传输助手", "content": f"http-{i}"}}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
            elif i % 3 == 1:
                req = urllib.request.Request(f"{base}/api/sessions?limit=10", method="GET")
            else:
                req = urllib.request.Request(f"{base}/api/status", method="GET")
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                return resp.status, bool(body.get("ok"))

        try:
            t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
                outcomes = list(pool.map(hit, range(100)))
            elapsed = time.perf_counter() - t0

            self.assertEqual(len(outcomes), 100)
            self.assertTrue(all(st == 200 and ok for st, ok in outcomes))
            # 100 concurrent HTTP requests should finish rapidly (< 5s)
            self.assertLess(elapsed, 5.0, f"100 concurrent HTTP requests took {elapsed:.2f}s")

            # Verify every single message sent (i % 3 == 0 -> 34 msgs) persisted cleanly
            msgs = agent.messages(target="文件传输助手", limit=100)["data"]["messages"]
            contents = {m["content"] for m in msgs}
            for i in range(0, 100, 3):
                self.assertIn(f"http-{i}", contents)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_live_sse_real_time_event_stream_and_clean_disconnect(self) -> None:
        agent, srv, port = self._start_server(enable_web_ui=False)
        base = f"http://127.0.0.1:{port}"
        received_frames = []
        connected = threading.Event()

        def sse_reader() -> None:
            with urllib.request.urlopen(f"{base}/v1/events/stream", timeout=5) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if line == ": connected":
                        connected.set()
                    elif line.startswith("data: "):
                        received_frames.append(json.loads(line[len("data: "):]))
                        break

        try:
            agent.listen(["文件传输助手"])
            reader = threading.Thread(target=sse_reader, daemon=True)
            reader.start()
            self.assertTrue(connected.wait(timeout=3.0), "SSE client did not connect in time")

            # Trigger an incoming event through HTTP /v1/execute
            req = urllib.request.Request(
                f"{base}/v1/execute",
                data=json.dumps({"action": "message.send", "params": {"target": "文件传输助手", "content": "sse-live-ping"}}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            reader.join(timeout=3.0)
            self.assertEqual(len(received_frames), 1)
            self.assertEqual(received_frames[0]["message"]["content"], "sse-live-ping")
            self.assertEqual(received_frames[0]["chat"], "文件传输助手")
        finally:
            agent.stop()
            srv.shutdown()
            srv.server_close()

    def test_http_error_status_codes(self) -> None:
        _, srv, port = self._start_server(enable_web_ui=False, allow_external_write=False)
        base = f"http://127.0.0.1:{port}"
        try:
            # 400 on invalid JSON
            with self.assertRaises(urllib.error.HTTPError) as ctx1:
                req = urllib.request.Request(f"{base}/v1/execute", data=b"{bad json", method="POST")
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx1.exception.code, 400)
            ctx1.exception.close()

            # 403 on POLICY_BLOCKED
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                req = urllib.request.Request(
                    f"{base}/v1/execute",
                    data=json.dumps({"action": "message.send", "params": {"target": "文件传输助手", "content": "hi"}}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx2.exception.code, 403)
            ctx2.exception.close()

            # 404 on unknown route
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                urllib.request.urlopen(f"{base}/v1/does-not-exist", timeout=5)
            self.assertEqual(ctx3.exception.code, 404)
            ctx3.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_logo_media_upload_range_stream_and_local_ai_copilot(self) -> None:
        _, srv, port = self._start_server(enable_web_ui=True)
        base = f"http://127.0.0.1:{port}"
        try:
            # 1. Logo SVG served cleanly
            with urllib.request.urlopen(f"{base}/assets/logo.svg", timeout=5) as r_logo:
                self.assertIn("image/svg+xml", r_logo.headers["Content-Type"])
                self.assertIn(b"<svg", r_logo.read())

            # 2. Binary media upload & Range streaming playback
            sample_bytes = b"0123456789ABCDEF" * 4
            up_req = urllib.request.Request(
                f"{base}/api/upload",
                data=sample_bytes,
                headers={"X-Filename": "clip.mp4"},
                method="POST",
            )
            with urllib.request.urlopen(up_req, timeout=5) as r_up:
                up_body = json.loads(r_up.read().decode("utf-8"))
            self.assertTrue(up_body["ok"])
            self.assertEqual(up_body["data"]["kind"], "video")

            range_req = urllib.request.Request(f"{base}{up_body['data']['url']}", headers={"Range": "bytes=0-9"})
            with urllib.request.urlopen(range_req, timeout=5) as r_rng:
                self.assertEqual(r_rng.status, 206)
                self.assertEqual(r_rng.read(), b"0123456789")

            # 3. Local zero-key AI summarize & draft modes
            for mode in ("summarize", "draft"):
                ai_req = urllib.request.Request(
                    f"{base}/api/ai/run",
                    data=json.dumps({
                        "mode": mode,
                        "chat": "研發測試群",
                        "messages": [{"msg_type": "text", "content": "明天下午發版", "is_self": False, "time": "今天 10:00"}],
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ai_req, timeout=5) as r_ai:
                    ai_body = json.loads(r_ai.read().decode("utf-8"))
                self.assertTrue(ai_body["ok"])
                self.assertTrue(ai_body["data"]["text"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_listen_backlog_and_burst_connections_zero_rst(self) -> None:
        """Regression test for macOS accept-queue overflow (Errno 54 RST when request_queue_size=5)."""
        agent = WeComAgent(adapter="mock")
        srv = create_http_server(agent.bus, host="127.0.0.1", port=0, enable_web_ui=False)
        port = srv.server_address[1]
        self.assertGreaterEqual(srv.request_queue_size, 128)

        # 1. Queue 32 raw TCP connections BEFORE serve_forever() begins draining accept().
        #    With default request_queue_size=5 this deterministically overflows & resets/stalls on macOS.
        socks: list[socket.socket] = []
        server_started = False
        try:
            for _ in range(32):
                s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                s.sendall(b"GET /v1/health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                socks.append(s)

            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            server_started = True

            for s in socks:
                resp = s.recv(512)
                self.assertTrue(resp.startswith(b"HTTP/1.1 200"), f"Unexpected HTTP response: {resp[:80]!r}")
            for s in socks:
                s.close()
            socks.clear()

            # 2. 50-way synchronized barrier burst (200 total concurrent requests) -> 0 RSTs
            base = f"http://127.0.0.1:{port}"
            barrier = threading.Barrier(50)

            def worker(idx: int) -> list[int]:
                barrier.wait(timeout=5.0)
                codes: list[int] = []
                for step in range(4):
                    url = f"{base}/v1/health" if (idx + step) % 2 == 0 else f"{base}/v1/sessions?limit=5"
                    with urllib.request.urlopen(url, timeout=8) as r:
                        codes.append(r.status)
                        r.read()
                return codes

            with concurrent.futures.ThreadPoolExecutor(max_workers=50) as pool:
                nested = list(pool.map(worker, range(50)))
            flat = [c for sub in nested for c in sub]
            self.assertEqual(len(flat), 200)
            self.assertTrue(all(c == 200 for c in flat))
        finally:
            for s in socks:
                try:
                    s.close()
                except Exception:
                    pass
            if server_started:
                srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
