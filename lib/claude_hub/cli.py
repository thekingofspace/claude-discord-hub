"""The `claude-hub` command, built on the claude_hub library (one implementation of the protocol).

Every command takes --scope/--agent (default: $CLAUDE_HUB_SCOPE or the nearest .claude/hub.json). Output is
JSON (listen prints one event per line). Exit codes: 1 refused, 2 hub not running, 3 protocol mismatch.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .client import Client, hub_running, resolve_identity, start_hub
from .protocol import HOME_DIR, HubError, HubNotRunning, ProtocolMismatch, normalize_color, slug

HUB_COMMANDS = {"run", "migrate", "set-token", "token-status"}       # handled by hub.py itself
REMOVED = {"queue-set", "queue-get", "task-done", "task-get", "task-list"}


def out(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def client(options, required=True):
    return Client(scope=options.scope, agent=options.agent, required=required,
                  role="helper" if getattr(options, "helper", False) else None)


def read_text(value):
    return sys.stdin.read().rstrip("\n") if value == "-" else (value or "")


# ---------------------------------------------------------------- commands

def cmd_up(options):
    identity = resolve_identity(options.scope, options.agent, required=False)
    out(start_hub(offline=options.offline, identity=identity))


def cmd_stop(options):
    out(client(options).stop_hub(confirm=options.confirm))


def cmd_status(options):
    if not hub_running():
        identity = resolve_identity(options.scope, options.agent, required=False)
        token = subprocess.run([sys.executable, "-I", str(HOME_DIR / "hub.py"), "token-status"], capture_output=True,
                               text=True).stdout
        out({"hub_running": False, "note": "start it with `claude-hub up`", "you": vars(identity) if identity else None,
             "token": (json.loads(token) if token.strip() else {}).get("token", "unknown")})
        return
    status = client(options, required=False).status()
    status["hub_running"] = True
    out(status)


def cmd_list(options):
    out(client(options, required=False).request("status")["scopes"])


def cmd_host(options):
    hub = client(options, required=bool(options.claim or options.transfer))
    if options.claim:
        out(hub.claim_host())
    elif options.transfer:
        out(hub.transfer_host(options.transfer))
    else:
        out(hub.request("status").get("host"))


def cmd_listen(options):
    for event in client(options).listen(quiet=options.quiet, limit=options.limit, timeout=options.timeout):
        print(json.dumps(event, ensure_ascii=False), flush=True)


def cmd_send(options):
    embed = None
    if options.embed:
        raw = options.embed if options.embed.lstrip().startswith("{") else Path(options.embed).read_text(encoding="utf-8")
        embed = json.loads(raw)
    print(client(options).send(read_text(options.text), files=options.file, reply=options.reply,
                               channel=options.channel, embed=embed))


def cmd_presence(options):
    print(client(options, required=False).presence(options.text, options.reset))


def cmd_handshake(options):
    print(client(options, required=False).handshake())
    print("DM this code to the bot from the Discord account that should own it.", file=sys.stderr)


def cmd_init(options):
    scope = slug(options.scope or Path(os.getcwd()).name)
    root = Path(options.root or os.getcwd()).resolve()
    target = root / ".claude" / "hub.json"
    if target.exists() and not options.force:
        sys.exit(f"{target} exists (pass --force to replace it)")
    data = {"scope": scope, "label": options.label or scope, "sources": {"dms": True, "servers": [], "channels": []}}
    if options.color:
        if normalize_color(options.color) is None:
            sys.exit("--color takes #RRGGBB")
        data["color"] = options.color
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    out({"written": str(target), **data})


def cmd_inject(options):
    extra = {key: value for key, value in (("guild", options.guild), ("channel", options.channel),
                                           ("parent", options.parent), ("name", options.name), ("to", options.to),
                                           ("item", options.item), ("message", options.message),
                                           ("answer", options.answer), ("user", options.user),
                                           ("path", options.path)) if value is not None}
    if options.remove:
        extra["remove"] = True
    if options.no_mention:
        extra["no_mention"] = True
    if options.confirm:
        extra["confirm"] = True
    if options.on is not None:
        extra["on"] = options.on == "on"
    out(client(options, required=False).inject(options.kind, read_text(options.text), options.reply_to, **extra))


def cmd_poll(options):
    options_list = []
    for value in options.option:
        label, _, description = value.partition("::")
        options_list.append({"label": label.strip(), "description": description.strip()})
    out(client(options).poll(options.question, options_list, multi=options.multi, timeout=options.timeout,
                             channel=options.channel, wait=not options.no_wait))


def cmd_tell(options):
    out(client(options).tell(options.to, read_text(options.text), options.file, options.reply_to, options.quiet))


def cmd_delegate(options):
    out(client(options).delegate(read_text(options.brief), options.to, options.file, options.reason))


def cmd_job(options):
    hub = client(options)
    if options.command == "job-update":
        out(hub.job_update(options.job, read_text(options.text)))
    elif options.command == "job-done":
        out(hub.job_done(options.job, options.status, read_text(options.result), options.file))
    elif options.command == "job-get":
        out(hub.job_get(options.job))
    else:
        out(hub.job_list(options.all))


def web_text(result):
    """The web as short text (it is read by agents: every line costs tokens)."""
    if not result.get("enabled", True):
        return result.get("message", "the refactory web is off")
    lines = []

    def item_lines(items, pad):
        for item in items:
            lines.append(f"{pad}  - {item['id']} [{item['kind']}] {item['title']}: {item['reason']}")

    def node_lines(node, pad=""):
        lines.append(f"{pad}{node['path']}: {node['title']} -- when: {node['when']}")
        item_lines(node.get("items") or [], pad)
        for child in node.get("children") or []:
            if isinstance(child, dict):
                node_lines(child, pad + "  ")
            else:
                lines.append(f"{pad}  > {child}")
    if "node" in result:
        node_lines(result["node"])
    for node in result.get("top") or []:
        node_lines(node)
    for node in result.get("nodes") or []:
        node_lines(node)
    return "\n".join(lines) if lines else "(nothing in the web matches; try `claude-hub refactory web show`)"


def cmd_web(hub, options):
    step = options.web_action
    if step == "show":
        result = hub.web_show(options.path, options.depth)
        print(json.dumps(result, indent=2, ensure_ascii=False) if options.json else web_text(result))
    elif step == "find":
        result = hub.web_find(" ".join(options.text), options.limit)
        print(json.dumps(result, indent=2, ensure_ascii=False) if options.json else web_text(result))
    elif step == "add":
        out(hub.web_add(options.path, options.title, options.when, options.keyword, options.parent))
    elif step == "link":
        out(hub.web_link(options.path, options.item))
    elif step == "unlink":
        out(hub.web_unlink(options.path, options.item))
    elif step == "remove":
        out(hub.web_remove(options.path, options.recursive))
    elif step == "toggle":
        out({"enabled": hub.web_toggle(None if options.state is None else options.state == "on")})


def cmd_refactory(options):
    hub = client(options)
    action = options.action
    if action == "new":
        out(hub.refactory_new(options.title, options.reason, options.kind, options.tag, options.web))
    elif action == "web":
        cmd_web(hub, options)
    elif action in ("list", "search"):
        out(hub.refactory_search(" ".join(options.text) or None, options.kind, options.tag_filter, options.creator))
    elif action == "get":
        mode = "write" if options.write else "read"
        out(hub.refactory_get(options.item, mode, options.reason, wait=not options.no_wait, timeout=options.timeout))
    elif action == "request":
        out(hub.refactory_request(options.request))
    elif action == "review":
        if options.allow == options.deny:
            sys.exit("give exactly one of --allow or --deny")
        out(hub.refactory_review(options.request, options.allow, options.why or ""))
    elif action == "release":
        out(hub.refactory_release(options.item))
    elif action == "update":
        out(hub.refactory_update(options.item, options.title, options.reason, options.tag if options.tag else None))
    elif action == "condition":
        out(hub.refactory_condition(options.item, options.text, options.clear))
    elif action == "delete":
        out(hub.refactory_delete(options.item))
    elif action == "clear":
        out(hub.refactory_clear(options.confirm))
    elif action == "reviews":
        out(hub.refactory_reviews(None if options.state is None else options.state == "on"))


HANDLERS = {"up": cmd_up, "stop": cmd_stop, "status": cmd_status, "list": cmd_list, "host": cmd_host,
            "listen": cmd_listen, "send": cmd_send, "presence": cmd_presence, "handshake": cmd_handshake,
            "init": cmd_init, "inject": cmd_inject, "refactory": cmd_refactory, "poll": cmd_poll,
            "tell": cmd_tell, "delegate": cmd_delegate, "job-update": cmd_job, "job-done": cmd_job, "job-get": cmd_job, "job-list": cmd_job}


def parser():
    top = argparse.ArgumentParser(prog="claude-hub", description="One Discord bot shared by every Claude Code agent.",
                                  epilog="guide: docs/discord-hub.md in the hub's folder")
    top.add_argument("--scope", help="this agent's scope (default: $CLAUDE_HUB_SCOPE or .claude/hub.json)")
    top.add_argument("--agent", help="this agent's name within its scope (default: main)")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--scope", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("--agent", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    commands = top.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, help_text, **kwargs):
        return commands.add_parser(name, help=help_text, parents=[common], **kwargs)

    up = add("up", "start the hub as a detached daemon unless it runs (the starting agent becomes host)")
    up.add_argument("--offline", action="store_true", help="a test hub without Discord ($CLAUDE_HUB_DATA)")
    stop = add("stop", "stop the hub (host agent only)")
    stop.add_argument("--confirm", action="store_true")
    add("status", "the hub, its host, scopes and agents as JSON (never the token)")
    add("list", "every scope: label, colour, agents, host, what each hears")
    host = add("host", "show the host agent, claim host, or pass it on")
    host.add_argument("--claim", action="store_true", help="become host when there is none")
    host.add_argument("--transfer", metavar="SCOPE", help="host only: make another scope the host")
    listen = add("listen", "wait for events for this agent, print them (one JSON per line), exit; re-arm after")
    listen.add_argument("--quiet", type=float, default=2.5, help="end the batch after this many quiet seconds")
    listen.add_argument("--limit", type=float, default=12.0, help="never collect a batch longer than this")
    listen.add_argument("--timeout", type=float, help="give up (print nothing) after this many seconds")
    listen.add_argument("--helper", action="store_true", help="listen as a helper (takes jobs other agents hand out)")
    poll = add("poll", "ask the owner with a Discord poll and wait for the vote (Other is always added)")
    poll.add_argument("question")
    poll.add_argument("--option", action="append", required=True,
                      help="an option (up to 9); 'Label::description' adds a description")
    poll.add_argument("--multi", action="store_true", help="allow several choices")
    poll.add_argument("--timeout", type=float, default=1800, help="seconds to wait for the vote (default 1800)")
    poll.add_argument("--channel", type=int, help="a channel id instead of the owner's DM")
    poll.add_argument("--no-wait", action="store_true", help="print the poll id and return")
    tell = add("tell", "message another agent (it arrives in its listen stream as an agent_message)")
    tell.add_argument("to", help="a scope, scope/agent, host or all")
    tell.add_argument("text", help="the message; - reads stdin")
    tell.add_argument("--file", action="append", default=[])
    tell.add_argument("--reply-to", dest="reply_to", help="the id of the agent_message this answers")
    tell.add_argument("--quiet", action="store_true", help="don't show the owner a copy in Discord")
    delegate = add("delegate", "hand a job to a helper agent (its updates and result come to your listen)")
    delegate.add_argument("brief", help="what to do; - reads stdin")
    delegate.add_argument("--to", help="a helper's scope (default: the first idle helper)")
    delegate.add_argument("--file", action="append", default=[])
    delegate.add_argument("--reason")
    job_update = add("job-update", "helper: report progress on a job")
    job_update.add_argument("job")
    job_update.add_argument("text")
    job_done = add("job-done", "helper: finish a job")
    job_done.add_argument("job")
    job_done.add_argument("--status", choices=["passed", "failed"], required=True)
    job_done.add_argument("--result", default="", help="the result; - reads stdin")
    job_done.add_argument("--file", action="append", default=[])
    for name in ("job-get", "job-list"):
        job = add(name, "one job (yours or handed to you)" if name == "job-get" else "your jobs (given or taken)")
        if name == "job-get":
            job.add_argument("job")
        else:
            job.add_argument("--all", action="store_true")
    for sub in (job_update, job_done):
        sub.add_argument("--helper", action="store_true", default=True, help=argparse.SUPPRESS)
    send = add("send", "send a message as this agent (a card in its colour)")
    send.add_argument("text", nargs="?", default="", help="text; - reads stdin")
    send.add_argument("--file", action="append", default=[], help="attach a file (up to 10)")
    send.add_argument("--reply", type=int, help="the Discord message id it answers (an event's id)")
    send.add_argument("--channel", type=int, help="a channel id instead of the owner's DM")
    send.add_argument("--embed", help="an embed (JSON or a JSON file), shown as text in the card")
    presence = add("presence", "show or set the bot's status line")
    presence.add_argument("text", nargs="?")
    presence.add_argument("--reset", action="store_true")
    add("handshake", "link a Discord account as the owner (prints a code to DM to the bot)")
    init = add("init", "write .claude/hub.json for a project")
    init.add_argument("--label", help="the name shown on its messages")
    init.add_argument("--color", help="its colour, #RRGGBB (default: assigned by the hub)")
    init.add_argument("--root", help="the project folder (default: here)")
    init.add_argument("--force", action="store_true")
    inject = add("inject", "offline test hub only: simulate Discord")
    inject.add_argument("kind", choices=["dm", "server", "slash", "vote"])
    inject.add_argument("--message", type=int, help="vote: the poll message id")
    inject.add_argument("--answer", type=int, help="vote: the answer number (from 1)")
    inject.add_argument("--user", type=int, help="dm or vote: the Discord user id")
    inject.add_argument("--remove", action="store_true", help="vote: take the vote back")
    inject.add_argument("text", nargs="?", default="")
    inject.add_argument("--reply-to", type=int)
    inject.add_argument("--guild", type=int)
    inject.add_argument("--channel", type=int)
    inject.add_argument("--parent", type=int)
    inject.add_argument("--no-mention", action="store_true")
    inject.add_argument("--name", help="slash command name (list, host, stop, refactorylist, ...)")
    inject.add_argument("--to", help="/host: the scope")
    inject.add_argument("--item", help="/refactoryremove, /refactorycondition, /refactoryunlink: the item")
    inject.add_argument("--path", help="/refactoryweb, /refactoryunlink: the web path")
    inject.add_argument("--confirm", action="store_true", help="press the confirm button")
    inject.add_argument("--on", choices=["on", "off"], help="/refactoryconditions, /refactoryweb toggle")

    refactory = add("refactory", "the shared refactory: notes, utilities and tools (through the hub only)")
    actions = refactory.add_subparsers(dest="action", required=True)

    def action(name, help_text):
        return actions.add_parser(name, help=help_text, parents=[common])

    new = action("new", "register a new item; prints it and a write grant with its path")
    new.add_argument("--title", required=True)
    new.add_argument("--reason", required=True, help="short: why it exists, who it helps")
    new.add_argument("--kind", default="note", choices=["note", "util", "tool", "other"])
    new.add_argument("--tag", action="append", default=[])
    new.add_argument("--web", help="a web node path to link the new item under")
    web = action("web", "the refactory web: topics that point at items (find, show, add, link, unlink, remove, toggle)")
    steps = web.add_subparsers(dest="web_action", required=True)

    def step(name, help_text):
        return steps.add_parser(name, help=help_text, parents=[common])
    show = step("show", "a node (or the top) with its children's when-lines and its items, as short text")
    show.add_argument("path", nargs="?")
    show.add_argument("--depth", type=int, default=1)
    show.add_argument("--json", action="store_true")
    find = step("find", "the topics matching a task, best first, with their items")
    find.add_argument("text", nargs="+")
    find.add_argument("--limit", type=int, default=5)
    find.add_argument("--json", action="store_true")
    add_node = step("add", "a new topic")
    add_node.add_argument("path", help="e.g. code/luau (its parent must exist unless top level)")
    add_node.add_argument("--title", required=True)
    add_node.add_argument("--when", required=True, help="one line: when an agent should follow this topic")
    add_node.add_argument("--keyword", action="append", default=[])
    add_node.add_argument("--parent", action="append", default=[], help="also list it under this node")
    link = step("link", "point a topic at an item")
    link.add_argument("path")
    link.add_argument("item")
    unlink = step("unlink", "take an item off a topic")
    unlink.add_argument("path")
    unlink.add_argument("item")
    remove = step("remove", "remove a topic (the host, the owner or its creator)")
    remove.add_argument("path")
    remove.add_argument("--recursive", action="store_true")
    toggle = step("toggle", "show whether the web is on; the host may switch it")
    toggle.add_argument("state", nargs="?", choices=["on", "off"])
    for name in ("list", "search"):
        finder = action(name, "index entries (never a folder listing)")
        finder.add_argument("text", nargs="*")
        finder.add_argument("--kind")
        finder.add_argument("--tag", dest="tag_filter")
        finder.add_argument("--creator", help="a scope")
    get = action("get", "a grant (and the path) to read or write an item")
    mode = get.add_mutually_exclusive_group()
    mode.add_argument("--read", action="store_true")
    mode.add_argument("--write", action="store_true")
    get.add_argument("item")
    get.add_argument("--reason", help="why you need it (required for a conditioned item while reviews are on)")
    get.add_argument("--no-wait", action="store_true", help="don't wait for a host review; print the request")
    get.add_argument("--timeout", type=float)
    request = action("request", "the state of your review request")
    request.add_argument("request")
    review = action("review", "host only: answer a review request")
    review.add_argument("request")
    review.add_argument("--allow", action="store_true")
    review.add_argument("--deny", action="store_true")
    review.add_argument("why", nargs="?", default="")
    release = action("release", "end your grant on an item")
    release.add_argument("item")
    update = action("update", "change an item's title, reason or tags")
    update.add_argument("item")
    update.add_argument("--title")
    update.add_argument("--reason")
    update.add_argument("--tag", action="append", default=[])
    condition = action("condition", "set or clear the condition on using an item")
    condition.add_argument("item")
    condition.add_argument("text", nargs="?")
    condition.add_argument("--clear", action="store_true")
    delete = action("delete", "delete an item (its creator or the host)")
    delete.add_argument("item")
    clear = action("clear", "host only: delete every item")
    clear.add_argument("--confirm", action="store_true")
    reviews = action("reviews", "show (or, host only, set) host reviews of conditioned items")
    reviews.add_argument("state", nargs="?", choices=["on", "off"])
    return top


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    rest = list(argv)
    while rest[:1] and rest[0] in ("--scope", "--agent"):      # global options before the command
        rest = rest[2:]
    words = [arg for arg in rest if not arg.startswith("-")]
    if rest and rest[0] in HUB_COMMANDS:
        os.execv(sys.executable, [sys.executable, "-I", str(HOME_DIR / "hub.py")] + rest)
    if words and words[0] in REMOVED:
        print(json.dumps({"removed": words[0], "note": "the hub has no /queue or /task any more; nothing was done"}))
        return 0
    options = parser().parse_args(argv)
    try:
        HANDLERS[options.command](options)
    except ProtocolMismatch as problem:
        print(f"claude-hub: {problem}", file=sys.stderr)
        return 3
    except HubNotRunning as problem:
        print(f"claude-hub: {problem}", file=sys.stderr)
        return 2
    except HubError as problem:
        print(f"claude-hub: {problem}", file=sys.stderr)
        return 1
    return 0
