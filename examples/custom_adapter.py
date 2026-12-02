"""Example 2: Registering a custom IM Adapter into wecom-agent."""

from wecom_agent import MockAdapter, WeComAgent, register_adapter


class CustomFeishuAdapter(MockAdapter):
    @property
    def adapter_id(self) -> str:
        return "feishu_custom"

    @property
    def adapter_name(self) -> str:
        return "CustomFeishuAdapter (Demo)"


register_adapter("feishu_custom", CustomFeishuAdapter)

if __name__ == "__main__":
    agent = WeComAgent(adapter="feishu_custom")
    print("Registered adapter status:", agent.status()["data"]["adapter"])
