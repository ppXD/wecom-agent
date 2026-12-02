"""Pattern 1 Rigorous Tests: Pure SDK, Single-Writer Lock Exclusivity, EventBus Backpressure, Policy Matrix & Perf."""

from __future__ import annotations

import concurrent.futures
import threading
import time
import unittest

from wecom_agent import (
    ChatMessage,
    ListenerEvent,
    MockAdapter,
    PolicyConfig,
    PolicyEngine,
    WeComAgent,
    register_adapter,
)
from wecom_agent.core.bus import EventBus


class _ConcurrencyTrackingAdapter(MockAdapter):
    """Instrumented adapter that verifies CommandBus NEVER allows concurrent UI access."""

    def __init__(self) -> None:
        super().__init__()
        self._probe_lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.total_calls = 0

    def _enter(self) -> None:
        with self._probe_lock:
            self.in_flight += 1
            self.total_calls += 1
            if self.in_flight > self.max_in_flight:
                self.max_in_flight = self.in_flight
        time.sleep(0.002)  # Simulate brief UI operation window

    def _exit(self) -> None:
        with self._probe_lock:
            self.in_flight -= 1

    def list_sessions(self, limit: int = 30, offset: int = 0):
        self._enter()
        try:
            return super().list_sessions(limit=limit, offset=offset)
        finally:
            self._exit()

    def send_message(self, content: str, target=None, dry_run: bool = False):
        self._enter()
        try:
            return super().send_message(content=content, target=target, dry_run=dry_run)
        finally:
            self._exit()


class TestPattern1SDK(unittest.TestCase):
    def test_single_writer_lock_under_30_concurrent_threads(self) -> None:
        adapter = _ConcurrencyTrackingAdapter()
        agent = WeComAgent(adapter=adapter)

        def worker(i: int) -> bool:
            if i % 2 == 0:
                res = agent.send(f"msg-{i}", target="文件传输助手")
            else:
                res = agent.sessions(limit=10)
            return bool(res["ok"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=30) as pool:
            results = list(pool.map(worker, range(60)))

        self.assertTrue(all(results))
        # Crucial invariant: single-writer CommandBus must strictly serialize all adapter calls
        self.assertEqual(adapter.max_in_flight, 1)
        self.assertEqual(adapter.in_flight, 0)
        self.assertEqual(adapter.total_calls, 60)

        # Verify all 30 sent messages arrived intact with zero lost writes
        msgs = agent.messages(target="文件传输助手", limit=100)["data"]["messages"]
        sent_contents = {m["content"] for m in msgs}
        for i in range(0, 60, 2):
            self.assertIn(f"msg-{i}", sent_contents)

    def test_middleware_ordering_short_circuit_and_error_isolation(self) -> None:
        agent = WeComAgent(adapter="mock")
        order = []

        @agent.middleware
        def mw1(action_id, params, next_fn):
            order.append("mw1:before")
            if params.get("block_me"):
                return {"ok": False, "action": action_id, "error": {"code": "CUSTOM_BLOCK", "message": "blocked"}}
            res = next_fn(action_id, params)
            order.append("mw1:after")
            return res

        @agent.middleware
        def mw2(action_id, params, next_fn):
            order.append("mw2:before")
            res = next_fn(action_id, params)
            order.append("mw2:after")
            return res

        res = agent.call("system.status")
        self.assertTrue(res["ok"])
        self.assertEqual(order, ["mw1:before", "mw2:before", "mw2:after", "mw1:after"])

        # Short-circuit test
        order.clear()
        blocked = agent.call("system.status", {"block_me": True})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "CUSTOM_BLOCK")
        self.assertEqual(order, ["mw1:before"])

    def test_event_bus_backpressure_and_dead_subscriber_pruning(self) -> None:
        eb = EventBus(max_history=50)
        slow_q = eb.subscribe()  # Never drained -> will fill at maxsize=100 and be pruned
        fast_q = eb.subscribe()
        fast_received = []

        def drain_fast() -> None:
            while len(fast_received) < 250:
                try:
                    fast_received.append(fast_q.get(timeout=2.0))
                except Exception:
                    break

        t = threading.Thread(target=drain_fast, daemon=True)
        t.start()

        for i in range(250):
            eb.publish(
                ListenerEvent(
                    event_id=f"evt_{i}",
                    type="message.received",
                    adapter="mock",
                    chat="test",
                    message=ChatMessage(index=i, msg_type="text", content=f"c-{i}"),
                )
            )
            if i % 25 == 0:
                time.sleep(0.002)

        t.join(timeout=3.0)
        self.assertEqual(len(fast_received), 250)
        # Bounded history prevents unbounded memory growth
        self.assertEqual(len(eb.recent(200)), 50)
        # Slow full queue was automatically pruned
        self.assertNotIn(slow_q, eb._subscribers)
        eb.unsubscribe(fast_q)

    def test_event_handler_exception_does_not_kill_dispatcher(self) -> None:
        agent = WeComAgent(adapter="mock")
        good_events = []

        @agent.on("message.received")
        def buggy_handler(ev):
            raise RuntimeError("boom inside user handler")

        @agent.on("message.received")
        def good_handler(ev):
            good_events.append(ev["message"]["content"])

        agent.listen(["文件传输助手"])
        agent.send("first", target="文件传输助手")
        agent.send("second", target="文件传输助手")
        for _ in range(30):
            if len(good_events) >= 2:
                break
            time.sleep(0.02)
        agent.stop()
        self.assertEqual(good_events, ["first", "second"])

    def test_policy_matrix_across_all_external_writes_and_destructive(self) -> None:
        # 1. force_dry_run forces dry_run=True even if caller sets dry_run=False
        agent_dry = WeComAgent(adapter="mock", force_dry_run=True)
        for act, params in [
            ("message.send", {"target": "文件传输助手", "content": "x", "dry_run": False}),
            ("message.send_image", {"target": "文件传输助手", "image_path": "/tmp/a.png", "dry_run": False}),
            ("message.send_files", {"target": "文件传输助手", "filepaths": ["/tmp/a.pdf"], "dry_run": False}),
            ("message.send_at", {"target": "文件传输助手", "at_members": ["Alice"], "content": "hi", "dry_run": False}),
            ("message.quote_reply", {"msg_index": 0, "content": "q", "dry_run": False}),
            ("message.forward", {"msg_index": 0, "targets": ["文件传输助手"], "dry_run": False}),
        ]:
            res = agent_dry.call(act, params)
            self.assertTrue(res["ok"], f"{act} failed: {res}")
            self.assertTrue(res["data"]["dry_run"], f"{act} was not forced dry_run")

        # 2. allow_external_write=False blocks all non-dry external writes
        agent_ro = WeComAgent(adapter="mock", allow_external_write=False)
        res = agent_ro.send("blocked", target="文件传输助手", dry_run=False)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "POLICY_BLOCKED")

        # 3. destructive recall requires BOTH allow_destructive=True AND confirm=True
        agent_d = WeComAgent(adapter="mock", allow_destructive=True)
        no_confirm = agent_d.call("message.recall", {"msg_index": 0, "confirm": False})
        self.assertFalse(no_confirm["ok"])
        self.assertEqual(no_confirm["error"]["code"], "POLICY_BLOCKED")
        yes_confirm = agent_d.call("message.recall", {"msg_index": 0, "confirm": True})
        self.assertTrue(yes_confirm["ok"])

    def test_command_bus_performance_benchmark(self) -> None:
        agent = WeComAgent(adapter="mock")
        n = 1000
        t0 = time.perf_counter()
        for _ in range(n):
            res = agent.call("session.list", {"limit": 5})
            self.assertTrue(res["ok"])
        elapsed_ms = (time.perf_counter() - t0) * 1000
        avg_ms = elapsed_ms / n
        # CommandBus + Policy + Audit overhead must be sub-millisecond (< 1.0ms/call)
        self.assertLess(avg_ms, 1.0, f"CommandBus overhead too slow: {avg_ms:.3f}ms/call")

    def test_custom_adapter_registration(self) -> None:
        class PlugAdapter(MockAdapter):
            @property
            def adapter_id(self) -> str:
                return "plug_test_im"

        register_adapter("plug_test_im", PlugAdapter)
        agent = WeComAgent(adapter="plug_test_im")
        self.assertEqual(agent.status()["adapter"], "plug_test_im")


if __name__ == "__main__":
    unittest.main()
