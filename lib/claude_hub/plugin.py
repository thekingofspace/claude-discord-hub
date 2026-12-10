"""The hook interface for host plugins: the only way to change what the hub does without editing the base.

A plugin is a .py file in the hub's plugins folder (plugins/ next to hub.py, or $CLAUDE_HUB_PLUGINS). Only the
process running the hub loads it. The file defines a subclass of Plugin (or a module-level `plugin` instance);
every hook is optional. A hook that raises is logged, the plugin is
disabled, and the hub carries on without it.

    from claude_hub import Plugin

    class ShopServer(Plugin):
        name = "shop-server"

        def sources(self):
            return {"all_messages": ["123456789012345678"]}          # the bot also watches this channel

        def on_event(self, event):
            if event.get("channel_id") == 123456789012345678:
                event["scope"] = "shop"                             # route it to the shop agent
            return event
"""


class Plugin:
    """Override the hooks you need. Each one receives plain dicts and returns them (or None to drop)."""

    name = None             # shown in status and logs; defaults to the class name

    def setup(self, hub):
        """Called once when the hub starts. `hub` is the running hub (record events with hub.record(dict))."""

    def on_event(self, event):
        """An incoming Discord message before routing: {kind ("dm" | "server"), text, reply_to, author, author_id,
        guild_id, channel_id, parent_id, mentioned, id}. Return it (changed or not), or None to drop it.
        Setting event["scope"] (and optionally event["agent"]) routes it there, past the agents' sources."""
        return event

    def on_send(self, payload):
        """An outgoing message before the hub sends it: {text, files, reply, channel, embed, scope, agent, label}.
        Return it (changed or not), or None to drop it."""
        return payload

    def sources(self):
        """Extra places the bot watches for the host: {"servers": [...], "channels": [...], "all_messages": [...]}.
        Agents still only hear what their own sources (or this plugin's routing) give them."""
        return {}

    def commands(self, hub, app_commands, discord):
        """Extra slash commands (discord.app_commands Commands) to add to the bot. Online hubs only."""
        return []
