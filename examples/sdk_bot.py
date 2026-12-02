"""Example 1: Pure Python SDK bot with middleware & event decorator (NO Web UI required)."""

import time
from wecom_agent import WeComAgent

# Use adapter="mock" to try offline, or adapter="auto" for live macOS WeCom
agent = WeComAgent(
    adapter="mock",
    allowed_write_targets={"文件传输助手"},
)


@agent.middleware
def timing_and_guard(action_id, params, next_fn):
    res = next_fn(action_id, params)
    print(f"[Middleware] {action_id} -> ok={res['ok']} ({res['elapsed_ms']}ms)")
    return res


@agent.on("message.received")
def auto_reply(event):
    chat = event["chat"]
    content = event["message"]["content"]
    print(f"[Event] New message in {chat}: {content}")


if __name__ == "__main__":
    print("Sessions:", agent.sessions(limit=5)["data"])
    agent.listen(["文件传输助手"])
    agent.send("Hello via pure SDK!", target="文件传输助手")
    time.sleep(0.2)
    agent.stop()
