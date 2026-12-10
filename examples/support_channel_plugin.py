"""An example host plugin: copy it into plugins/ and set your channel id. The bot then reads every message in that
channel and routes it to the `support` agent."""
from claude_hub import Plugin

SUPPORT_CHANNEL = 123456789012345678        # your channel id


class SupportChannel(Plugin):
    name = "support-channel"

    def sources(self):
        return {"all_messages": [str(SUPPORT_CHANNEL)]}

    def on_event(self, event):
        if event.get("channel_id") == SUPPORT_CHANNEL:
            event["scope"] = "support"
        return event
