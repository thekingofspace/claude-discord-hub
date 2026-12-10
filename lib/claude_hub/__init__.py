"""claude_hub: talk to the shared Claude Discord hub from any agent or connector.

    from claude_hub import Client
    hub = Client()                         # identity from the nearest .claude/hub.json
    hub.send("Hello from my connector")
    for event in hub.events():             # every DM, mention or /task meant for this agent
        ...

Host plugins subclass claude_hub.Plugin. Standard library only. Guide: docs/discord-hub.md in the hub's folder.
"""
from .client import Client, Connection, Identity, find_hub_json, hub_running, resolve_identity, start_hub, stop_hub
from .plugin import Plugin
from .protocol import (DEFAULT_SOURCES, PROTOCOL, RESERVED_SCOPES, HubError, HubNotRunning, ProtocolMismatch, data_dir,
                       normalize_sources, slug, socket_path, source_ok, sources_text)

__all__ = [
    "Client", "Connection", "Identity", "Plugin", "find_hub_json", "hub_running", "resolve_identity", "start_hub",
    "stop_hub", "DEFAULT_SOURCES", "PROTOCOL", "RESERVED_SCOPES", "HubError", "HubNotRunning", "ProtocolMismatch",
    "data_dir", "normalize_sources", "slug", "socket_path", "source_ok", "sources_text",
]
