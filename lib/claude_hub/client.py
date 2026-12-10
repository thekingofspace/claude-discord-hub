"""The client side of the hub protocol: who this agent is, and every call an agent can make.

    from claude_hub import Client

    hub = Client()                        # scope, label, agent and sources from the nearest .claude/hub.json
    hub.send("Build finished.", files=["shot.png"])
    for event in hub.listen():            # blocks until there is something for this agent, then one batch
        ...

Standard library only. The `claude-hub` command is built on this module.
"""
import asyncio
import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .protocol import (LAUNCHER, PROTOCOL, RESERVED_SCOPES, HubError, HubNotRunning, ProtocolMismatch,
                       data_dir, decode, encode, mismatch_message, normalize_color, normalize_sources, slug, socket_path)


# ---------------------------------------------------------------- identity

def find_hub_json(start=None):
    """The nearest .claude/hub.json from `start` (default: the current folder) upwards, or None."""
    folder = Path(start or os.getcwd()).resolve()
    for candidate in (folder, *folder.parents):
        path = candidate / ".claude" / "hub.json"
        if path.is_file():
            return path
    return None


def read_hub_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


@dataclass
class Identity:
    """Who an agent is. `scope` is its project (the routing name), `label` the name shown on its messages,
    `agent` its name within the scope (default "main"), `sources` what it hears (see protocol.py; None lets the
    hub use the scope's defaults), `color` its message colour (None: the colour the hub assigned)."""
    scope: str
    label: str
    agent: str = "main"
    sources: dict = None
    origin: str = ""
    color: int = None
    role: str = None             # "helper" for an agent that only works on jobs handed to it

    def fields(self):
        fields = {"scope": self.scope, "agent": self.agent, "label": self.label, "sources": self.sources,
                  "color": self.color, "cwd": os.getcwd(), "pid": os.getpid()}
        if self.role:
            fields["role"] = self.role
        return fields


def resolve_identity(scope=None, agent=None, label=None, sources=None, start=None, required=True, color=None, role=None):
    """Work out the identity: arguments first, then $CLAUDE_HUB_SCOPE / $CLAUDE_HUB_AGENT / $CLAUDE_HUB_LABEL,
    then the nearest .claude/hub.json. Returns None (or raises HubError if required) when there is no scope."""
    hub_json = find_hub_json(start)
    config = read_hub_json(hub_json) if hub_json else {}
    origin = "argument"
    if not scope and os.environ.get("CLAUDE_HUB_SCOPE"):
        scope, origin = os.environ["CLAUDE_HUB_SCOPE"], "$CLAUDE_HUB_SCOPE"
    if not scope and config.get("scope"):
        scope, origin = config["scope"], str(hub_json)
    if not scope:
        if required:
            raise HubError("no scope: pass --scope <project>, set CLAUDE_HUB_SCOPE, or run `claude-hub init --scope "
                           "<project> --label '<Project Name>'` in the project (writes .claude/hub.json)")
        return None
    scope = slug(scope)
    if scope in RESERVED_SCOPES:
        raise HubError(f"`{scope}` is reserved (scope=host reaches the agent running the hub, scope=all everyone); "
                       "pick another scope")
    same = bool(config.get("scope")) and slug(config["scope"]) == scope
    agent = agent or os.environ.get("CLAUDE_HUB_AGENT") or (config.get("agent") if same else None) or "main"
    label = label or (config.get("label") if same else None) or os.environ.get("CLAUDE_HUB_LABEL") or scope
    if sources is None and same and "sources" in config:
        sources = config["sources"]
    if color is None and same:
        color = config.get("color")
    role = role or os.environ.get("CLAUDE_HUB_ROLE") or (config.get("role") if same else None)
    if role not in (None, "agent", "helper"):
        raise HubError("role must be agent or helper")
    # no sources given: the hub fills in the scope's defaults (from a migrated bridge) or DMs only
    return Identity(scope, label, slug(agent), normalize_sources(sources) if sources is not None else None, origin,
                    normalize_color(color), role)


# ---------------------------------------------------------------- the socket

class Connection:
    """One JSON-lines conversation with the hub."""

    def __init__(self, path=None, timeout=5.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.buffer = bytearray()
        try:
            self.sock.connect(str(path or socket_path()))
        except (FileNotFoundError, ConnectionRefusedError) as problem:
            self.sock.close()
            raise HubNotRunning("the hub isn't running (start it with `claude-hub up`)") from problem

    def send(self, message):
        self.sock.sendall(encode(message))

    def read(self, timeout=None):
        """The next message, or None if nothing arrived within `timeout` seconds. Raises EOFError if the hub
        closed the connection."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self.buffer:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(65536)
            except TimeoutError:
                return None
            except OSError as problem:
                raise EOFError(str(problem)) from problem
            if not chunk:
                raise EOFError("the hub closed the connection")
            self.buffer += chunk
        line, _, rest = bytes(self.buffer).partition(b"\n")
        self.buffer = bytearray(rest)
        return decode(line)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def check_reply(reply):
    if reply is None:
        raise HubError("the hub didn't answer in time")
    if reply.get("error") == "protocol_mismatch":
        raise ProtocolMismatch(reply.get("message") or mismatch_message(reply.get("hub_protocol"), PROTOCOL))
    if not reply.get("ok"):
        raise HubError(reply.get("error") or "the hub refused the request")
    return reply


# ---------------------------------------------------------------- the client

class Client:
    """An agent's connection to the hub. Every call sends this agent's identity, so the hub always knows who
    is asking (and registers the agent). Calls raise HubNotRunning, ProtocolMismatch or HubError."""

    def __init__(self, scope=None, agent=None, label=None, sources=None, start=None, auto_start=False, identity=None,
                 color=None, required=True, role=None):
        self.identity = identity or resolve_identity(scope, agent, label, sources, start, color=color, required=required,
                                                     role=role)
        self.auto_start = auto_start

    # -------------------------------------------- plumbing

    def request(self, op, read_timeout=10.0, **fields):
        """Send one request and return the hub's reply (a dict with "ok": true). Every other keyword is a field of
        the request (so a request can carry its own "timeout")."""
        message = {"op": op, "protocol": PROTOCOL, **(self.identity.fields() if self.identity else {}), **fields}
        try:
            connection = Connection()
        except HubNotRunning:
            if not self.auto_start:
                raise
            start_hub(identity=self.identity)
            connection = Connection()
        try:
            connection.send(message)
            return check_reply(connection.read(read_timeout))
        except EOFError as problem:
            raise HubError(f"the hub closed the connection: {problem}") from problem
        finally:
            connection.close()

    # -------------------------------------------- messages

    def send(self, text="", files=(), reply=None, channel=None, embed=None):
        """Queue a message to the owner's DM (or `channel`). The hub sends it as a card in this scope's colour,
        headed with this agent's label and name and, for a reply, who and what it answers. Returns its outbox id.
        `reply`: the Discord message id it answers (an event's "id"); `embed`: a dict in Discord's embed format
        (shown as text in the card); `files`: paths (images become a gallery, other files attachments)."""
        files = [str(Path(file).resolve()) for file in files]
        payload = {"text": text or "", "files": files, "reply": reply, "channel": channel, "embed": embed}
        return self.request("send", payload=payload)["id"]

    def listen(self, quiet=2.5, limit=12.0, timeout=None, wait_for_hub=True):
        """Block until there are events for this agent, collect them until `quiet` seconds pass without another
        (at most `limit` seconds), acknowledge them, and return the list. Each event is a dict (see the guide);
        `event["seq"]` is its place in the hub's inbox. Returns [] if `timeout` seconds pass with nothing.
        If the hub is down it waits for it to come back (unless wait_for_hub is False)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return []
            try:
                connection = Connection()
            except HubNotRunning:
                if not wait_for_hub:
                    raise
                time.sleep(2.0 if left is None else min(2.0, max(left, 0)))
                continue
            try:
                connection.send({"op": "listen", "protocol": PROTOCOL, **self.identity.fields()})
                check_reply(connection.read(10.0))
                events = self._collect(connection, quiet, limit, deadline)
                if events is None:
                    continue                      # the hub went away while waiting: reconnect
                if events:
                    connection.send({"op": "ack", "protocol": PROTOCOL, "seq": max(event["seq"] for event in events)})
                    while True:                   # events pushed after the batch closed are replayed next time
                        message = connection.read(10.0)
                        if message is None or message.get("op") == "acked":
                            break
                return events
            except (EOFError, OSError):
                # the hub stopped or restarted mid-batch (EOF, broken pipe, reset): nothing was acknowledged, so the
                # same events are delivered again once it is back
                if not wait_for_hub:
                    raise HubNotRunning("the hub stopped")
                time.sleep(1.0)
            finally:
                connection.close()

    @staticmethod
    def _collect(connection, quiet, limit, deadline):
        events = []
        started = None
        while True:
            if started is None:
                wait = None if deadline is None else max(deadline - time.monotonic(), 0)
                if wait == 0:
                    return []
            else:
                wait = min(quiet, limit - (time.monotonic() - started))
                if wait <= 0:
                    return events
            try:
                message = connection.read(wait)
            except EOFError:
                return events or None
            if message is None:
                return events
            if message.get("op") == "event":
                event = dict(message["event"])
                event["seq"] = message["seq"]
                events.append(event)
                if started is None:
                    started = time.monotonic()

    def events(self, quiet=2.5, limit=12.0):
        """Every event for this agent, forever (a generator over listen() batches)."""
        while True:
            yield from self.listen(quiet=quiet, limit=limit)

    async def alisten(self, quiet=2.5, limit=12.0, timeout=None):
        """asyncio version of listen() (runs it in a thread)."""
        return await asyncio.to_thread(self.listen, quiet, limit, timeout)

    async def aevents(self, quiet=2.5, limit=12.0):
        """asyncio version of events()."""
        while True:
            for event in await self.alisten(quiet, limit):
                yield event

    # -------------------------------------------- DiscordPoll: ask the owner instead of blocking a terminal

    def poll(self, question, options, multi=False, timeout=1800, channel=None, wait=True, interval=1.0):
        """Post a Discord poll to the owner (their DM, or `channel`), wait for the vote, return the answer.
        options: up to 9 labels, or dicts {"label", "description"} (descriptions show in the card above the poll).
        Every poll ends with "Other": choosing it makes the hub ask the owner to type the answer.
        Returns {"question", "choices": [...], "choice", "text" (for Other), "voter", "waited_s"}, or
        {"timeout": true} when nobody voted within `timeout` seconds. With wait=False: {"poll": id}."""
        started = self.request("poll_start", question=question, options=list(options), multi=multi, timeout=timeout,
                               channel=channel)
        if not wait:
            return {"poll": started["poll"]}
        return self.poll_wait(started["poll"], timeout + 60, interval)

    def poll_wait(self, poll, timeout=None, interval=1.0):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            reply = self.request("poll_result", poll=poll)
            if reply["status"] in ("answered", "timeout"):
                return reply["result"]
            if reply["status"] == "failed":
                raise HubError(f"the poll couldn't be posted: {reply.get('error')}")
            if deadline is not None and time.monotonic() > deadline:
                return {"poll": poll, "timeout": True}
            time.sleep(interval)

    # -------------------------------------------- helpers and jobs

    def tell(self, to, text="", files=(), reply_to=None, quiet=False):
        """Tell another agent something (the "listen port"): `to` is a scope, "scope/agent", "host" or "all". It
        arrives in that agent's listen stream as an `agent_message` event (with `from`, `id`, `text`, `files`,
        `reply_to`); answer with tell(event["from"], ..., reply_to=event["id"]). The owner sees a short copy in
        Discord unless `quiet`. Returns {"id", "to"}."""
        result = self.request("tell", to=to, text=text, files=[str(Path(file).resolve()) for file in files],
                              reply_to=reply_to, quiet=quiet)
        return {"id": result["id"], "to": result["to"]}

    def delegate(self, brief, to=None, files=(), reason=None):
        """Hand work to a helper agent (`to`: a helper's scope, or the first idle one). Returns the job; its progress
        and result arrive as job_update and job_done events in this agent's listen stream."""
        return self.request("delegate", brief=brief, to=to, files=[str(Path(file).resolve()) for file in files],
                            reason=reason)["job"]

    def job_update(self, job, text):
        """Helper: report progress on a job to the agent that gave it."""
        return self.request("job_update", job=job, text=text)["job"]

    def job_done(self, job, status, result="", files=()):
        """Helper: finish a job (status passed or failed) with its result."""
        return self.request("job_done", job=job, status=status, result=result,
                            files=[str(Path(file).resolve()) for file in files])["job"]

    def job_get(self, job):
        return self.request("job_get", job=job)["job"]

    def job_list(self, all_jobs=False):
        return self.request("job_list", all=all_jobs)["jobs"]

    def jobs(self, quiet=1.0, limit=5.0):
        """Helper loop: yields each job event handed to this helper (other events are skipped)."""
        for event in self.events(quiet=quiet, limit=limit):
            if event.get("event") == "job":
                yield event

    # -------------------------------------------- the refactory (shared notes, utilities and tools)
    #
    # Find items through the hub, never by listing the refactory folder; touch an item's folder only while you
    # hold a grant (the host has full permission and gets the path directly).

    def refactory_new(self, title, reason, kind="note", tags=(), web=None):
        """Register a new item (kind: note, util, tool or other; reason: required, short). Returns {"item", "grant"}:
        a write grant on the item's folder, where you put its files. `web`: a web node path to link it under at once
        (it must exist; see web_add)."""
        return self.request("rf_new", title=title, reason=reason, kind=kind, tags=list(tags), web=web)

    # the refactory web: topics that point at the items, so you read only what your task needs

    def web_show(self, path=None, depth=1):
        """A node (or the top of the web) with its children's when-lines and its linked items, kept short.
        {"enabled": False, ...} when the owner switched the web off (use refactory_search then)."""
        return self.request("rf_web_show", path=path, depth=depth)

    def web_find(self, text, limit=5):
        """The topics matching a task ("make a model", "write luau"), best first, each with its linked items."""
        return self.request("rf_web_find", text=text, limit=limit)

    def web_add(self, path, title, when, keywords=(), parents=()):
        """A new topic at `path` (its parent path must exist unless top level); `when`: one line saying when an agent
        should follow it; `parents`: more nodes to list it under."""
        return self.request("rf_web_add", path=path, title=title, when=when, keywords=list(keywords),
                            parents=list(parents))["node"]

    def web_link(self, path, item):
        """Point a topic at a refactory item."""
        return self.request("rf_web_link", path=path, id=item)["node"]

    def web_unlink(self, path, item):
        """Take an item off a topic (your own links; the host, the owner and the topic's creator can unlink any)."""
        return self.request("rf_web_unlink", path=path, id=item)["node"]

    def web_remove(self, path, recursive=False):
        """Remove a topic (empty, or with recursive its whole branch): the host, the owner or its creator."""
        return self.request("rf_web_remove", path=path, recursive=recursive)["removed"]

    def web_toggle(self, on=None):
        """Whether the web is on; the host may switch it (on=True/False)."""
        return self.request("rf_web_toggle", on=on)["enabled"]

    def refactory_search(self, text=None, kind=None, tag=None, creator=None):
        """Index entries matching every given filter (text looks in id, title, reason and tags)."""
        return self.request("rf_search", text=text, kind=kind, tag=tag, creator=creator)["items"]

    def refactory_get(self, item, mode="read", reason=None, wait=True, timeout=None, poll=2.0):
        """A read or write grant (with the item's path). A conditioned item with host reviews on needs `reason`;
        the host agent reviews it: with wait=True this blocks until the answer (or the review times out) and returns
        the grant or raises HubError with the host's why; with wait=False it returns {"pending": request}."""
        reply = self.request("rf_get", id=item, mode=mode, reason=reason)
        if "grant" in reply:
            return reply["grant"]
        request = reply["pending"]
        if not wait:
            return {"pending": request}
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            status = self.request("rf_request", request=request["request"])["request"]
            if status["status"] == "allowed":
                return status["grant"]
            if status["status"] in ("denied", "expired"):
                raise HubError(f"refactory {status['status']}: {status.get('why') or 'no reason given'}")
            if deadline is not None and time.monotonic() > deadline:
                return {"pending": status}
            time.sleep(poll)

    def refactory_request(self, request):
        """The state of one of your review requests (pending, allowed with its grant, denied or expired)."""
        return self.request("rf_request", request=request)["request"]

    def refactory_review(self, request, allow, why=""):
        """Host agent only: answer a review request (allow returns a grant to the requester)."""
        return self.request("rf_review", request=request, allow=bool(allow), why=why)["request"]

    def refactory_release(self, item):
        """End your grant on an item early."""
        return self.request("rf_release", id=item)["released"]

    def refactory_update(self, item, title=None, reason=None, tags=None):
        return self.request("rf_update", id=item, title=title, reason=reason,
                            tags=list(tags) if tags is not None else None)["item"]

    def refactory_condition(self, item, text=None, clear=False):
        """Set (or clear) the condition on using an item: its creator or the host."""
        return self.request("rf_condition", id=item, text=text, clear=clear)["item"]

    def refactory_delete(self, item):
        return self.request("rf_delete", id=item)["deleted"]

    def refactory_clear(self, confirm=False):
        """Host agent only: delete every item."""
        return self.request("rf_clear", confirm=confirm)["cleared"]

    def refactory_reviews(self, on=None):
        """Show (or, for the host, set) whether conditioned items need the host's review. Off by default."""
        return self.request("rf_reviews", on=on)["reviews"]

    # -------------------------------------------- the hub

    def status(self):
        """The hub's state: pid, protocol, host, agents (with what each hears), scopes, plugins."""
        return self.request("status")

    def agents(self):
        """Every registered agent: {"scope/agent": {label, color, sources, connected, last_seen, cwd}}."""
        return self.request("status")["agents"]

    def scopes(self):
        """Every scope the hub knows (what /list shows): {scope: {label, color, agents, listening, host, hears}}."""
        return self.request("status")["scopes"]

    def host(self):
        """The host agent (the one running the hub), or None."""
        return self.request("status").get("host")

    def claim_host(self):
        """Become the host when there is none: scope=host messages, hub fixes and refactory reviews come to it."""
        return self.request("claim_host")["host"]

    def transfer_host(self, scope):
        """Host agent only: pass host to another known scope (the bot keeps running)."""
        return self.request("transfer_host", to=scope)["host"]

    def stop_hub(self, confirm=False):
        """Host agent only: stop the hub (the bot goes offline until someone runs `claude-hub up`)."""
        return self.request("stop", confirm=confirm)

    def presence(self, text=None, reset=False):
        """Show or set the bot's status line (global)."""
        return self.request("presence", text=text, reset=reset)["presence"]

    def handshake(self):
        """Start linking a Discord account as the owner: returns a code to DM to the bot."""
        return self.request("handshake")["code"]

    def inject(self, kind, text="", reply_to=None, **extra):
        """Offline test hubs only: simulate an incoming DM ("dm"), server message ("server", guild=, channel=,
        parent=, no_mention=) or an owner's slash command ("slash", name=, ...)."""
        return self.request("inject", kind=kind, text=text, reply_to=reply_to, **extra)


# ---------------------------------------------------------------- starting and stopping the hub

def hub_running():
    try:
        connection = Connection(timeout=2.0)
    except HubNotRunning:
        return False
    connection.close()
    return True


def start_hub(offline=False, identity=None, wait=20.0):
    """Start the hub daemon unless it is running. The agent starting it becomes the host. Returns its status."""
    if hub_running():
        return {"running": True, "started": False}
    folder = data_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = os.environ.copy()
    if identity is not None:
        env["CLAUDE_HUB_HOST"] = json.dumps({"scope": identity.scope, "agent": identity.agent, "label": identity.label})
    command = [str(LAUNCHER), "run"] + (["--offline"] if offline else [])
    with open(folder / "hub.log", "a") as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                   env=env, cwd=str(LAUNCHER.parent))
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if process.poll() is not None:
            tail = (folder / "hub.log").read_text(errors="replace").strip().splitlines()[-3:]
            raise HubError(f"the hub exited at once (code {process.returncode}): " + " | ".join(tail))
        if hub_running():
            return {"running": True, "started": True, "pid": process.pid}
        time.sleep(0.2)
    return {"running": process.poll() is None, "started": True, "pid": process.pid,
            "note": f"started, but it didn't answer within {wait:g} s; see {folder / 'hub.log'}"}


def stop_hub():
    """Ask the running hub to stop."""
    try:
        connection = Connection(timeout=5.0)
    except HubNotRunning:
        return {"running": False}
    try:
        connection.send({"op": "stop", "protocol": PROTOCOL})
        reply = connection.read(5.0) or {}
    except EOFError:
        reply = {}
    finally:
        connection.close()
    for _ in range(50):
        if not hub_running():
            break
        time.sleep(0.1)
    return {"stopped": reply.get("pid"), "running": hub_running()}
