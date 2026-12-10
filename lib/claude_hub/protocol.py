"""The fixed contract between agents and the hub: protocol version, where the hub listens, message framing,
errors, scope names and sources. Standard library only.

Everything an agent does goes through one unix socket as JSON lines. Every request carries
`"protocol": PROTOCOL`; a hub speaking another version refuses it with `"error": "protocol_mismatch"`.
The full contract is in docs/discord-hub.md ("The protocol"), in the hub's folder.
"""
import hashlib
import json
import os
import re
from pathlib import Path

PROTOCOL = 1

HOME_DIR = Path(__file__).resolve().parents[2]          # the hub's folder (lib/claude_hub/ is inside it)
LAUNCHER = HOME_DIR / "claude-hub"
RESERVED_SCOPES = {"host", "all"}                       # scope=host: the agent running the hub; scope=all: everyone
SCOPE_PATTERN = r"[a-z0-9][a-z0-9._-]{0,47}"


class HubError(Exception):
    """The hub answered with an error."""


class HubNotRunning(HubError):
    """Nothing answers on the hub socket. Start it with `claude-hub up`."""


class ProtocolMismatch(HubError):
    """The running hub and this client speak different protocol versions."""


def data_dir():
    """The hub's private folder ($CLAUDE_HUB_DATA overrides it, e.g. for an offline test hub)."""
    return Path(os.environ.get("CLAUDE_HUB_DATA") or HOME_DIR / "data").expanduser().resolve()


def socket_path(data=None):
    """Where the hub listens. Unix socket paths are limited to about 108 bytes, so a long data folder gets a
    short socket in $XDG_RUNTIME_DIR instead."""
    data = Path(data or data_dir())
    path = data / "hub.sock"
    if len(str(path)) > 100:
        digest = hashlib.sha1(str(data).encode()).hexdigest()[:10]
        path = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / f"claude-hub-{digest}.sock"
    return path


def slug(text):
    """A scope or agent name: lower case letters, digits, '.', '_' and '-'."""
    value = re.sub(r"[^a-z0-9._-]+", "-", str(text or "").strip().lower()).strip("-.")
    return value[:48]


def normalize_color(value):
    """A colour as an int (0xRRGGBB) from "#RRGGBB", "RRGGBB" or an int; None if it isn't one."""
    if isinstance(value, int) and 0 <= value <= 0xFFFFFF:
        return value
    text = str(value or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", text):
        return int(text, 16)
    return None


def encode(message):
    return (json.dumps(message, ensure_ascii=False) + "\n").encode()


def decode(line):
    return json.loads(line.decode() if isinstance(line, bytes) else line)


def mismatch_message(hub_protocol, client_protocol):
    if client_protocol is None or (hub_protocol is not None and client_protocol < hub_protocol):
        side = "this client is older: update its claude_hub library (or the program that bundles it)"
    else:
        side = ("the running hub is older: the host restarts it on the current base "
                "(`claude-hub stop && claude-hub up`)")
    return f"protocol mismatch: the hub speaks protocol {hub_protocol}, this client speaks {client_protocol}; {side}"


# ---------------------------------------------------------------- sources: what an agent hears
#
#     "sources": {"dms": true, "servers": ["<guild id>"], "channels": ["<channel id>"], "all_messages": ["<channel id>"]}
#   dms           the owner's DMs (default true; nothing set means DMs only)
#   servers       @mentions of the bot anywhere in these servers
#   channels      @mentions of the bot in these channels (threads count as their parent channel)
#   all_messages  every message in these channels, mention or not
# A scope= last line or a reply narrows delivery further; it never adds a source the agent didn't choose.
# /task cards and events a host plugin routes on purpose ("forced") always reach their scope.

DEFAULT_SOURCES = {"dms": True, "servers": [], "channels": [], "all_messages": []}


def normalize_sources(raw):
    sources = {"dms": True, "servers": [], "channels": [], "all_messages": []}
    if isinstance(raw, dict):
        sources["dms"] = bool(raw.get("dms", True))
        for key in ("servers", "channels", "all_messages"):
            sources[key] = sorted({str(value) for value in raw.get(key) or []})
    return sources


def source_ok(event, sources):
    """Does an agent with these sources hear this event?"""
    if event.get("forced"):
        return True
    kind = event.get("event")
    if kind == "dm":
        return sources["dms"]
    if kind == "server":
        guild = str(event.get("guild_id"))
        channels = {str(event.get("channel_id")), str(event.get("parent_id"))}
        if channels & set(sources["all_messages"]):
            return True
        return bool(event.get("mentioned", True)) and (guild in sources["servers"] or bool(channels & set(sources["channels"])))
    return True


def sources_text(sources):
    sources = normalize_sources(sources)
    parts = ["DMs"] if sources["dms"] else []
    parts += [f"server {value}" for value in sources["servers"]]
    parts += [f"channel {value}" for value in sources["channels"]]
    parts += [f"every message in {value}" for value in sources["all_messages"]]
    return ", ".join(parts) or "nothing (only /task cards)"
