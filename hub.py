#!/usr/bin/env python3
"""The base Claude Discord hub: one Discord bot shared by every Claude Code agent on a machine.

THIS FILE IS THE BASE. It is one shared copy that nobody edits for a project. Customization lives in layers:
  - per agent: the project's .claude/hub.json (scope, label, colour, sources: which DMs, servers and channels it
    hears), sent to the hub every time the agent connects;
  - per host: plugins in plugins/*.py (claude_hub.Plugin subclasses), loaded only by the process running the hub.
    A plugin that fails is logged and disabled; the hub keeps running;
  - per machine: data/config.json (owner, allowed users, servers; never committed).
Bugs in the base are fixed here, once, by the host agent (the agent running the hub; `scope=host` reaches it).

The agents' side of the contract is the claude_hub library (lib/claude_hub; PROTOCOL there): JSON lines over a
unix socket. A client speaking another protocol version is refused with a message saying which side to update.
Everything under data/ is private to this file and may change between versions; agents never read it.

    claude-hub up                    start the hub as a detached daemon (the agent starting it becomes the host)
    claude-hub stop --confirm        stop it (host agent only); the owner can also use /stop in Discord
    claude-hub set-token             store the bot token once (hidden prompt); never printed
    hub.py run [--offline] [--detach]           what `up` runs; --offline is a test hub without Discord
    hub.py migrate <old bridge folder> [--import] [--install-shims]

Guide and protocol: docs/discord-hub.md
"""
import argparse
import asyncio
import fcntl
import getpass
import importlib.util
import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HOME_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOME_DIR / "lib"))
sys.path.insert(0, str(HOME_DIR))
from refactory import Refactory  # noqa: E402
from claude_hub.plugin import Plugin  # noqa: E402
from claude_hub.protocol import (DEFAULT_SOURCES, PROTOCOL, RESERVED_SCOPES, SCOPE_PATTERN, data_dir,  # noqa: E402
                                 encode, mismatch_message, normalize_color, normalize_sources, slug, socket_path,
                                 source_ok, sources_text)

# ---------------------------------------------------------------- settings and private files

DATA = data_dir()
DEFAULT_DATA = (HOME_DIR / "data").resolve()
CONFIG_FILE = Path(os.environ.get("CLAUDE_HUB_CONFIG") or DATA / "config.json").expanduser().resolve()
PLUGINS_DIR = Path(os.environ.get("CLAUDE_HUB_PLUGINS") or HOME_DIR / "plugins").expanduser().resolve()
TOKEN_ENV = "DISCORD_BOT_TOKEN"

DEFAULTS = {
    "presence": "Claude agents: DM me (last line scope=<project> for one)",
    "owner_id": None,           # the Discord user whose DMs reach the agents (or link one with a handshake)
    "servers": [],              # kept for old configs; the bot listens to a server only when an agent's sources name it
    "trusted_channels": [],     # channels whose members count as trusted
    "allowed_users": [],        # server members allowed to reach agents (empty: everyone where the bot listens)
    "token_env_file": None,     # optional shell file that exports DISCORD_BOT_TOKEN (sourced only to read it)
    "poll_seconds": 1.0,
    "mirror_agent_messages": True,  # show agent-to-agent messages to the owner as a small card (from -> to)
    "backlog_hours": 0,         # a scope's first listener gets the events sent to it before (0: all of them)
    "listening_grace_seconds": 120,
    "refactory_grant_minutes": 30,
    "helper_release_seconds": 120,          # a helper gone this long gives its job back to the queue
    "refactory_review_minutes": 10,
    "palette": ["#5865F2", "#3BA55C", "#FAA61A", "#ED4245", "#EB459E", "#1ABC9C", "#9B59B6", "#E67E22", "#3498DB",
                "#F1C40F", "#2ECC71", "#E91E63", "#00B0F4", "#A3BE8C", "#D08770", "#B48EAD"],
}


def load_settings():
    settings = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise SystemExit(f"{CONFIG_FILE} must contain a JSON object")
        settings.update(loaded)
    return settings


SETTINGS = load_settings()
SERVERS = {int(value) for value in SETTINGS["servers"] or []}
TRUSTED = {int(value) for value in SETTINGS["trusted_channels"] or []}
ALLOWED_USERS = {int(value) for value in SETTINGS["allowed_users"] or []}

INBOX = DATA / "inbox.jsonl"            # every event, one JSON line each; line n is seq n
CURSORS = DATA / "cursors"              # <scope>@<agent>: the last seq that agent acknowledged
OUTBOX = DATA / "outbox"
SENT = DATA / "sent"
ATTACHMENTS = DATA / "attachments"
DB_FILE = DATA / "hub.db"               # sent and received Discord message ids
AGENTS_FILE = DATA / "agents.json"
COLORS_FILE = DATA / "colors.json"
HOST_FILE = DATA / "host.json"
SCOPE_DEFAULTS = DATA / "scope_defaults"    # <scope>.json: sources for a scope whose agents send none
STATE_FILE = DATA / "state.json"        # the linked Discord owner (a user id)
CODE_FILE = DATA / "handshake_code"
TOKEN_FILE = DATA / "token"             # the bot token, 0600, written once by `claude-hub set-token`
PRESENCE_FILE = DATA / "presence.txt"
LOCK_FILE = DATA / "hub.lock"
PID_FILE = DATA / "hub.pid"
LOG_FILE = DATA / "hub.log"
OFFLINE_SENT = DATA / "offline_sent.jsonl"
REFACTORY_DIR = DATA / "refactory"      # shared notes, utilities and tools (see refactory.py)
HOST_NOTICES = DATA / "host_notices.json"
POLLS_FILE = DATA / "polls.json"
JOBS_FILE = DATA / "jobs.json"            # work handed to helper agents          # DiscordPoll questions: open, answered (waiting to be collected), done
GUIDE = HOME_DIR / "docs" / "discord-hub.md"
SOCKET = socket_path(DATA)

MAX_FILES = 10
CARD_TEXT_LIMIT = 3500          # Components V2 allow 4000 characters of text per message; the header needs some
CARD_TOTAL_LIMIT = 4000         # every text display in one message together
REPLY_QUOTE = 40                # characters of the answered message shown in a card's "replying to" line
REPLY_AUTHOR = 32               # characters of its author's name
PRESENCE_LIMIT = 128
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
SCOPE_LINE = re.compile(rf"^\s*scope\s*=\s*({SCOPE_PATTERN})(?:\s*/\s*({SCOPE_PATTERN}))?\s*$", re.IGNORECASE)
IS_COMPONENTS_V2 = 1 << 15
OTHER_LABEL = "Other (I'll type it)"     # every poll ends with it; choosing it asks the owner to type the answer
POLL_OPTIONS_MAX = 9                     # Discord allows 10 answers; Other takes the last one
POLL_ANSWER_LIMIT = 55
POLL_QUESTION_LIMIT = 300
MULTI_SETTLE_SECONDS = 4.0               # a multi-select poll is read this long after the owner's last vote


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(text):
    print(f"[{now()}] {text}", file=sys.stderr, flush=True)


def write_private(path, text):
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temp, path)


def read_json(path, default):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, json.JSONDecodeError):
        return default


def ensure_data_dirs():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder in (CURSORS, OUTBOX, SENT, ATTACHMENTS, SCOPE_DEFAULTS):
        folder.mkdir(mode=0o700, exist_ok=True)
    INBOX.touch(mode=0o600, exist_ok=True)


def owner_id():
    return read_json(STATE_FILE, {}).get("owner_id") or SETTINGS.get("owner_id")


@contextmanager
def hub_db():
    db = sqlite3.connect(DB_FILE, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("create table if not exists sent (message_id integer primary key, scope text, agent text, at real)")
        db.execute("create table if not exists received (message_id integer primary key, author text, text text, at real)")
        yield db
        db.commit()
    finally:
        db.close()


def remember_sent(message_id, scope, agent=None):
    if scope and message_id:
        with hub_db() as db:
            db.execute("insert or replace into sent values (?, ?, ?, ?)", (int(message_id), scope, agent, time.time()))


def sent_by(message_id):
    if not message_id:
        return None
    with hub_db() as db:
        row = db.execute("select scope, agent from sent where message_id = ?", (int(message_id),)).fetchone()
    return dict(row) if row else None


def remember_received(message_id, author, text):
    if message_id:
        with hub_db() as db:
            db.execute("insert or replace into received values (?, ?, ?, ?)", (int(message_id), author, text or "", time.time()))


def received(message_id):
    if not message_id:
        return None
    with hub_db() as db:
        row = db.execute("select author, text from received where message_id = ?", (int(message_id),)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- the bot token (never printed)

def token_source():
    """Where the token would come from, without reading it: "stored", "environment", "env_file" or None."""
    if TOKEN_FILE.exists() and TOKEN_FILE.stat().st_size > 0:
        return "stored"
    if os.environ.get(TOKEN_ENV, "").strip():
        return "environment"
    env_file = SETTINGS.get("token_env_file")
    if env_file and Path(env_file).expanduser().is_file():
        return "env_file"
    return None


def read_token():
    """The token for the bot connection: the stored file, then $DISCORD_BOT_TOKEN, then the optional env file
    (sourced in a child shell only to read the variable)."""
    source = token_source()
    if source == "stored":
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    if source == "environment":
        return os.environ[TOKEN_ENV].strip()
    if source == "env_file":
        path = str(Path(SETTINGS["token_env_file"]).expanduser())
        result = subprocess.run(["bash", "-c", f'. "$1" >/dev/null 2>&1; printf %s "${{{TOKEN_ENV}:-}}"', "_", path],
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip() or None
    return None


def looks_like_token(value):
    parts = value.split(".")
    return len(parts) == 3 and all(parts) and 50 <= len(value) <= 200 and re.fullmatch(r"[A-Za-z0-9_.\-]+", value)


def cmd_set_token(options):
    ensure_data_dirs()
    if TOKEN_FILE.exists() and TOKEN_FILE.stat().st_size > 0 and not options.replace:
        sys.exit("a bot token is already stored; it doesn't change. Pass --replace only if you mean to swap the bot.")
    if sys.stdin.isatty():
        value = getpass.getpass("Discord bot token (hidden): ").strip()
    else:
        value = sys.stdin.readline().strip()
    if not value:
        sys.exit("no token given; nothing stored")
    if not looks_like_token(value):
        sys.exit("that doesn't look like a Discord bot token (three dot-separated parts, 50 to 200 characters); "
                 "nothing stored")
    write_private(TOKEN_FILE, value + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    print(json.dumps({"stored": True, "length": len(value), "file_mode": "0600",
                      "note": "restart the hub (claude-hub stop --confirm, then claude-hub up) if it was running"}))


def cmd_token_status(options):
    print(json.dumps({"token": token_source() or "missing"}))


# ---------------------------------------------------------------- scopes: registry, colours, host, sources

def load_agents():
    return read_json(AGENTS_FILE, {})


def save_agents(agents):
    write_private(AGENTS_FILE, json.dumps(agents, indent=2))


def scope_defaults(scope):
    path = SCOPE_DEFAULTS / f"{scope}.json"
    return read_json(path, {}) if path.exists() else {}


def known_scopes():
    """{scope: label} for every scope the hub has seen (agents that connected, scopes with defaults)."""
    scopes = {}
    for info in load_agents().values():
        scopes.setdefault(info["scope"], info.get("label") or info["scope"])
    for path in SCOPE_DEFAULTS.glob("*.json"):
        scopes.setdefault(path.stem, read_json(path, {}).get("label") or path.stem)
    return dict(sorted(scopes.items()))


def effective_sources(scope, given):
    if given is not None:
        return normalize_sources(given)
    defaults = scope_defaults(scope)
    return normalize_sources(defaults["sources"]) if "sources" in defaults else dict(DEFAULT_SOURCES)


def scope_color(scope, override=None):
    """The scope's colour: its hub.json override, else the one assigned when it first registered."""
    if normalize_color(override) is not None:
        return normalize_color(override)
    colors = read_json(COLORS_FILE, {})
    if scope not in colors:
        palette = [normalize_color(value) for value in SETTINGS["palette"]]
        used = set(colors.values())
        colors[scope] = next((value for value in palette if value not in used), palette[len(colors) % len(palette)])
        write_private(COLORS_FILE, json.dumps(colors, indent=2))
    return colors[scope]


def load_host():
    return read_json(HOST_FILE, {}) or None


def set_host(scope, agent, label, by):
    host = {"scope": scope, "agent": agent, "label": label, "since": now(), "by": by}
    write_private(HOST_FILE, json.dumps(host, indent=2))
    return host


HOST_NOTICE = ("You are the host of the Claude Discord hub. `scope=host` messages reach you; you fix bugs in the base "
               "hub (once, in the hub's own folder) and run its plugins; you review refactory condition requests when "
               "reviews are on (`claude-hub refactory review`). You have full Refactory permission: read, write, "
               "remove, clear and set conditions on any item with no grant, no write lock and no review (the hub "
               "still logs it). Guide: {guide}")


def host_notice_due(scope, agent):
    """A host with no message history with the hub (first run, or a fresh scope) is told once that it is the host."""
    notified = read_json(HOST_NOTICES, [])
    key = f"{scope}/{agent}"
    if key in notified or (CURSORS / f"{scope}@{agent}").exists():
        return False
    write_private(HOST_NOTICES, json.dumps(notified + [key]))
    return True


def listening_now(info):
    grace = float(SETTINGS["listening_grace_seconds"])
    return bool(info.get("connected")) or time.time() - info.get("last_seen_ts", 0) < grace


def scopes_summary():
    """What /list and status show, per scope."""
    agents = load_agents()
    host = load_host() or {}
    summary = {}
    for scope, label in known_scopes().items():
        members = [info for info in agents.values() if info["scope"] == scope]
        given = next((info.get("sources") for info in members if info.get("sources") is not None), None)
        override = next((info.get("color") for info in members if info.get("color") is not None), None)
        summary[scope] = {
            "label": label,
            "color": f"#{scope_color(scope, override):06X}",
            "host": host.get("scope") == scope,
            "agents": {info.get("agent", "main"): ("listening" if listening_now(info) else f"last seen {info.get('last_seen')}")
                       for info in members},
            "helper": any(info.get("role") == "helper" for info in members),
            "hears": sources_text(effective_sources(scope, given)),
        }
    return summary


# ---------------------------------------------------------------- routing

def route_message(text, reply_to):
    """Where an incoming message goes, from its text and the message it replies to:
      last line scope=<name>[/<agent>]: that scope (scope=all: everyone, scope=host: the host agent);
      a reply to a message an agent sent: that agent's scope;
      anything else: the host agent (the owner's default; scope=all reaches everyone).
    Returns {scope, agent, text, routed_by} or {"unknown": name}."""
    lines = (text or "").rstrip().split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and (match := SCOPE_LINE.match(lines[-1])):
        name = slug(match.group(1))
        agent = slug(match.group(2)) if match.group(2) else None
        body = "\n".join(lines[:-1]).strip()
        if name == "all":
            return {"scope": None, "agent": None, "text": body, "routed_by": "scope_all"}
        if name == "host":
            return {"scope": "host", "agent": None, "text": body, "routed_by": "scope_host"}
        if name not in known_scopes():
            return {"unknown": name}
        return {"scope": name, "agent": agent, "text": body, "routed_by": "scope_line"}
    origin = sent_by(reply_to)
    if origin:
        return {"scope": origin["scope"], "agent": None, "text": (text or "").strip(), "routed_by": "reply"}
    return {"scope": "host", "agent": None, "text": (text or "").strip(), "routed_by": "default_host"}


def unknown_scope_hint(name):
    listed = ", ".join(f"`{scope}`" for scope in known_scopes()) or "none yet"
    return (f"No agent has the scope `{name}`. Known scopes: {listed}. End a message with `scope=<name>` on its own "
            f"last line for one agent, `scope=all` for every agent, `scope=host` for the agent running the hub. "
            f"/list shows them all.")


def subscriptions(extra=None):
    """The union of every agent's sources (and the plugins'): what the bot has to watch."""
    # opt-in only: the bot watches a server or channel only when an agent's sources (or a plugin) name it; the
    # config's servers/trusted_channels never make it listen anywhere by themselves
    watch = {"servers": set(), "channels": set(), "all_messages": set()}
    sources = [effective_sources(info["scope"], info.get("sources")) for info in load_agents().values()]
    sources += [normalize_sources(read_json(path, {}).get("sources")) for path in SCOPE_DEFAULTS.glob("*.json")]
    sources += [item for item in (extra or []) if isinstance(item, dict)]
    for item in sources:
        for key in watch:
            watch[key] |= {int(value) for value in item.get(key) or [] if str(value).isdigit()}
    return watch


def subscribers(entry):
    found = set()
    for info in load_agents().values():
        if entry.get("scope") not in (None, info["scope"]) or entry.get("agent") not in (None, info.get("agent")):
            continue
        if source_ok(entry, effective_sources(info["scope"], info.get("sources"))):
            found.add(info["scope"])
    return sorted(found)


# ---------------------------------------------------------------- message cards (Discord Components V2)

def attachment_names(files):
    names, seen = [], set()
    for index, file in enumerate(files):
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file).name) or f"file{index}"
        if name in seen:
            name = f"{index}_{name}"
        seen.add(name)
        names.append(name)
    return names


def embed_text(embed):
    if not isinstance(embed, dict):
        return ""
    parts = [f"**{embed['title']}**" if embed.get("title") else "", embed.get("description") or ""]
    parts += [f"**{field.get('name', '')}**\n{field.get('value', '')}" for field in embed.get("fields") or []]
    return "\n".join(part for part in parts if part)


def split_text(text, limit=CARD_TEXT_LIMIT):
    pieces = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > 0 else limit
        pieces.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        pieces.append(text)
    return pieces


def message_cards(label, agent, color, text, files=(), reply_info=None, embed=None):
    """One agent message as Components V2 payloads: a container in the scope's colour, a header naming the sender
    (and, for a reply, who and what it answers), the text, then the files (images as a gallery). Long text is
    split across several cards. Returns [{"flags", "components", "attachments": [(path, name)]}]."""
    body = "\n\n".join(part for part in (text or "", embed_text(embed)) if part.strip())
    header = f"**{label}** · `{agent}`"
    if reply_info:
        # kept short: the whole card (header + text) must stay within Discord's per-message text limit
        quoted = " ".join((reply_info.get("text") or "").split())
        quoted = (quoted[:REPLY_QUOTE] + "…") if len(quoted) > REPLY_QUOTE else quoted
        author = str(reply_info.get("author") or "")[:REPLY_AUTHOR]
        header += f"\n-# ↪ {author}" + (f": “{quoted}”" if quoted else "")
    pieces = split_text(body, min(CARD_TEXT_LIMIT, CARD_TOTAL_LIMIT - len(header) - 100)) or [""]
    names = attachment_names(files)
    cards = []
    for index, piece in enumerate(pieces):
        children = [{"type": 10, "content": header if index == 0 else f"**{label}** · `{agent}` (continued)"}]
        if piece:
            children.append({"type": 10, "content": piece})
        attachments = []
        if index == len(pieces) - 1 and files:
            pairs = list(zip(files, names))[:MAX_FILES]
            images = [(path, name) for path, name in pairs if Path(path).suffix.lower() in IMAGE_TYPES]
            others = [(path, name) for path, name in pairs if Path(path).suffix.lower() not in IMAGE_TYPES]
            if images:
                children.append({"type": 12, "items": [{"media": {"url": f"attachment://{name}"}} for _, name in images]})
            children += [{"type": 13, "file": {"url": f"attachment://{name}"}} for _, name in others]
            attachments = images + others
        cards.append({"flags": IS_COMPONENTS_V2, "components": [{"type": 17, "accent_color": color, "components": children}],
                      "attachments": attachments})
    return cards


def list_cards(summary=None):
    """/list: one container per scope in its colour (19 per message keeps within the 40-component limit)."""
    containers = []
    for scope, info in (summary or scopes_summary()).items():
        agents = ", ".join(f"`{name}` {state}" for name, state in info["agents"].items()) or "no agent has connected"
        role = ""
        if info.get("helper"):
            role = f"  ·  helper, {info.get('job') and 'busy: ' + info['job'] or 'idle'}"
        text = (f"**{info['label']}**{'  ·  **host**' if info['host'] else ''}{role}\n`scope={scope}` · colour {info['color']}\n"
                f"agents: {agents}\nhears: {info['hears']}")
        containers.append({"type": 17, "accent_color": normalize_color(info["color"]), "components": [{"type": 10, "content": text}]})
    if not containers:
        containers.append({"type": 17, "components": [{"type": 10, "content": "No agent has connected yet."}]})
    footer = {"type": 10, "content": "-# Last line `scope=<name>`: one agent · `scope=all`: every agent · "
                                     "`scope=host` or no scope line: the agent running the hub · reply to a card: its agent"}
    cards = []
    for start in range(0, len(containers), 19):
        components = containers[start:start + 19]
        if start + 19 >= len(containers):
            components = components + [footer]
        cards.append({"flags": IS_COMPONENTS_V2, "components": components, "attachments": []})
    return cards


def refactory_cards(items, reviews_on, paths=None):
    """/refactorylist: every item (id, title, kind, reason, condition, web paths, creator, date), 10 per card."""
    lines = []
    for entry in items:
        condition = f"\n-# condition: {entry['condition']}" if entry.get("condition") else ""
        tags = f" · {', '.join(entry['tags'])}" if entry.get("tags") else ""
        where = ""
        if paths is not None:
            linked = paths(entry["id"])
            where = " · web: " + (", ".join(f"`{path}`" for path in linked) if linked else "unlisted")
        lines.append(f"`{entry['id']}` **{entry['title']}** · {entry['kind']}{tags}\n{entry['reason']}\n"
                     f"-# by {entry['scope']}/{entry['agent']} · {entry['created'][:10]}{where}{condition}")
    if not lines:
        lines = ["The refactory is empty. Agents add notes, utilities and tools with `claude-hub refactory new`."]
    cards = []
    for start in range(0, len(lines), 10):
        page = lines[start:start + 10]
        title = f"**Refactory** · {len(items)} item{'s' if len(items) != 1 else ''}"
        if len(lines) > 10:
            title += f" · page {start // 10 + 1} of {(len(lines) + 9) // 10}"
        title += f"\n-# condition reviews {'on' if reviews_on else 'off'}"
        children = [{"type": 10, "content": title}] + [{"type": 10, "content": line[:1000]} for line in page]
        cards.append({"flags": IS_COMPONENTS_V2, "components": [{"type": 17, "accent_color": 0x8A8F98, "components": children}],
                      "attachments": []})
    return cards


def web_cards(lines, enabled):
    """/refactoryweb: the web as indented lines (topics, their when-lines and linked items), paged."""
    if not lines:
        lines = ["The web is empty. Agents add topics with `claude-hub refactory web add` and link items to them."]
    head = f"**Refactory web** · {'on' if enabled else 'off (agents use search instead)'}"
    pages, page, size = [], [], 0
    for line in lines:
        if page and size + len(line) > 3000:
            pages.append(page)
            page, size = [], 0
        page.append(line[:900])
        size += len(line) + 1
    pages.append(page)
    cards = []
    for number, chunk in enumerate(pages, 1):
        title = head + (f" · page {number} of {len(pages)}" if len(pages) > 1 else "")
        cards.append({"flags": IS_COMPONENTS_V2, "attachments": [], "components": [
            {"type": 17, "accent_color": 0x8A8F98, "components": [{"type": 10, "content": title},
                                                                 {"type": 10, "content": "\n".join(chunk)}]}]})
    return cards


def poll_header_card(record):
    """The card above a DiscordPoll: who asks (in the scope's colour), the question, what each option means."""
    lines = [f"**{record['label']}** · `{record['agent']}` asks:", f"**{record['question']}**"]
    described = [option for option in record["options"] if option.get("description")]
    if described:
        lines.append("\n".join(f"• **{option['label']}**: {option['description']}" for option in described))
    lines.append("-# Vote below" + (" (pick every one that applies, then wait a moment)" if record["multi"] else "")
                 + f". {OTHER_LABEL.split(' (')[0]} lets you type your own answer.")
    return {"flags": IS_COMPONENTS_V2, "attachments": [],
            "components": [{"type": 17, "accent_color": record["color"],
                            "components": [{"type": 10, "content": "\n".join(lines)[:3900]}]}]}


def poll_payload(record):
    """The native Discord poll (the raw API shape; discord.Poll builds the same)."""
    hours = max(1, min(768, int((record["timeout"] + 3599) // 3600)))
    answers = [option["label"] for option in record["options"]] + [OTHER_LABEL]
    return {"question": {"text": record["question"][:POLL_QUESTION_LIMIT]},
            "answers": [{"poll_media": {"text": text}} for text in answers],
            "allow_multiselect": bool(record["multi"]), "duration": hours, "layout_type": 1}


def other_prompt_card(record):
    return {"flags": IS_COMPONENTS_V2, "attachments": [],
            "components": [{"type": 17, "accent_color": record["color"], "components": [
                {"type": 10, "content": f"**{record['label']}** · `{record['agent']}`\nWhat's your other answer for: "
                                        f"**{record['question']}**?\n-# Your next message here is the answer."}]}]}


# ---------------------------------------------------------------- plugins (host only)

class Plugins:
    """Loads plugins/*.py and runs their hooks. A hook that raises disables its plugin; the hub carries on."""

    def __init__(self, hub):
        self.hub = hub
        self.active = []
        self.failed = []
        if not PLUGINS_DIR.is_dir():
            return
        for path in sorted(PLUGINS_DIR.glob("*.py")):
            if path.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(f"claude_hub_plugin_{path.stem}", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if isinstance(getattr(module, "plugin", None), Plugin):
                    found = [module.plugin]
                else:
                    found = [value() for value in vars(module).values() if isinstance(value, type) and
                             issubclass(value, Plugin) and value is not Plugin and value.__module__ == module.__name__]
                for plugin in found:
                    plugin.name = plugin.name or type(plugin).__name__
                    self.active.append(plugin)
                    log(f"plugin loaded: {plugin.name} ({path.name})")
            except Exception:
                self.failed.append({"plugin": path.name, "hook": "load", "error": traceback.format_exc(limit=3)})
                log(f"plugin {path.name} failed to load and is disabled:\n{traceback.format_exc()}")

    def fail(self, plugin, hook):
        if plugin in self.active:
            self.active.remove(plugin)
        problem = traceback.format_exc(limit=3)
        self.failed.append({"plugin": plugin.name, "hook": hook, "error": problem})
        log(f"plugin {plugin.name} raised in {hook} and is disabled:\n{traceback.format_exc()}")
        host = load_host() or {}
        self.hub.record({"event": "plugin_failed", "scope": host.get("scope"), "agent": host.get("agent"),
                         "plugin": plugin.name, "hook": hook, "error": problem[-1500:]})

    def call(self, hook, value):
        """Pass value through every plugin's hook; None from any of them drops it."""
        for plugin in list(self.active):
            try:
                value = getattr(plugin, hook)(value)
            except Exception:
                self.fail(plugin, hook)
                continue
            if value is None:
                return None
        return value

    def each(self, hook, *args):
        results = []
        for plugin in list(self.active):
            try:
                results.append(getattr(plugin, hook)(*args))
            except Exception:
                self.fail(plugin, hook)
        return results

    def names(self):
        return [plugin.name for plugin in self.active]


# ---------------------------------------------------------------- the hub (shared by the Discord bot and the test hub)

class Listener:
    def __init__(self, key, scope, agent, sources):
        self.key, self.scope, self.agent, self.sources = key, scope, agent, sources


class Hub:
    def __init__(self, offline=False):
        self.offline = offline
        self.ipc_loop = None
        self.ipc_server = None
        self.ipc_listeners = {}             # writer -> Listener
        self.head = len(INBOX.read_bytes().splitlines()) if INBOX.exists() else 0
        self.started = now()
        self.plugins = None
        self.refactory = Refactory(REFACTORY_DIR, float(SETTINGS["refactory_grant_minutes"]),
                                   float(SETTINGS["refactory_review_minutes"]), log=log)
        self.polls = read_json(POLLS_FILE, {})
        self.poll_timers = {}
        self.jobs = read_json(JOBS_FILE, {})

    # -------------------------------------------- events

    def record(self, entry):
        """Store one event in the inbox (before anything else), then push it to the agents that hear it."""
        entry.setdefault("at", now())
        entry.setdefault("scope", None)
        entry.setdefault("routed_by", "status")
        if entry.get("event") in ("dm", "server"):
            entry["subscribers"] = subscribers(entry)
            remember_received(entry.get("id"), entry.get("author"), entry.get("text"))
        self.head += 1
        entry["seq"] = self.head
        with INBOX.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
        if self.ipc_loop is not None:
            try:
                self.ipc_loop.call_soon_threadsafe(self.push, entry)
            except RuntimeError:
                pass
        return entry

    def push(self, entry):
        for writer, listener in list(self.ipc_listeners.items()):
            if self.hears(entry, listener):
                try:
                    writer.write(encode({"op": "event", "seq": entry["seq"], "event": entry}))
                except Exception:
                    self.ipc_listeners.pop(writer, None)

    @staticmethod
    def hears(entry, listener):
        if entry.get("event") == "agent_message" and entry.get("from") == f"{listener.scope}/{listener.agent}":
            return False                      # your own message to every agent doesn't come back to you
        if entry.get("scope") not in (None, listener.scope):
            return False
        if entry.get("agent") not in (None, listener.agent):
            return False
        return source_ok(entry, listener.sources)

    def entries_after(self, seq):
        with INBOX.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if number > seq and line.strip():
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    entry.setdefault("seq", number)
                    yield entry

    # -------------------------------------------- agents

    def register(self, message, listening=False):
        scope = slug(message.get("scope"))
        if not scope:
            raise ValueError("no scope")
        if scope in RESERVED_SCOPES:
            raise ValueError(f"`{scope}` is a reserved scope")
        agent = slug(message.get("agent") or "main") or "main"
        key = f"{scope}/{agent}"
        agents = load_agents()
        info = agents.get(key, {"first_seen": now()})
        info.update(scope=scope, agent=agent, label=message.get("label") or info.get("label") or scope,
                    cwd=message.get("cwd"), pid=message.get("pid"), last_seen=now(), last_seen_ts=time.time())
        if message.get("sources") is not None:
            info["sources"] = normalize_sources(message["sources"])
        if message.get("role") in ("agent", "helper"):
            info["role"] = message["role"]
        info.setdefault("role", "agent")
        info["color"] = normalize_color(message.get("color"))
        if listening:
            info["connected"] = True
        agents[key] = info
        save_agents(agents)
        scope_color(scope, info["color"])
        return key, info

    def disconnect(self, writer):
        listener = self.ipc_listeners.pop(writer, None)
        if listener and listener.key not in {item.key for item in self.ipc_listeners.values()}:
            agents = load_agents()
            if listener.key in agents:
                agents[listener.key].update(connected=False, last_seen=now(), last_seen_ts=time.time())
                save_agents(agents)

    def caller_is_host(self, message):
        host = load_host()
        return not host or slug(message.get("scope")) == host["scope"]

    def is_host(self, message):
        """True only for the actual host agent's scope (an unset host doesn't count)."""
        host = load_host()
        return bool(host) and slug(message.get("scope")) == host["scope"]

    def announce_host(self, host):
        if host and host_notice_due(host["scope"], host["agent"]):
            self.record({"event": "host_notice", "scope": host["scope"], "agent": host["agent"], "routed_by": "host",
                         "text": HOST_NOTICE.format(guide=GUIDE)})

    def start_cursor(self, scope, agent):
        """Where a listener starts. A known agent carries on from its cursor; a new agent of a scope someone already
        listens for starts where they are; the very first agent of a scope gets the events sent to that scope."""
        path = CURSORS / f"{scope}@{agent}"
        if path.exists():
            return int(path.read_text().strip() or 0), False
        others = [int(item.read_text().strip() or 0) for item in CURSORS.glob(f"{scope}@*")]
        if others:
            return max(others), False
        return self.head, True

    def save_cursor(self, scope, agent, seq):
        path = CURSORS / f"{scope}@{agent}"
        old = int(path.read_text().strip() or 0) if path.exists() else 0
        write_private(path, str(max(old, int(seq))))

    def snapshot(self):
        agents = load_agents()
        return {"ok": True, "pid": os.getpid(), "protocol": PROTOCOL, "offline": self.offline, "started": self.started,
                "host": load_host(), "scopes": self.scopes_with_jobs(), "token": token_source() or "missing",
                "agents": {key: {"label": info.get("label"), "color": f"#{scope_color(info['scope'], info.get('color')):06X}",
                                 "hears": sources_text(effective_sources(info["scope"], info.get("sources"))),
                                 "connected": listening_now(info), "last_seen": info.get("last_seen"), "cwd": info.get("cwd")}
                           for key, info in agents.items()},
                "listening": sorted({item.key for item in self.ipc_listeners.values()}),
                "helpers": {key: {"busy": self.helper_job(key), "listening": listening_now(info)}
                            for key, info in agents.items() if info.get("role") == "helper"},
                "jobs_queued": [job["job"] for job in self.jobs.values() if job["status"] == "queued"],
                "plugins": self.plugins.names() if self.plugins else [],
                "plugin_failures": [{k: v for k, v in item.items() if k != "error"} for item in (self.plugins.failed if self.plugins else [])],
                "queued_to_send": len(list(OUTBOX.glob("*.json")))}

    # -------------------------------------------- IPC

    async def start_ipc(self):
        self.ipc_loop = asyncio.get_running_loop()
        SOCKET.unlink(missing_ok=True)
        self.ipc_server = await asyncio.start_unix_server(self.ipc_client, path=str(SOCKET))
        os.chmod(SOCKET, 0o600)
        agents = load_agents()
        for info in agents.values():
            info["connected"] = False
        save_agents(agents)

    async def ipc_client(self, reader, writer):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    message = json.loads(line.decode())
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                try:
                    reply = await self.ipc_dispatch(writer, message)
                except Exception as problem:
                    log(f"request {message.get('op')!r} failed:\n{traceback.format_exc()}")
                    reply = {"ok": False, "error": f"{type(problem).__name__}: {problem}"}
                if reply is not None:
                    writer.write(encode(reply))
                    await writer.drain()
        except Exception:
            pass
        finally:
            self.disconnect(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def ipc_dispatch(self, writer, message):   # not `dispatch`: discord.Client uses that name for its events
        if message.get("protocol") != PROTOCOL:
            return {"ok": False, "error": "protocol_mismatch", "hub_protocol": PROTOCOL,
                    "client_protocol": message.get("protocol"), "message": mismatch_message(PROTOCOL, message.get("protocol"))}
        handler = getattr(self, f"op_{message.get('op')}", None)
        if handler is None:
            return {"ok": False, "error": f"unknown op {message.get('op')!r}"}
        try:
            return await handler(writer, message)
        except ValueError as problem:
            return {"ok": False, "error": str(problem)}

    async def op_hello(self, writer, message):
        key, _ = self.register(message)
        return {"ok": True, "key": key}

    async def op_status(self, writer, message):
        if message.get("scope"):
            self.register(message)
        return self.snapshot()

    async def op_listen(self, writer, message):
        key, info = self.register(message, listening=True)
        listener = Listener(key, info["scope"], info["agent"], effective_sources(info["scope"], info.get("sources")))
        cursor, first = self.start_cursor(listener.scope, listener.agent)
        if first:
            self.save_cursor(listener.scope, listener.agent, cursor)
        writer.write(encode({"ok": True, "key": key, "cursor": cursor, "head": self.head}))
        hours = float(SETTINGS["backlog_hours"])
        cutoff = time.time() - hours * 3600 if hours > 0 else None
        for entry in self.entries_after(0 if first else cursor):
            if first:
                # a scope's very first agent gets only what was sent to that scope by name
                if entry.get("scope") != listener.scope:
                    continue
                if cutoff is not None and datetime.fromisoformat(entry.get("at")).timestamp() < cutoff:
                    continue
            if self.hears(entry, listener):
                writer.write(encode({"op": "event", "seq": entry["seq"], "event": entry}))
        self.ipc_listeners[writer] = listener
        await writer.drain()
        return None

    async def op_ack(self, writer, message):
        listener = self.ipc_listeners.get(writer)
        if listener is None:
            return {"ok": False, "error": "ack outside a listen"}
        self.save_cursor(listener.scope, listener.agent, int(message.get("seq") or 0))
        return {"ok": True, "op": "acked", "seq": message.get("seq")}

    async def op_send(self, writer, message):
        key, info = self.register(message)
        payload = message.get("payload") or {}
        files = [str(file) for file in payload.get("files") or []]
        missing = [file for file in files if not Path(file).is_file()]
        if missing:
            raise ValueError("missing files: " + ", ".join(missing))
        if len(files) > MAX_FILES:
            raise ValueError(f"at most {MAX_FILES} files per message")
        if not ((payload.get("text") or "").strip() or files or payload.get("embed")):
            raise ValueError("nothing to send: give text, files or an embed")
        item = {"text": payload.get("text") or "", "files": files, "reply": payload.get("reply"),
                "channel": payload.get("channel"), "embed": payload.get("embed"), "scope": info["scope"],
                "agent": info["agent"], "label": info["label"], "color": scope_color(info["scope"], info.get("color"))}
        name = f"{time.time_ns()}.json"
        write_private(OUTBOX / name, json.dumps(item, ensure_ascii=False))
        return {"ok": True, "id": name}

    async def op_claim_host(self, writer, message):
        key, info = self.register(message)
        host = load_host()
        if host and host["scope"] != info["scope"]:
            raise ValueError(f"{host['label']} (scope={host['scope']}) is the host; it can pass it on with "
                             f"`claude-hub host --transfer <scope>`, or the owner with /host")
        host = set_host(info["scope"], info["agent"], info["label"], by=key)
        self.record({"event": "host_changed", "host": host})
        self.announce_host(host)
        return {"ok": True, "host": host}

    async def op_transfer_host(self, writer, message):
        key, _ = self.register(message)
        if not self.caller_is_host(message):
            raise ValueError("only the host agent can pass host on (the owner can use /host)")
        return {"ok": True, "host": self.transfer_host(message.get("to"), by=key)}

    def transfer_host(self, scope, by):
        scope = slug(scope)
        if scope not in known_scopes():
            raise ValueError(unknown_scope_hint(scope))
        members = [info for info in load_agents().values() if info["scope"] == scope]
        members.sort(key=lambda info: (not info.get("connected"), -info.get("last_seen_ts", 0)))
        agent = members[0]["agent"] if members else "main"
        host = set_host(scope, agent, known_scopes()[scope], by=by)
        log(f"host passed to {scope}/{agent} by {by}")
        self.record({"event": "host_changed", "host": host})
        self.announce_host(host)
        return host

    async def op_presence(self, writer, message):
        if message.get("reset"):
            PRESENCE_FILE.unlink(missing_ok=True)
        elif message.get("text") is not None:
            write_private(PRESENCE_FILE, str(message["text"]).strip()[:PRESENCE_LIMIT])
        return {"ok": True, "presence": read_presence()}

    async def op_handshake(self, writer, message):
        state = read_json(STATE_FILE, {})
        for key in ("owner_id", "owner_name", "linked_at"):
            state.pop(key, None)
        write_private(STATE_FILE, json.dumps(state, indent=2))
        code = "link-" + secrets.token_hex(4)
        write_private(CODE_FILE, code)
        return {"ok": True, "code": code}

    async def op_stop(self, writer, message):
        if not message.get("confirm"):
            raise ValueError("stopping the hub needs confirm (claude-hub stop --confirm)")
        if not self.caller_is_host(message):
            raise ValueError("only the host agent can stop the hub (the owner can use /stop)")
        who = f"{message.get('scope')}/{message.get('agent')}" if message.get("scope") else "a local command"
        self.ipc_loop.call_later(0.2, lambda: asyncio.ensure_future(self.shutdown(f"stopped by {who}")))
        return {"ok": True, "pid": os.getpid(), "stopping": True}

    # -------------------------------------------- the refactory

    def rf_caller(self, message):
        key, info = self.register(message)
        return key, info, self.is_host(message)

    async def op_rf_new(self, writer, message):
        key, info, _ = self.rf_caller(message)
        web_path = message.get("web")
        if web_path:
            self.refactory._node(self.refactory.web_load(), web_path)     # the node must exist before the item is made
        entry, grant = self.refactory.new(key, info["scope"], info["agent"], message.get("title"), message.get("kind"),
                                          message.get("reason"), message.get("tags"))
        if web_path:
            self.refactory.web_link(key, web_path, entry["id"])
            entry = {**entry, "web": self.refactory.item_paths(entry["id"])}
        return {"ok": True, "item": entry, "grant": grant}

    # the web: a map over the items (see refactory.py); agents add nodes and links, the host/owner/creator remove them

    async def op_rf_web_show(self, writer, message):
        self.rf_caller(message)
        return {"ok": True, **self.refactory.web_show(message.get("path"), message.get("depth") or 1)}

    async def op_rf_web_find(self, writer, message):
        self.rf_caller(message)
        return {"ok": True, **self.refactory.web_find(message.get("text"), message.get("limit") or 5)}

    async def op_rf_web_add(self, writer, message):
        key, _, _ = self.rf_caller(message)
        return {"ok": True, "node": self.refactory.web_add(key, message.get("path"), message.get("title"),
                                                           message.get("when"), message.get("keywords") or [],
                                                           message.get("parents") or [])}

    async def op_rf_web_link(self, writer, message):
        key, _, _ = self.rf_caller(message)
        return {"ok": True, "node": self.refactory.web_link(key, message.get("path"), message.get("id"))}

    async def op_rf_web_unlink(self, writer, message):
        key, _, host = self.rf_caller(message)
        return {"ok": True, "node": self.refactory.web_unlink(key, message.get("path"), message.get("id"), is_host=host)}

    async def op_rf_web_remove(self, writer, message):
        key, _, host = self.rf_caller(message)
        return {"ok": True, "removed": self.refactory.web_remove(key, message.get("path"), bool(message.get("recursive")),
                                                                 is_host=host)}

    async def op_rf_web_toggle(self, writer, message):
        key, _, host = self.rf_caller(message)
        if message.get("on") is not None:
            if not host:
                raise ValueError("only the host agent (or the owner with /refactoryweb) turns the web on or off")
            self.refactory.web_toggle(bool(message["on"]), by=key)
        return {"ok": True, "enabled": self.refactory.web_enabled()}

    async def op_rf_search(self, writer, message):
        self.rf_caller(message)
        items = self.refactory.search(message.get("text"), message.get("kind"), message.get("tag"), message.get("creator"))
        return {"ok": True, "items": items, "reviews": self.refactory.reviews_on()}

    async def op_rf_get(self, writer, message):
        key, info, host = self.rf_caller(message)
        if host:
            # the host has full refactory permission: no grant, no write lock, no review (still logged)
            entry = self.refactory.item(message.get("id"))
            log(f"refactory host access {entry['id']} by {key}")
            return {"ok": True, "grant": {"grant": "host", "id": entry["id"], "agent_key": key, "mode": "host",
                                          "path": entry["path"], "condition": entry.get("condition"), "expires": None}}
        host_info = load_host()
        ready = bool(host_info) and listening_now(load_agents().get(f"{host_info['scope']}/{host_info['agent']}", {}))
        result = self.refactory.request(key, message.get("id"), message.get("mode") or "read", message.get("reason"), ready)
        if "pending" in result:
            request = result["pending"]
            self.record({"event": "refactory_review", "scope": host_info["scope"], "agent": host_info["agent"],
                         "routed_by": "host", "request": request["request"], "item": request["id"],
                         "title": request["title"], "condition": request["condition"], "requester": key,
                         "mode": request["mode"], "reason": request["reason"],
                         "text": f"{key} asks to {request['mode']} {request['id']} “{request['title']}”. Condition: "
                                 f"“{request['condition']}”. Their reason: “{request['reason']}”. Answer with "
                                 f"`claude-hub refactory review {request['request']} --allow|--deny \"why\"`."})
        return {"ok": True, **result}

    async def op_rf_request(self, writer, message):
        key, _, _ = self.rf_caller(message)
        return {"ok": True, "request": self.refactory.request_status(key, message.get("request"))}

    async def op_rf_review(self, writer, message):
        key, _, host = self.rf_caller(message)
        if not host:
            raise ValueError("only the host agent reviews refactory requests")
        request = self.refactory.review(message.get("request"), bool(message.get("allow")), message.get("why"), key)
        requester_scope, requester_agent = request["agent_key"].split("/", 1)
        self.record({"event": "refactory_reviewed", "scope": requester_scope, "agent": requester_agent,
                     "routed_by": "review", "request": request["request"], "item": request["id"],
                     "status": request["status"], "why": request.get("why")})
        return {"ok": True, "request": request}

    async def op_rf_release(self, writer, message):
        key, _, _ = self.rf_caller(message)
        return {"ok": True, "released": self.refactory.release(key, message.get("id"))}

    async def op_rf_update(self, writer, message):
        key, info, host = self.rf_caller(message)
        entry = self.refactory.update(key, info["scope"], message.get("id"), message.get("title"), message.get("reason"),
                                      message.get("tags"), is_host=host)
        return {"ok": True, "item": entry}

    async def op_rf_condition(self, writer, message):
        key, info, host = self.rf_caller(message)
        entry = self.refactory.set_condition(key, info["scope"], message.get("id"),
                                             None if message.get("clear") else message.get("text"), is_host=host)
        return {"ok": True, "item": entry}

    async def op_rf_delete(self, writer, message):
        key, info, host = self.rf_caller(message)
        return {"ok": True, "deleted": self.refactory.delete(key, info["scope"], message.get("id"), is_host=host, force=host)}

    async def op_rf_clear(self, writer, message):
        key, _, host = self.rf_caller(message)
        if not host:
            raise ValueError("only the host agent can clear the refactory (the owner can use /refactoryclear)")
        if not message.get("confirm"):
            raise ValueError("clearing the refactory needs confirm (claude-hub refactory clear --confirm)")
        return {"ok": True, "cleared": self.refactory.clear(by=key)}

    async def op_rf_reviews(self, writer, message):
        key, _, host = self.rf_caller(message)
        if message.get("on") is not None:
            if not host:
                raise ValueError("only the host agent (or the owner with /refactoryconditions) turns reviews on or off")
            self.refactory.set_reviews(bool(message["on"]), by=key)
        return {"ok": True, "reviews": self.refactory.reviews_on()}

    # -------------------------------------------- DiscordPoll: ask the owner, wait for the vote

    def save_polls(self):
        cutoff = time.time() - 86400
        self.polls = {key: record for key, record in self.polls.items()
                      if record["status"] in ("posting", "open", "other") or record["created_ts"] > cutoff}
        write_private(POLLS_FILE, json.dumps(self.polls, indent=2, ensure_ascii=False))

    async def op_poll_start(self, writer, message):
        key, info = self.register(message)
        question = " ".join(str(message.get("question") or "").split())
        if not question:
            raise ValueError("a poll needs a question")
        if len(question) > POLL_QUESTION_LIMIT:
            raise ValueError(f"keep the question under {POLL_QUESTION_LIMIT} characters")
        options = []
        for raw in message.get("options") or []:
            option = raw if isinstance(raw, dict) else {"label": raw}
            label = " ".join(str(option.get("label") or "").split())
            if not label:
                raise ValueError("every option needs a label")
            if len(label) > POLL_ANSWER_LIMIT:
                raise ValueError(f"option “{label[:20]}…” is over Discord's {POLL_ANSWER_LIMIT} characters")
            if label.lower().startswith("other"):
                raise ValueError("leave Other out: every poll ends with it")
            options.append({"label": label, "description": " ".join(str(option.get("description") or "").split())[:200]})
        if not options:
            raise ValueError("a poll needs at least one option")
        if len(options) > POLL_OPTIONS_MAX:
            raise ValueError(f"at most {POLL_OPTIONS_MAX} options (Discord allows 10 answers and Other is always the last)")
        if len({option["label"].lower() for option in options}) != len(options):
            raise ValueError("options must differ")
        timeout = max(10.0, min(float(message.get("timeout") or 1800), 7 * 86400))
        poll_id = f"pl-{secrets.token_hex(4)}"
        record = {"poll": poll_id, "agent_key": key, "scope": info["scope"], "agent": info["agent"], "label": info["label"],
                  "color": scope_color(info["scope"], info.get("color")), "question": question, "options": options,
                  "multi": bool(message.get("multi")), "channel": message.get("channel"), "timeout": timeout,
                  "created_ts": time.time(), "deadline_ts": time.time() + timeout, "status": "posting",
                  "messages": {}, "votes": {}, "result": None}
        self.polls[poll_id] = record
        self.save_polls()
        asyncio.ensure_future(self.open_poll(record))
        log(f"poll {poll_id} from {key}: {question}")
        return {"ok": True, "poll": poll_id}

    async def op_poll_result(self, writer, message):
        key, _ = self.register(message)
        record = self.polls.get(str(message.get("poll")))
        if record is None or record["agent_key"] != key:
            raise ValueError(f"no poll {message.get('poll')} of yours")
        return {"ok": True, "status": record["status"], "result": record["result"], "poll": record["poll"],
                "error": record.get("error"), "messages": record["messages"]}

    async def open_poll(self, record):
        try:
            await self.post_poll(record)
            record["status"] = "open"
        except Exception as problem:
            log(f"poll {record['poll']} couldn't be posted:\n{traceback.format_exc()}")
            record.update(status="failed", error=repr(problem))
        self.save_polls()

    def poll_for_message(self, message_id):
        return next((record for record in self.polls.values()
                     if record["messages"].get("poll") == message_id and record["status"] == "open"), None)

    def vote_allowed(self, user_id):
        owner = owner_id()
        if owner is None and not ALLOWED_USERS:
            return True
        return user_id == owner or user_id in ALLOWED_USERS

    async def poll_vote(self, message_id, user_id, answer_index, added=True):
        """A vote on a poll message (answer_index counts from 1, in the poll's order)."""
        record = self.poll_for_message(message_id)
        if record is None or not self.vote_allowed(user_id):
            return False
        votes = set(record["votes"].get(str(user_id), []))
        (votes.add if added else votes.discard)(int(answer_index))
        record["votes"][str(user_id)] = sorted(votes)
        self.save_polls()
        if not record["multi"]:
            await self.finish_poll(record, user_id)
            return True
        timer = self.poll_timers.pop(record["poll"], None)
        if timer:
            timer.cancel()
        self.poll_timers[record["poll"]] = self.ipc_loop.call_later(
            MULTI_SETTLE_SECONDS, lambda: asyncio.ensure_future(self.finish_poll(record, user_id)))
        return True

    async def finish_poll(self, record, user_id):
        if record["status"] != "open":
            return
        labels = [option["label"] for option in record["options"]] + [OTHER_LABEL]
        picked = [labels[index - 1] for index in record["votes"].get(str(user_id), []) if 0 < index <= len(labels)]
        if not picked:
            return
        record["voter_id"] = user_id
        await self.remove_poll_messages(record, ("header", "poll"))
        choices = [label for label in picked if label != OTHER_LABEL]
        if OTHER_LABEL in picked:
            record["status"] = "other"
            record["partial"] = choices
            record["messages"]["prompt"] = await self.post_prompt(record)
            self.save_polls()
            return
        self.close_poll(record, choices)

    def close_poll(self, record, choices, text=None):
        result = {"poll": record["poll"], "question": record["question"], "choices": choices,
                  "choice": choices[0] if choices else ("Other" if text is not None else None),
                  "voter": str(record.get("voter_id")), "waited_s": round(time.time() - record["created_ts"], 1)}
        if text is not None:
            result.update(choices=choices + ["Other"], text=text)
        record.update(status="answered", result=result)
        self.save_polls()
        log(f"poll {record['poll']} answered: {result['choices']}")

    async def poll_other_reply(self, channel, author_id, text, reply_to=None):
        """The owner's typed answer after choosing Other: the next message in the poll's place (or a reply to the
        prompt). Returns True when the message was that answer (so it isn't routed to the agents)."""
        for record in self.polls.values():
            if record["status"] != "other" or not self.vote_allowed(author_id):
                continue
            if reply_to and reply_to == record["messages"].get("prompt") or record.get("place") == channel:
                await self.remove_poll_messages(record, ("prompt",))
                self.close_poll(record, record.get("partial") or [], text=text or "")
                return True
        return False

    async def remove_poll_messages(self, record, which):
        for name in which:
            message_id = record["messages"].get(name)
            if message_id:
                try:
                    await self.delete_message(record, message_id)
                except Exception:
                    log(f"couldn't delete the poll's {name} message:\n{traceback.format_exc()}")
                record["messages"][f"{name}_deleted"] = message_id
                record["messages"][name] = None

    async def poll_timeouts(self):
        while True:
            for record in list(self.polls.values()):
                if record["status"] in ("open", "other", "posting") and record["deadline_ts"] < time.time():
                    await self.remove_poll_messages(record, ("header", "poll", "prompt"))
                    record.update(status="timeout", result={"poll": record["poll"], "question": record["question"],
                                                            "timeout": True})
                    self.save_polls()
                    log(f"poll {record['poll']} timed out")
            await asyncio.sleep(1.0)

    async def post_poll(self, record):
        raise NotImplementedError

    async def post_prompt(self, record):
        raise NotImplementedError

    async def delete_message(self, record, message_id):
        raise NotImplementedError

    # -------------------------------------------- agent to agent ("listen port")

    async def op_tell(self, writer, message):
        """One agent tells another something (a bug it found, a question): the message lands in the target's listen
        stream as an `agent_message` event, whatever its Discord sources. `to`: a scope, `scope/agent`, `host` or
        `all`. The owner sees a short copy in Discord (from -> to) unless `quiet` or the setting is off."""
        key, info = self.register(message)
        text = (message.get("text") or "").strip()
        files = [str(file) for file in message.get("files") or []]
        if not text and not files:
            raise ValueError("nothing to tell: give text or files")
        missing = [file for file in files if not Path(file).exists()]
        if missing:
            raise ValueError("missing files: " + ", ".join(missing))
        target = str(message.get("to") or "").strip()
        name, _, agent = target.partition("/")
        name, agent = slug(name), (slug(agent) if agent else None)
        if name == "host":
            host = load_host()
            if not host:
                raise ValueError("no agent is the host right now")
            name, agent = host["scope"], host["agent"]
        elif name == "all":
            name, agent = None, None
        elif name not in known_scopes():
            raise ValueError(f"no scope `{name}` (known: {', '.join(sorted(known_scopes())) or 'none yet'})")
        if name == info["scope"] and (agent is None or agent == info["agent"]):
            raise ValueError("that's you: tell another scope (or scope/agent)")
        tell_id = f"am-{secrets.token_hex(4)}"
        to_label = "every agent" if name is None else scopes_summary().get(name, {}).get("label", name)
        entry = {"event": "agent_message", "id": tell_id, "from": key, "from_label": info["label"],
                 "to": "all" if name is None else (f"{name}/{agent}" if agent else name), "text": text, "files": files,
                 "reply_to": message.get("reply_to"), "scope": name, "agent": agent, "routed_by": "agent",
                 "forced": True}
        self.record(entry)                    # "all": every agent but the sender (see hears)
        log(f"agent message {tell_id}: {key} -> {entry['to']}")
        if SETTINGS.get("mirror_agent_messages", True) and not message.get("quiet"):
            short = " ".join(text.split())
            short = (short[:300] + "…") if len(short) > 300 else short
            item = {"text": f"-# → **{to_label}** · `{tell_id}`" + (f"\n{short}" if short else ""), "files": [],
                    "reply": None, "channel": None, "embed": None, "scope": info["scope"], "agent": info["agent"],
                    "label": info["label"], "color": scope_color(info["scope"], info.get("color"))}
            write_private(OUTBOX / f"{time.time_ns()}.json", json.dumps(item, ensure_ascii=False))
        return {"ok": True, "id": tell_id, "to": entry["to"]}

    # -------------------------------------------- helpers and jobs

    def save_jobs(self):
        cutoff = time.time() - 7 * 86400
        self.jobs = {key: job for key, job in self.jobs.items()
                     if job["status"] in ("queued", "assigned") or job["created_ts"] > cutoff}
        write_private(JOBS_FILE, json.dumps(self.jobs, indent=2, ensure_ascii=False))

    def helper_job(self, key):
        return next((job["job"] for job in self.jobs.values() if job["status"] == "assigned" and job["helper"] == key), None)

    def scopes_with_jobs(self):
        summary = scopes_summary()
        agents = load_agents()
        for scope, info in summary.items():
            helpers = [key for key, item in agents.items() if item["scope"] == scope and item.get("role") == "helper"]
            info["job"] = next((self.helper_job(key) for key in helpers if self.helper_job(key)), None)
        return summary

    def tell(self, key, event):
        scope, agent = key.split("/", 1)
        self.record({**event, "scope": scope, "agent": agent, "routed_by": "job"})

    def assign_jobs(self):
        """Give queued jobs to idle helpers: a job named for a helper waits for that helper."""
        agents = load_agents()
        idle = [key for key, info in sorted(agents.items(), key=lambda item: -item[1].get("last_seen_ts", 0))
                if info.get("role") == "helper" and listening_now(info) and not self.helper_job(key)]
        for job in sorted(self.jobs.values(), key=lambda job: job["created_ts"]):
            if job["status"] != "queued" or not idle:
                continue
            wanted = [key for key in idle if not job.get("to") or key.split("/", 1)[0] == job["to"] or key == job["to"]]
            if not wanted:
                continue
            helper = wanted[0]
            idle.remove(helper)
            job.update(status="assigned", helper=helper, assigned=now(), assigned_ts=time.time())
            self.save_jobs()
            log(f"job {job['job']} from {job['from']} given to {helper}")
            self.tell(helper, {"event": "job", "job": job["job"], "from": job["from"], "brief": job["brief"],
                               "files": job["files"], "reason": job.get("reason"),
                               "text": f"Job {job['job']} from {job['from']}: {job['brief']}"})
            self.tell(job["from"], {"event": "job_update", "job": job["job"], "helper": helper,
                                    "text": f"{helper} took the job"})

    def release_stale_jobs(self):
        grace = float(SETTINGS["helper_release_seconds"])
        agents = load_agents()
        for job in self.jobs.values():
            if job["status"] != "assigned":
                continue
            info = agents.get(job["helper"], {})
            gone = not info.get("connected") and time.time() - info.get("last_seen_ts", 0) > grace
            if gone:
                helper = job["helper"]
                job.update(status="queued", helper=None)
                self.save_jobs()
                log(f"job {job['job']} back in the queue: {helper} went away")
                self.tell(job["from"], {"event": "job_update", "job": job["job"], "helper": helper,
                                        "text": f"{helper} disconnected; the job is back in the queue"})

    async def job_loop(self):
        while True:
            try:
                self.release_stale_jobs()
                self.assign_jobs()
            except Exception:
                log(f"job loop:\n{traceback.format_exc()}")
            await asyncio.sleep(1.0)

    async def op_delegate(self, writer, message):
        key, _ = self.register(message)
        brief = (message.get("brief") or "").strip()
        if not brief:
            raise ValueError("a job needs a brief")
        files = [str(file) for file in message.get("files") or []]
        missing = [file for file in files if not Path(file).exists()]
        if missing:
            raise ValueError("missing files: " + ", ".join(missing))
        to = message.get("to")
        if to:
            to = slug(to)
            helpers = {info["scope"] for info in load_agents().values() if info.get("role") == "helper"}
            if to not in helpers:
                raise ValueError(f"no helper `{to}` (helpers: {', '.join(sorted(helpers)) or 'none yet'})")
        job = {"job": f"jb-{secrets.token_hex(4)}", "from": key, "brief": brief, "files": files,
               "reason": message.get("reason"), "to": to, "status": "queued", "helper": None, "updates": [],
               "result": None, "created": now(), "created_ts": time.time()}
        self.jobs[job["job"]] = job
        self.save_jobs()
        self.assign_jobs()
        return {"ok": True, "job": self.jobs[job["job"]]}

    def own_job(self, key, job_id, as_helper):
        job = self.jobs.get(str(job_id))
        if job is None:
            raise ValueError(f"no job {job_id}")
        if as_helper and job.get("helper") != key:
            raise ValueError(f"{job_id} isn't yours to work on")
        if not as_helper and key not in (job["from"], job.get("helper")):
            raise ValueError(f"{job_id} isn't yours")
        return job

    async def op_job_update(self, writer, message):
        key, _ = self.register(message)
        job = self.own_job(key, message.get("job"), as_helper=True)
        text = (message.get("text") or "").strip()
        job["updates"].append({"at": now(), "text": text})
        self.save_jobs()
        self.tell(job["from"], {"event": "job_update", "job": job["job"], "helper": key, "text": text})
        return {"ok": True, "job": job}

    async def op_job_done(self, writer, message):
        key, _ = self.register(message)
        job = self.own_job(key, message.get("job"), as_helper=True)
        status = message.get("status")
        if status not in ("passed", "failed"):
            raise ValueError("status must be passed or failed")
        files = [str(file) for file in message.get("files") or []]
        job.update(status=status, result=message.get("result") or "", result_files=files, finished=now())
        self.save_jobs()
        self.tell(job["from"], {"event": "job_done", "job": job["job"], "helper": key, "status": status,
                                "result": job["result"], "files": files, "text": job["result"]})
        self.assign_jobs()
        return {"ok": True, "job": job}

    async def op_job_get(self, writer, message):
        key, _ = self.register(message)
        return {"ok": True, "job": self.own_job(key, message.get("job"), as_helper=False)}

    async def op_job_list(self, writer, message):
        key, _ = self.register(message)
        jobs = [job for job in self.jobs.values() if message.get("all") or key in (job["from"], job.get("helper"))]
        return {"ok": True, "jobs": sorted(jobs, key=lambda job: job["created_ts"])}

    async def op_inject(self, writer, message):
        if not self.offline:
            raise ValueError("inject only works on an offline test hub")
        return await self.inject(message)

    async def shutdown(self, reason):
        log(f"hub stopping: {reason}")
        try:
            self.record({"event": "hub_stopping", "reason": reason})
            await asyncio.sleep(0.2)
        except Exception:
            log(f"couldn't tell the agents the hub is stopping:\n{traceback.format_exc()}")
        finally:
            await self.close_hub()

    async def close_hub(self):
        raise NotImplementedError

    async def inject(self, message):
        raise NotImplementedError

    # -------------------------------------------- incoming messages

    def route_incoming(self, incoming):
        """Plugins first, then routing. Returns (entry to record or None, answer for the sender or None)."""
        # the owner's routing (scope line, reply) is read from the message as sent, so a plugin that edits the text
        # can't change where it goes; plugins see the text without the scope line and may still force a scope
        first = route_message(incoming.get("text"), incoming.get("reply_to"))
        given = dict(incoming) if "unknown" in first else dict(incoming, text=first["text"])
        event = self.plugins.call("on_event", given) if self.plugins else given
        if event is None:
            return None, None
        if event.get("scope"):
            route = {"scope": slug(event["scope"]), "agent": slug(event["agent"]) if event.get("agent") else None,
                     "text": event.get("text") or "", "routed_by": "plugin", "forced": True}
        else:
            route = first if "unknown" in first else dict(first, text=event.get("text") or "")
            if route.get("routed_by") == "default_host" and event.get("kind", "dm") != "dm":
                # a server or channel message with no scope line goes to the scopes that subscribed to that place
                route.update(scope=None, agent=None, routed_by="subscribed")
        if "unknown" in route:
            return None, unknown_scope_hint(route["unknown"])
        answer = None
        if route["scope"] == "host":
            host = load_host()
            if not host:
                return None, "No agent is the host right now (no one has run `claude-hub up` or `claude-hub host --claim`)."
            route.update(scope=host["scope"], agent=host["agent"])
            if not listening_now(load_agents().get(f"{host['scope']}/{host['agent']}", {})):
                answer = f"The host ({host['label']}) isn't listening right now; your message waits for it."
        entry = {key: value for key, value in event.items() if key not in ("scope", "agent", "reply_to", "kind")}
        entry.update(event=event.get("kind", "dm"), text=route["text"], scope=route["scope"], routed_by=route["routed_by"])
        if event.get("reply_to"):
            entry["reply_to"] = event["reply_to"]
        if route.get("agent"):
            entry["agent"] = route["agent"]
        if route.get("forced"):
            entry["forced"] = True
        return entry, answer

    def accept_server_message(self, guild_id, channel_ids, mentioned):
        watch = subscriptions(self.plugins.each("sources") if self.plugins else [])
        channels = {value for value in channel_ids if value}
        if channels & watch["all_messages"]:
            return True
        return bool(mentioned) and (guild_id in watch["servers"] or bool(channels & watch["channels"]))

    # -------------------------------------------- outgoing messages

    def cards_for(self, payload):
        return message_cards(payload.get("label") or payload.get("scope"), payload.get("agent") or "main",
                             payload.get("color") or 0x5865F2, payload.get("text"), payload.get("files") or [],
                             received(payload.get("reply")), payload.get("embed"))

    async def pump_outbox(self):
        while True:
            await self.before_pump()
            for item in sorted(OUTBOX.glob("*.json")):
                payload = read_json(item, {})
                try:
                    payload = self.plugins.call("on_send", payload) if self.plugins else payload
                    if payload is None:
                        os.replace(item, SENT / (item.name + ".dropped"))
                        continue
                    if await self.deliver(payload):
                        os.replace(item, SENT / item.name)
                except Exception as problem:
                    log(f"send failed for {item.name}:\n{traceback.format_exc()}")
                    self.record({"event": "send_failed", "scope": (payload or {}).get("scope"),
                                 "agent": (payload or {}).get("agent"), "file": item.name, "error": repr(problem)})
                    try:
                        os.replace(item, SENT / (item.name + ".failed"))
                    except OSError:
                        pass
            await asyncio.sleep(float(SETTINGS["poll_seconds"]))

    async def before_pump(self):
        pass

    async def deliver(self, payload):
        raise NotImplementedError


def read_presence():
    try:
        text = PRESENCE_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        text = ""
    return (text or SETTINGS["presence"] or "").strip()[:PRESENCE_LIMIT]


# ---------------------------------------------------------------- offline test hub: no Discord, same everything else

class OfflineHub(Hub):
    """For tests: `inject` stands in for Discord, and what the bot would send goes to data/offline_sent.jsonl."""

    def __init__(self):
        super().__init__(offline=True)
        self.next_id = int(time.time() * 1000) * 1000
        self.stopped = None

    def fake_id(self):
        self.next_id += 1
        return self.next_id

    def post(self, kind, scope=None, agent=None, **fields):
        message_id = self.fake_id()
        with OFFLINE_SENT.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"id": message_id, "kind": kind, "scope": scope, **fields}, ensure_ascii=False) + "\n")
        remember_sent(message_id, scope, agent)
        return message_id

    async def post_poll(self, record):
        record["place"] = record.get("channel") or "owner-dm"
        record["messages"]["header"] = self.post("poll_header", scope=record["scope"], payload=poll_header_card(record))
        record["messages"]["poll"] = self.post("poll", scope=record["scope"], payload=poll_payload(record))

    async def post_prompt(self, record):
        return self.post("poll_prompt", scope=record["scope"], payload=other_prompt_card(record))

    async def delete_message(self, record, message_id):
        self.post("delete", target=message_id)

    async def inject(self, message):
        kind = message.get("kind")
        if kind == "vote":
            counted = await self.poll_vote(int(message.get("message") or 0), int(message.get("user") or 1),
                                           int(message.get("answer") or 0), not message.get("remove"))
            return {"ok": True, "counted": counted}
        if kind == "dm" and await self.poll_other_reply("owner-dm", int(message.get("user") or 1), message.get("text"),
                                                        message.get("reply_to")):
            return {"ok": True, "entry": None, "answer": None, "poll_answer": True}
        if kind in ("dm", "server"):
            incoming = {"kind": kind, "id": self.fake_id(), "author": message.get("author") or "tester", "author_id": 1,
                        "text": message.get("text") or "", "reply_to": message.get("reply_to"), "attachments": []}
            if kind == "server":
                guild, channel, parent = message.get("guild") or 0, message.get("channel") or 0, message.get("parent")
                mentioned = not message.get("no_mention")
                if not self.accept_server_message(guild, {channel, parent}, mentioned):
                    return {"ok": True, "ignored": "nobody watches that server or channel"}
                incoming.update(guild_id=guild, channel_id=channel, parent_id=parent, mentioned=mentioned,
                                guild="test", channel="test", owner=True, trusted=False)
            entry, answer = self.route_incoming(incoming)
            if answer:
                self.post("answer", content=answer, reply=incoming["id"])
            if entry:
                self.record(entry)
            return {"ok": True, "entry": entry, "answer": answer, "id": incoming["id"]}
        if kind == "slash":
            return await self.slash(message.get("name"), message)
        raise ValueError(f"unknown inject kind {kind!r}")

    async def slash(self, name, message):
        """The owner's slash commands, as the bot runs them."""
        if name == "list":
            cards = list_cards(self.scopes_with_jobs())
            for card in cards:
                self.post("list", payload={k: v for k, v in card.items() if k != "attachments"})
            return {"ok": True, "cards": cards}
        if name == "host":
            return {"ok": True, "host": self.transfer_host(message.get("to"), by="the owner (/host)")}
        if name == "stop":
            if not message.get("confirm"):
                return {"ok": True, "asked": "confirm"}
            self.ipc_loop.call_later(0.2, lambda: asyncio.ensure_future(self.shutdown("stopped by the owner (/stop)")))
            return {"ok": True, "stopping": True}
        if name == "refactorylist":
            cards = refactory_cards(self.refactory.search(), self.refactory.reviews_on(), self.refactory.item_paths)
            for card in cards:
                self.post("refactorylist", payload={k: v for k, v in card.items() if k != "attachments"})
            return {"ok": True, "cards": cards}
        if name == "refactoryweb":
            if message.get("on") is not None:
                return {"ok": True, "enabled": self.refactory.web_toggle(message.get("on"), by="the owner (/refactoryweb)")}
            cards = web_cards(self.refactory.web_lines(message.get("path")), self.refactory.web_enabled())
            for card in cards:
                self.post("refactoryweb", payload={k: v for k, v in card.items() if k != "attachments"})
            return {"ok": True, "cards": cards}
        if name == "refactoryunlink":
            return {"ok": True, "node": self.refactory.web_unlink("owner", message.get("path"), message.get("item"),
                                                                  by_owner=True)}
        if name in ("refactoryclear", "refactoryremove") and not message.get("confirm"):
            return {"ok": True, "asked": "confirm"}
        if name == "refactoryclear":
            return {"ok": True, "cleared": self.refactory.clear(by="the owner (/refactoryclear)")}
        if name == "refactoryremove":
            return {"ok": True, "deleted": self.refactory.delete("owner", None, message.get("item"), is_host=True, force=True)}
        if name == "refactorycondition":
            return {"ok": True, "item": self.refactory.set_condition("owner", None, message.get("item"), message.get("text"),
                                                                    by_owner=True)}
        if name == "refactoryconditions":
            return {"ok": True, "reviews": self.refactory.set_reviews(message.get("on"), by="the owner (/refactoryconditions)")}
        raise ValueError(f"unknown slash command {name!r}")

    async def deliver(self, payload):
        for index, card in enumerate(self.cards_for(payload)):
            self.post("card", scope=payload.get("scope"), agent=payload.get("agent"),
                      payload={k: v for k, v in card.items() if k != "attachments"},
                      files=[name for _, name in card["attachments"]],
                      reply=payload.get("reply") if index == 0 else None)
        return True

    async def close_hub(self):
        self.stopped.set_result(True)

    async def run(self):
        self.plugins = Plugins(self)
        await self.start_ipc()
        self.plugins.each("setup", self)
        self.record({"event": "ready", "bot": "offline-test-hub", "offline": True, "plugins": self.plugins.names()})
        self.announce_host(load_host())
        self.stopped = asyncio.get_running_loop().create_future()
        pump = asyncio.ensure_future(self.pump_outbox())
        timeouts = asyncio.ensure_future(self.poll_timeouts())
        jobs = asyncio.ensure_future(self.job_loop())
        await self.stopped
        pump.cancel()
        timeouts.cancel()
        jobs.cancel()
        self.ipc_server.close()


# ---------------------------------------------------------------- the Discord bot

def view_from_card(card):
    """Turn a card (the Components V2 payload message_cards builds) into a discord.py LayoutView."""
    import discord
    from discord import ui
    view = ui.LayoutView(timeout=None)
    for container in card["components"]:
        if container["type"] == 10:
            view.add_item(ui.TextDisplay(container["content"]))
            continue
        children = []
        for child in container["components"]:
            if child["type"] == 10:
                children.append(ui.TextDisplay(child["content"]))
            elif child["type"] == 12:
                children.append(ui.MediaGallery(*[discord.MediaGalleryItem(item["media"]["url"]) for item in child["items"]]))
            elif child["type"] == 13:
                children.append(ui.File(child["file"]["url"]))
            elif child["type"] == 14:
                children.append(ui.Separator())
        colour = container.get("accent_color")
        view.add_item(ui.Container(*children, accent_colour=discord.Colour(colour) if colour is not None else None))
    return view


def build_discord_hub(message_content=True):
    import discord
    from discord import app_commands, ui

    class DiscordHub(Hub, discord.Client):
        def __init__(self):
            Hub.__init__(self, offline=False)
            intents = discord.Intents.default()
            intents.dm_messages = True
            intents.guild_messages = True
            intents.message_content = message_content
            discord.Client.__init__(self, intents=intents, status=discord.Status.online)
            self.message_content = message_content
            self.shown_presence = None
            self.announced = False
            self.tree = None

        async def setup_hook(self):
            self.plugins = Plugins(self)
            await self.start_ipc()
            self.plugins.each("setup", self)
            asyncio.ensure_future(self.pump_after_ready())
            self.build_tree()
            try:
                await self.tree.sync()
            except Exception as problem:
                self.record({"event": "command_sync_failed", "error": repr(problem)})

        async def pump_after_ready(self):
            await self.wait_until_ready()
            asyncio.ensure_future(self.poll_timeouts())
            asyncio.ensure_future(self.job_loop())
            await self.pump_outbox()

        # -------------------------------------------- DiscordPoll

        async def poll_target(self, record):
            if record.get("channel"):
                return self.get_channel(record["channel"]) or await self.fetch_channel(record["channel"])
            owner = owner_id()
            if owner is None:
                raise RuntimeError("no owner is linked, so there is no DM to post the poll in")
            user = self.get_user(owner) or await self.fetch_user(owner)
            return user.dm_channel or await user.create_dm()

        async def post_poll(self, record):
            import datetime as _datetime
            target = await self.poll_target(record)
            record["place"] = target.id
            header = await target.send(view=view_from_card(poll_header_card(record)))
            record["messages"]["header"] = header.id
            payload = poll_payload(record)
            poll = discord.Poll(question=payload["question"]["text"], duration=_datetime.timedelta(hours=payload["duration"]),
                                multiple=payload["allow_multiselect"])
            for answer in payload["answers"]:
                poll.add_answer(text=answer["poll_media"]["text"])
            message = await target.send(poll=poll)
            record["messages"]["poll"] = message.id

        async def post_prompt(self, record):
            target = await self.poll_target(record)
            prompt = await target.send(view=view_from_card(other_prompt_card(record)))
            return prompt.id

        async def delete_message(self, record, message_id):
            target = await self.poll_target(record)
            await target.get_partial_message(message_id).delete()

        async def on_raw_poll_vote_add(self, payload):
            await self.poll_vote(payload.message_id, payload.user_id, payload.answer_id, True)

        async def on_raw_poll_vote_remove(self, payload):
            await self.poll_vote(payload.message_id, payload.user_id, payload.answer_id, False)

        async def close_hub(self):
            await self.close()

        # -------------------------------------------- slash commands: /list, /host, /stop (+ the plugins')

        def owner_only(self, interaction):
            return owner_id() is not None and interaction.user.id == owner_id()

        def build_tree(self):
            self.tree = app_commands.CommandTree(self)
            client = self

            async def scope_choices(interaction, current):
                current = (current or "").lower()
                return [app_commands.Choice(name=f"{label} ({scope})"[:100], value=scope)
                        for scope, label in known_scopes().items() if current in scope or current in label.lower()][:25]

            @app_commands.command(name="list", description="Every agent scope: colour, agents, host, what each hears.")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            async def list_command(interaction: discord.Interaction):
                cards = list_cards(client.scopes_with_jobs())
                await interaction.response.send_message(view=view_from_card(cards[0]))
                for card in cards[1:]:
                    await interaction.followup.send(view=view_from_card(card))

            @app_commands.command(name="host", description="Make another scope the host (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.describe(scope="The scope that becomes the host")
            async def host_command(interaction: discord.Interaction, scope: str):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can change the host.", ephemeral=True)
                    return
                try:
                    host = client.transfer_host(scope, by=f"the owner {interaction.user} (/host)")
                except ValueError as problem:
                    await interaction.response.send_message(str(problem), ephemeral=True)
                    return
                await interaction.response.send_message(f"The host is now **{host['label']}** (`scope={host['scope']}`).")

            @host_command.autocomplete("scope")
            async def host_scope(interaction: discord.Interaction, current: str):
                return await scope_choices(interaction, current)

            @app_commands.command(name="stop", description="Stop the hub and take the bot offline (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            async def stop_command(interaction: discord.Interaction):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can stop the hub.", ephemeral=True)
                    return

                class Confirm(ui.View):
                    @ui.button(label="Stop the hub", style=discord.ButtonStyle.danger)
                    async def confirm(self, press: discord.Interaction, button: ui.Button):
                        if press.user.id != interaction.user.id:
                            await press.response.send_message("Only the owner can confirm.", ephemeral=True)
                            return
                        await press.response.edit_message(content="Stopping the hub. Start it again with `claude-hub up`.",
                                                          view=None)
                        await client.shutdown(f"stopped by the owner {press.user} (/stop)")

                    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
                    async def cancel(self, press: discord.Interaction, button: ui.Button):
                        await press.response.edit_message(content="Kept running.", view=None)

                await interaction.response.send_message("Stop the hub? Every agent loses the bot until someone runs "
                                                        "`claude-hub up`.", view=Confirm(timeout=60), ephemeral=True)

            async def item_choices(interaction, current):
                current = (current or "").lower()
                return [app_commands.Choice(name=f"{entry['id']} {entry['title']}"[:100], value=entry["id"])
                        for entry in client.refactory.search() if current in entry["id"] or current in entry["title"].lower()][:25]

            async def confirmed(interaction, question, done_text, action):
                """Ask the owner to confirm with a button, then run action() (returns a line for the reply)."""
                class Confirm(ui.View):
                    @ui.button(label="Confirm", style=discord.ButtonStyle.danger)
                    async def confirm(self, press: discord.Interaction, button: ui.Button):
                        if press.user.id != interaction.user.id:
                            await press.response.send_message("Only the owner can confirm.", ephemeral=True)
                            return
                        try:
                            result = action()
                        except ValueError as problem:
                            await press.response.edit_message(content=str(problem), view=None)
                            return
                        await press.response.edit_message(content=done_text.format(result=result), view=None)

                    @ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
                    async def cancel(self, press: discord.Interaction, button: ui.Button):
                        await press.response.edit_message(content="Nothing changed.", view=None)

                await interaction.response.send_message(question, view=Confirm(timeout=60), ephemeral=True)

            @app_commands.command(name="refactorylist", description="Everything in the refactory (shared notes, utilities, tools).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            async def refactory_list(interaction: discord.Interaction):
                cards = refactory_cards(client.refactory.search(), client.refactory.reviews_on(),
                                        client.refactory.item_paths)
                await interaction.response.send_message(view=view_from_card(cards[0]))
                for card in cards[1:]:
                    await interaction.followup.send(view=view_from_card(card))

            @app_commands.command(name="refactoryclear", description="Delete everything in the refactory (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            async def refactory_clear(interaction: discord.Interaction):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can clear the refactory.", ephemeral=True)
                    return
                await confirmed(interaction, "Delete every refactory item?", "Cleared {result} items.",
                                lambda: client.refactory.clear(by=f"the owner {interaction.user} (/refactoryclear)"))

            @app_commands.command(name="refactoryremove", description="Delete one refactory item (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.describe(item="The item's id")
            async def refactory_remove(interaction: discord.Interaction, item: str):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can remove refactory items.", ephemeral=True)
                    return
                await confirmed(interaction, f"Delete `{item}` (even if an agent is writing it)?", "Deleted `{result[id]}`.",
                                lambda: client.refactory.delete(f"owner {interaction.user}", None, item, is_host=True, force=True))

            @refactory_remove.autocomplete("item")
            async def remove_item(interaction: discord.Interaction, current: str):
                return await item_choices(interaction, current)

            @app_commands.command(name="refactorycondition", description="Set or clear the condition on using a refactory item (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.describe(item="The item's id", condition="When an agent may use it (leave empty to clear)")
            async def refactory_condition(interaction: discord.Interaction, item: str, condition: str | None = None):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can set conditions here.", ephemeral=True)
                    return
                try:
                    entry = client.refactory.set_condition(f"owner {interaction.user}", None, item, condition, by_owner=True)
                except ValueError as problem:
                    await interaction.response.send_message(str(problem), ephemeral=True)
                    return
                text = f"condition: {entry['condition']}" if entry.get("condition") else "no condition"
                await interaction.response.send_message(f"`{entry['id']}` now has {text}.", ephemeral=True)

            @refactory_condition.autocomplete("item")
            async def condition_item(interaction: discord.Interaction, current: str):
                return await item_choices(interaction, current)

            @app_commands.command(name="refactoryconditions", description="Turn host reviews of conditioned items on or off (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.choices(state=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
            async def refactory_conditions(interaction: discord.Interaction, state: app_commands.Choice[str]):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can change this.", ephemeral=True)
                    return
                on = client.refactory.set_reviews(state.value == "on", by=f"the owner {interaction.user}")
                await interaction.response.send_message(f"Condition reviews are {'on' if on else 'off'}.", ephemeral=True)

            async def node_choices(interaction, current):
                current = (current or "").lower()
                nodes = client.refactory.web_load()["nodes"].values()
                return [app_commands.Choice(name=f"{node['path']} ({node['title']})"[:100], value=node["path"])
                        for node in nodes if current in node["path"] or current in node["title"].lower()][:25]

            @app_commands.command(name="refactoryweb", description="The refactory web (topics agents follow to find items); toggle it (owner).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.describe(path="Show one branch only", toggle="Turn the web on or off (owner only)")
            @app_commands.choices(toggle=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
            async def refactory_web(interaction: discord.Interaction, path: str | None = None,
                                    toggle: app_commands.Choice[str] | None = None):
                if toggle is not None:
                    if not client.owner_only(interaction):
                        await interaction.response.send_message("Only the owner can turn the web on or off.", ephemeral=True)
                        return
                    on = client.refactory.web_toggle(toggle.value == "on", by=f"the owner {interaction.user}")
                    await interaction.response.send_message(f"The refactory web is {'on' if on else 'off'}.", ephemeral=True)
                    return
                try:
                    cards = web_cards(client.refactory.web_lines(path), client.refactory.web_enabled())
                except ValueError as problem:
                    await interaction.response.send_message(str(problem), ephemeral=True)
                    return
                await interaction.response.send_message(view=view_from_card(cards[0]))
                for card in cards[1:]:
                    await interaction.followup.send(view=view_from_card(card))

            @refactory_web.autocomplete("path")
            async def web_path(interaction: discord.Interaction, current: str):
                return await node_choices(interaction, current)

            @app_commands.command(name="refactoryunlink", description="Take an item off a web topic, so agents use it only when you name it (owner only).")
            @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
            @app_commands.allowed_installs(guilds=True, users=False)
            @app_commands.describe(path="The web topic", item="The item's id")
            async def refactory_unlink(interaction: discord.Interaction, path: str, item: str):
                if not client.owner_only(interaction):
                    await interaction.response.send_message("Only the owner can unlink here.", ephemeral=True)
                    return
                try:
                    client.refactory.web_unlink(f"owner {interaction.user}", path, item, by_owner=True)
                except ValueError as problem:
                    await interaction.response.send_message(str(problem), ephemeral=True)
                    return
                left = client.refactory.item_paths(item)
                where = ", ".join(f"`{other}`" for other in left) if left else "nowhere (unlisted: agents use it only when you name it)"
                await interaction.response.send_message(f"`{item}` is off `{path}`; it's linked {where}.", ephemeral=True)

            @refactory_unlink.autocomplete("path")
            async def unlink_path(interaction: discord.Interaction, current: str):
                return await node_choices(interaction, current)

            @refactory_unlink.autocomplete("item")
            async def unlink_item(interaction: discord.Interaction, current: str):
                return await item_choices(interaction, current)

            for command in (list_command, host_command, stop_command, refactory_list, refactory_clear, refactory_remove,
                            refactory_condition, refactory_conditions, refactory_web, refactory_unlink):
                self.tree.add_command(command)
            for commands in self.plugins.each("commands", self, app_commands, discord):
                for command in commands or []:
                    self.tree.add_command(command)

        # -------------------------------------------- presence

        async def before_pump(self):
            text = read_presence()
            if text != self.shown_presence:
                self.shown_presence = text
                try:
                    await self.change_presence(status=discord.Status.online,
                                               activity=discord.CustomActivity(name=text) if text else None)
                except Exception as problem:
                    self.record({"event": "presence_failed", "error": repr(problem)})

        # -------------------------------------------- incoming

        async def on_ready(self):
            await self.before_pump()
            if self.announced:
                return
            self.announced = True
            self.record({"event": "ready", "bot": str(self.user), "owner": read_json(STATE_FILE, {}).get("owner_name"),
                         "guilds": [{"id": guild.id, "name": guild.name} for guild in self.guilds],
                         "message_content": self.message_content, "plugins": self.plugins.names()})
            self.announce_host(load_host())

        async def on_message(self, message):
            if message.author.bot:
                return
            if message.guild is None:
                await self.on_direct_message(message)
            else:
                await self.on_server_message(message)

        async def relay(self, message, incoming):
            entry, answer = self.route_incoming(incoming)
            if answer:
                try:
                    await message.reply(answer, mention_author=False)
                except discord.HTTPException:
                    pass
            if entry is None:
                return
            saved = []
            for attachment in message.attachments:
                target = ATTACHMENTS / f"{message.id}_{Path(attachment.filename).name}"
                await attachment.save(target)
                saved.append(str(target))
            entry["attachments"] = saved
            self.record(entry)
            try:
                await message.add_reaction("\N{EYES}")
            except discord.HTTPException:
                pass

        @staticmethod
        def incoming(message, kind, text):
            return {"kind": kind, "id": message.id, "author": str(message.author), "author_id": message.author.id,
                    "text": text, "reply_to": message.reference.message_id if message.reference else None}

        async def on_direct_message(self, message):
            if CODE_FILE.exists() and await self.try_handshake(message):
                return
            owner = owner_id()
            if owner is None:
                await message.channel.send("This hub has no owner yet: its host runs `claude-hub handshake` and DMs me the code.")
                return
            if message.author.id != owner:
                return
            reply_to = message.reference.message_id if message.reference else None
            if await self.poll_other_reply(message.channel.id, message.author.id, message.content, reply_to):
                try:
                    await message.add_reaction("\N{WHITE HEAVY CHECK MARK}")
                except discord.HTTPException:
                    pass
                return
            await self.relay(message, self.incoming(message, "dm", message.content))

        async def try_handshake(self, message):
            code = CODE_FILE.read_text(encoding="utf-8").strip()
            if not code or not secrets.compare_digest(message.content.strip().encode(), code.encode()):
                return False
            state = read_json(STATE_FILE, {})
            state.update(owner_id=message.author.id, owner_name=str(message.author), linked_at=now())
            write_private(STATE_FILE, json.dumps(state, indent=2))
            CODE_FILE.unlink(missing_ok=True)
            await message.channel.send("Handshake complete: you are the owner. Your DMs reach the Claude agents "
                                       "(last line `scope=<project>` for one of them; /list shows them).")
            self.record({"event": "linked", "user": str(message.author), "user_id": message.author.id})
            return True

        async def on_server_message(self, message):
            parent = getattr(message.channel, "parent_id", None)
            channels = {message.channel.id, parent}
            mentioned = self.user is not None and any(member.id == self.user.id for member in message.mentions)
            if not self.accept_server_message(message.guild.id, channels, mentioned):
                return
            owner = owner_id()
            if ALLOWED_USERS and message.author.id not in ALLOWED_USERS and message.author.id != owner:
                return
            text = message.content.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "").strip()
            if not text and not message.attachments:
                return
            incoming = self.incoming(message, "server", text)
            incoming.update(guild=message.guild.name, guild_id=message.guild.id, channel_id=message.channel.id,
                            channel=getattr(message.channel, "name", str(message.channel.id)), parent_id=parent,
                            mentioned=mentioned, owner=message.author.id == owner, trusted=bool(channels & TRUSTED))
            await self.relay(message, incoming)

        # -------------------------------------------- outgoing

        async def deliver(self, payload):
            if payload.get("channel"):
                target = self.get_channel(payload["channel"]) or await self.fetch_channel(payload["channel"])
            else:
                owner = owner_id()
                if owner is None:
                    return False                  # kept queued until an owner is linked
                user = self.get_user(owner) or await self.fetch_user(owner)
                target = user.dm_channel or await user.create_dm()
            reference = None
            if payload.get("reply"):
                reference = discord.MessageReference(message_id=payload["reply"], channel_id=target.id, fail_if_not_exists=False)
            for index, card in enumerate(self.cards_for(payload)):
                files = [discord.File(path, filename=name) for path, name in card["attachments"]]
                sent = await target.send(view=view_from_card(card), files=files or discord.utils.MISSING,
                                         reference=reference if index == 0 else None)
                remember_sent(sent.id, payload.get("scope"), payload.get("agent"))
            return True

    return DiscordHub()


# ---------------------------------------------------------------- running the hub

def lock_holder():
    if not LOCK_FILE.exists():
        return None
    with open(LOCK_FILE, "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                return int(PID_FILE.read_text().strip())
            except (OSError, ValueError):
                return -1
        fcntl.flock(handle, fcntl.LOCK_UN)
    return None


def old_bridges():
    """Old single-project bridge bots (`bridge.py run`) on the same token: never run alongside one."""
    found = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            args = [part.decode(errors="replace") for part in (proc / "cmdline").read_bytes().split(b"\0") if part]
        except OSError:
            continue
        script = next((arg for arg in args if arg.endswith("bridge.py")), None)
        if script and "run" in args[args.index(script) + 1:]:
            found.append({"pid": int(proc.name), "script": script})
    return found


def detach():
    """Become a daemon: double fork into a new session with no terminal, so ending, killing or compacting the
    agent session that started the hub never stops it."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    log_fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    os.chdir(str(HOME_DIR))


def take_lock():
    handle = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"the hub is already running (pid {lock_holder()})")
    write_private(PID_FILE, str(os.getpid()))
    return handle


def cmd_run(options):
    ensure_data_dirs()
    if options.offline and DATA == DEFAULT_DATA:
        sys.exit("--offline needs its own data folder: set CLAUDE_HUB_DATA to a test folder")
    token = None
    if not options.offline:
        running = old_bridges()
        if running:
            sys.exit("an old single-project bridge bot runs on the same token: "
                     + ", ".join(f"pid {item['pid']} ({item['script']})" for item in running) + "; stop it first")
        token = read_token()
        if not token:
            sys.exit("no bot token: the user runs `claude-hub set-token` (hidden prompt) once, or sets $DISCORD_BOT_TOKEN")
    if lock_holder():
        sys.exit(f"the hub is already running (pid {lock_holder()})")
    if options.detach:
        detach()
    lock = take_lock()  # noqa: F841 (held for the life of the process)
    for name in ("SIGHUP", "SIGINT"):          # only `stop`, /stop or a deliberate kill (SIGTERM) end the hub
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    starter = os.environ.get("CLAUDE_HUB_HOST")
    if starter and not load_host():
        try:
            info = json.loads(starter)
            set_host(slug(info["scope"]), slug(info.get("agent") or "main"), info.get("label") or info["scope"],
                     by="started the hub")
        except (ValueError, KeyError):
            pass
    log(f"hub starting (pid {os.getpid()}, protocol {PROTOCOL}, {'offline' if options.offline else 'online'})")
    if options.offline:
        asyncio.run(OfflineHub().run())
    else:
        logging.basicConfig(level=logging.WARNING)
        import discord
        try:
            build_discord_hub(message_content=True).run(token, log_handler=None)
        except discord.PrivilegedIntentsRequired:
            log("the Message Content intent is off: server messages only arrive when they @mention the bot")
            build_discord_hub(message_content=False).run(token, log_handler=None)
    log("hub stopped")


# ---------------------------------------------------------------- moving an old single-project bridge folder onto the hub

SHIM_SH = """#!/usr/bin/env bash
# Forwarded to the shared Claude Discord hub on {date}; the original is {name}.pre-hub. Scope: {scope}.
# `run` starts the shared hub if it isn't running; it never starts a second bot.
case "${{1:-}}" in
    run) exec "{hub}" --scope {scope} up ;;
    *) exec "{hub}" --scope {scope} "$@" ;;
esac
"""
SHIM_WAIT = """#!/usr/bin/env bash
# Forwarded to the shared Claude Discord hub on {date}; the original is {name}.pre-hub. Scope: {scope}.
exec "{hub}" --scope {scope} listen "$@"
"""
SHIM_PY = '''#!/usr/bin/env python3
"""Forwarded to the shared Claude Discord hub on {date}; the original is bridge.py.pre-hub. Scope: {scope}.
`run` starts the shared hub if it isn't running (never a second bot); everything else is claude-hub --scope {scope}."""
import os
import sys

hub = "{hub}"
args = sys.argv[1:]
if args[:1] == ["run"]:
    os.execv(hub, [hub, "--scope", "{scope}", "up"])
os.execv(hub, [hub, "--scope", "{scope}"] + args)
'''


def cmd_migrate(options):
    """For users of the older one-bot-per-project bridge (a folder with config.json, state.json, bridge.py)."""
    ensure_data_dirs()
    folder = Path(options.folder).expanduser().resolve()
    config = read_json(folder / "config.json", {})
    if not config.get("project_name"):
        sys.exit(f"{folder} has no config.json project_name: move it by hand (see docs/discord-hub.md)")
    scope, label = slug(options.scope or config["project_name"]), config["project_name"]
    report = {"folder": str(folder), "scope": scope, "label": label}
    if options.import_data:
        # DMs only: listening to a server is always an explicit choice in the scope's hub.json `sources`
        sources = normalize_sources({"dms": True})
        target = SCOPE_DEFAULTS / f"{scope}.json"
        if options.force or not target.exists():
            write_private(target, json.dumps({"label": label, "sources": sources}, indent=2))
        report["sources"] = sources
        scope_color(scope)
        old = read_json(folder / "state.json", {})
        state = read_json(STATE_FILE, {})
        if old.get("owner_id") and not state.get("owner_id"):
            state.update({key: old[key] for key in ("owner_id", "owner_name", "linked_at") if key in old})
            write_private(STATE_FILE, json.dumps(state, indent=2))
            report["owner"] = "imported"
    if options.install_shims:
        linked = Path.home() / ".local" / "bin" / "claude-hub"
        hub = str(linked if linked.exists() else HOME_DIR / "claude-hub")
        date = datetime.now().strftime("%Y-%m-%d")
        for name, template in (("bridge.sh", SHIM_SH), ("wait_dm.sh", SHIM_WAIT), ("bridge.py", SHIM_PY)):
            path = folder / name
            backup = folder / (name + ".pre-hub")
            if path.exists() and not backup.exists():
                os.replace(path, backup)
            path.write_text(template.format(date=date, name=name, scope=scope, hub=hub), encoding="utf-8")
            os.chmod(path, 0o700)
        report["shims"] = ["bridge.sh", "wait_dm.sh", "bridge.py"]
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(prog="hub.py", description="The base Claude Discord hub (start it with claude-hub up).")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the hub (owns the bot)")
    run.add_argument("--offline", action="store_true", help="a test hub with no Discord, on $CLAUDE_HUB_DATA")
    run.add_argument("--detach", action="store_true", help="become a daemon first (what `claude-hub up` uses)")
    setter = commands.add_parser("set-token", help="store the bot token once (hidden prompt or stdin; never printed)")
    setter.add_argument("--replace", action="store_true", help="replace a stored token (only when swapping bots)")
    commands.add_parser("token-status", help="where the token comes from (never the token)")
    migrate = commands.add_parser("migrate", help="move an old single-project bridge folder onto the hub")
    migrate.add_argument("folder")
    migrate.add_argument("--scope", help="its scope (default: from its config.json project_name)")
    migrate.add_argument("--import", dest="import_data", action="store_true",
                         help="carry over its owner link and what it listened to (servers, channels)")
    migrate.add_argument("--install-shims", action="store_true",
                         help="replace its bridge.sh, wait_dm.sh, bridge.py with forwards to the hub (originals: *.pre-hub)")
    migrate.add_argument("--force", action="store_true")
    options = parser.parse_args()
    {"run": cmd_run, "set-token": cmd_set_token, "token-status": cmd_token_status, "migrate": cmd_migrate}[options.command](options)


if __name__ == "__main__":
    main()
