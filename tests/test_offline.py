"""End-to-end tests against an offline hub (no Discord): routing, sources, colours, Components V2 cards, the
host, plugins, the daemon lifecycle, the refactory and set-token. Uses the claude_hub library directly.

    python3 tests/test_offline.py          (needs only the standard library; the card check also uses the venv)
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
WORK = Path(tempfile.mkdtemp(prefix="claude-hub-test-"))
DATA, PLUGINS, HOME = WORK / "data", WORK / "plugins", WORK / "cwd"
for folder in (DATA, PLUGINS, HOME):
    folder.mkdir()
os.environ.update(CLAUDE_HUB_DATA=str(DATA), CLAUDE_HUB_PLUGINS=str(PLUGINS))
for name in ("CLAUDE_HUB_SCOPE", "CLAUDE_HUB_AGENT", "CLAUDE_HUB_LABEL"):
    os.environ.pop(name, None)
os.chdir(HOME)
(DATA / "config.json").write_text(json.dumps({"listening_grace_seconds": 2, "refactory_review_minutes": 0.1,
                                              "poll_seconds": 0.2, "owner_id": 42, "helper_release_seconds": 2}))
OWNER = 42
(PLUGINS / "good.py").write_text('''from claude_hub import Plugin

class Tagger(Plugin):
    name = "tagger"

    def on_event(self, event):
        if "plug" in (event.get("text") or ""):
            event["text"] += " [seen by tagger]"
        return event
''')
(PLUGINS / "bad.py").write_text('''from claude_hub import Plugin

class Broken(Plugin):
    name = "broken"

    def on_event(self, event):
        raise RuntimeError("this plugin is broken on purpose")
''')

from claude_hub import Client, Connection, HubError, PROTOCOL, ProtocolMismatch, hub_running, stop_hub  # noqa: E402

LAUNCHER = ROOT / "claude-hub"
VENV_PYTHON = ROOT / "venv" / "bin" / "python"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"   [{str(detail)[:400]}]" if detail and not ok else ""), flush=True)


def agent(scope, label=None, **kwargs):
    return Client(scope=scope, label=label or scope.title(), **kwargs)


def heard(client, timeout=1.5):
    return client.listen(quiet=0.4, limit=3, timeout=timeout)


def sent():
    path = DATA / "offline_sent.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def cli(*args, stdin=None):
    return subprocess.run([str(LAUNCHER), *args], capture_output=True, text=True, input=stdin, timeout=60, cwd=HOME)


def wait_for(condition, seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


# ---------------------------------------------------------------- start: a detached daemon outlives its starter
starter = subprocess.Popen(["bash", "-c", f'"{LAUNCHER}" --scope hostproj up --offline; sleep 60'],
                           start_new_session=True, cwd=HOME, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
check("up starts the hub", wait_for(hub_running))
os.killpg(starter.pid, signal.SIGKILL)
time.sleep(1.0)
check("the hub survives killing the starter's whole process group", hub_running())
pid = Client(required=False).status()["pid"]
os.kill(pid, signal.SIGHUP)
time.sleep(0.5)
check("a hangup doesn't stop it", hub_running())
again = json.loads(cli("--scope", "hostproj", "up", "--offline").stdout)
check("a second up starts nothing", again.get("started") is False, again)

# ---------------------------------------------------------------- the protocol is fixed and versioned
connection = Connection()
connection.send({"op": "status", "protocol": PROTOCOL + 1})
reply = connection.read(5)
connection.close()
check("a client with another protocol version is refused, saying which side to update",
      reply.get("error") == "protocol_mismatch" and "running hub is older" in reply.get("message", ""), reply)
connection = Connection()
connection.send({"op": "status"})
reply = connection.read(5)
connection.close()
check("a client without a protocol number is refused", reply.get("error") == "protocol_mismatch"
      and "update its claude_hub library" in reply.get("message", ""), reply)

# ---------------------------------------------------------------- agents
host = agent("hostproj", "Host Project")
alpha = agent("alpha", "Alpha Project")
beta = agent("beta", "Beta Project")
srv = agent("srv", "Server Watcher", sources={"dms": False, "servers": ["111"], "channels": []})
chan = agent("chan", "Channel Reader", sources={"dms": False, "all_messages": ["77"]})
first = heard(host)
notices = [event for event in first if event["event"] == "host_notice"]
check("the first-start host gets the host notice once, saying it has full refactory permission",
      len(notices) == 1 and "full Refactory permission" in notices[0]["text"], first)
for client in (alpha, beta, srv, chan):
    heard(client, 0.5)                           # register them; first listens start from now

st = host.status()
check("status shows the host", st["host"]["scope"] == "hostproj", st["host"])
colors = {scope: info["color"] for scope, info in st["scopes"].items()}
check("every scope gets its own colour", len(set(colors.values())) == len(colors), colors)
heard(alpha, 0.3)
check("colours are stable", host.status()["scopes"]["alpha"]["color"] == colors["alpha"])
custom = agent("custom", "Custom", color="#123456")
heard(custom, 0.3)
check("hub.json colour overrides the assigned one", host.status()["scopes"]["custom"]["color"] == "#123456")

# ---------------------------------------------------------------- routing


def inject(*args, **kwargs):
    return host.inject(*args, **kwargs)


inject("dm", "build the thing\nscope=alpha")
a, b = heard(alpha), heard(beta, 0.8)
check("a scope line reaches only that scope", a and a[-1]["text"] == "build the thing" and a[-1]["routed_by"] == "scope_line"
      and not b, (a, b))
inject("dm", "everyone, please\nSCOPE=all")
a, b, s = heard(alpha), heard(beta), heard(srv, 0.8)
check("scope=all reaches every agent that hears DMs", a and b and a[-1]["routed_by"] == "scope_all", (a, b))
check("an agent with DMs off hears no DMs, even scope=all", not [e for e in s if e["event"] == "dm"], s)
inject("dm", "status?")
h, a, b, s = heard(host), heard(alpha, 0.8), heard(beta, 0.8), heard(srv, 0.8)
host_seen = list(h)       # host events taken here (a plugin failure may be among them) count for later checks
check("a plain message (no scope line, not a reply) goes to the host only",
      h and h[-1]["routed_by"] == "default_host" and not [e for e in a + b if e["event"] == "dm"], (h, a, b))
check("...not to an agent with DMs off", not [e for e in s if e["event"] == "dm"], s)
answer = inject("dm", "hello\nscope=nobody")
check("an unknown scope is answered with the known scopes", answer["entry"] is None and "`alpha`" in answer["answer"]
      and "scope=all" in answer["answer"], answer)
check("...and reaches nobody", not heard(alpha, 0.8))

# agent to agent (the "listen port")
told = alpha.tell("beta", "found a bug in your parser")
b, a = heard(beta), heard(alpha, 0.8)
check("tell reaches the named scope as an agent_message (not the sender)", b and b[-1]["event"] == "agent_message"
      and b[-1]["from"].startswith("alpha/") and b[-1]["text"] == "found a bug in your parser"
      and not [e for e in a if e["event"] == "agent_message"], (b, a))
beta.tell(b[-1]["from"], "thanks, fixed", reply_to=b[-1]["id"], quiet=True)
a = heard(alpha)
check("the answer comes back to the sender with reply_to", a and a[-1]["event"] == "agent_message"
      and a[-1]["reply_to"] == told["id"] and a[-1]["text"] == "thanks, fixed", a)
alpha.tell("srv", "you hear me even with DMs off", quiet=True)
s = heard(srv)
check("an agent with DMs off still hears agent messages", s and s[-1]["event"] == "agent_message", s)
alpha.tell("all", "heads up, everyone", quiet=True)
b, s, a = heard(beta), heard(srv), heard(alpha, 0.8)
check("tell all reaches every other agent but not the sender", b and s and b[-1]["text"] == "heads up, everyone"
      and not [e for e in a if e["event"] == "agent_message"], (b, s, a))
alpha.tell("host", "a hub question", quiet=True)
h = heard(host)
check("tell host reaches the host agent", h and h[-1]["event"] == "agent_message" and h[-1]["text"] == "a hub question", h)
try:
    alpha.tell("nobody", "hello?")
    check("tell to an unknown scope is refused", False)
except Exception as problem:
    check("tell to an unknown scope is refused", "no scope" in str(problem), problem)
for _ in range(40):                     # let the copy go out before the card tests below look at sent cards
    if not list((DATA / "outbox").glob("*.json")):
        break
    time.sleep(0.25)
time.sleep(0.5)
copies = [path.read_text() for folder in (DATA / "outbox", DATA / "sent") if folder.exists() for path in folder.glob("*.json")]
check("the owner gets a short copy of an agent message", any(told["id"] in text for text in copies), len(copies))

# sending: a Components V2 card in the scope's colour, saying who it answers
asked = inject("dm", "beta, can you check the logs?\nscope=beta")
heard(beta)
beta.send("Checked: all clean.", reply=asked["id"])
check("send is delivered", wait_for(lambda: sent() and sent()[-1].get("scope") == "beta" and sent()[-1]["kind"] == "card", 5))
card = sent()[-1]
container = card["payload"]["components"][0]
header = container["components"][0]["content"]
check("the card is Components V2 (flag 1<<15), a container in beta's colour",
      card["payload"]["flags"] == 1 << 15 and container["type"] == 17
      and container["accent_color"] == int(colors["beta"].lstrip("#"), 16), card)
check("its header names the sender and who it replies to", "Beta Project" in header and "`main`" in header
      and "↪ tester" in header and "beta, can you check" in header, header)
check("its text follows the header", container["components"][1]["content"] == "Checked: all clean.")
inject("dm", "thanks!", reply_to=card["id"])
b, a = heard(beta), heard(alpha, 0.8)
check("a reply to an agent's card goes to that agent", b and b[-1]["routed_by"] == "reply" and not a, (b, a))
image = WORK / "shot.png"
image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
note = WORK / "notes.txt"
note.write_text("notes")
alpha.send("x" * 5000, files=[str(image), str(note)])
wait_for(lambda: len([s for s in sent() if s.get("scope") == "alpha"]) >= 2, 5)
cards = [s for s in sent() if s.get("scope") == "alpha"][-2:]
last = cards[-1]["payload"]["components"][0]["components"]
check("long text splits across cards within the limits; images become a gallery, other files file components",
      len(cards) == 2 and all(sum(len(c.get("content", "")) for c in s["payload"]["components"][0]["components"]) <= 4000
                              for s in cards)
      and any(c["type"] == 12 for c in last) and any(c["type"] == 13 for c in last)
      and set(cards[-1]["files"]) == {"shot.png", "notes.txt"}, cards)
if VENV_PYTHON.exists():
    probe = subprocess.run([str(VENV_PYTHON), "-I", "-c", f"""
import json, sys
sys.path.insert(0, {str(ROOT)!r})
import hub
card = json.loads(sys.stdin.read())
made = hub.view_from_card(card).to_components()
def strip(value):
    if isinstance(value, dict):
        return {{k: strip(v) for k, v in value.items() if k not in ("id", "spoiler")}}
    if isinstance(value, list):
        return [strip(v) for v in value]
    return value
print(json.dumps(strip(made) == strip(card["components"])))
"""], input=json.dumps(cards[-1]["payload"]), capture_output=True, text=True, cwd=HOME)
    check("discord.py builds exactly that card (LayoutView)", probe.stdout.strip() == "true", probe.stdout + probe.stderr)

# server sources
inject("server", "anyone here?", guild=111, channel=5)
s, a = heard(srv), heard(alpha, 0.8)
check("a server mention reaches the scope that subscribed to that server only", s and s[-1]["event"] == "server" and not a, (s, a))
ignored = inject("server", "hello", guild=222, channel=6)
check("a server nobody subscribed to isn't relayed", "ignored" in ignored, ignored)
inject("server", "no mention needed here", guild=999, channel=77, no_mention=True)
c = heard(chan)
check("an all_messages channel relays messages without a mention", c and c[-1]["text"] == "no mention needed here", c)

# plugins
inject("dm", "plug check\nscope=alpha")
a = heard(alpha)
st = host.status()
check("a plugin hook runs (on_event changed the text)", a and a[-1]["text"].endswith("[seen by tagger]"), a)
check("a failing plugin is disabled and the hub keeps running", "broken" not in st["plugins"] and "tagger" in st["plugins"]
      and any(item["plugin"] == "broken" for item in st["plugin_failures"]) and hub_running(), st["plugins"])
h = host_seen + heard(host)
check("the host is told about the failed plugin", any(e["event"] == "plugin_failed" for e in h), h)

# scope=host and host transfer
inject("dm", "hub question\nscope=host")
h, a = heard(host), heard(alpha, 0.8)
check("scope=host reaches only the host agent", h and h[-1]["routed_by"] == "scope_host" and not a, (h, a))
try:
    alpha.transfer_host("beta")
    check("a non-host can't pass host on", False)
except HubError:
    check("a non-host can't pass host on", True)
host.transfer_host("alpha")
inject("dm", "who is host?\nscope=host")
a, h = heard(alpha), heard(host, 0.8)
check("after a transfer, scope=host reaches the new host", a and a[-1]["text"] == "who is host?"
      and not [e for e in h if e.get("routed_by") == "scope_host"], (a, h))
inject("slash", name="host", to="hostproj")
check("the owner's /host passes it back", host.status()["host"]["scope"] == "hostproj")
listing = inject("slash", name="list")["cards"][0]["components"]
texts = " ".join(c["components"][0]["content"] for c in listing if c["type"] == 17)
check("/list shows every scope with its colour, agents, host and sources", all(scope in texts for scope in
      ("scope=alpha", "scope=beta", "scope=srv")) and "**host**" in texts and "colour #" in texts and "hears:" in texts, texts)

# delivery while an agent is away
inject("dm", "while you were away\nscope=beta")
inject("dm", "for gamma\nscope=custom")
time.sleep(0.5)
b, g = heard(beta), heard(custom)
check("events for a disconnected agent wait for it", b and b[-1]["text"] == "while you were away", b)
check("...and for a scope whose agent isn't listening yet", g and g[-1]["text"] == "for gamma", g)

# ---------------------------------------------------------------- the refactory
try:
    alpha.refactory_new("Tiling notes", "")
    check("a refactory item needs a reason", False)
except HubError:
    check("a refactory item needs a reason", True)
made = alpha.refactory_new("Tiling notes", "how we lay floor tiles, for anyone building rooms", "note", ["rooms"])
other = alpha.refactory_new("Mesh helper", "a script that welds seams", "util")
item = made["item"]["id"]
check("new returns an id, its index entry and a write grant with the path", item.startswith("rf-")
      and made["grant"]["mode"] == "write" and made["grant"]["path"].endswith(item) and other["item"]["id"] != item, made)
found = beta.refactory_search("tiles")
check("search returns index entries only", [entry["id"] for entry in found] == [item] and "reason" in found[0], found)
try:
    beta.refactory_get(item, "write")
    check("a second writer is refused while the first holds its grant", False)
except HubError as problem:
    check("a second writer is refused while the first holds its grant", "being written" in str(problem), problem)
check("readers are fine alongside a writer", beta.refactory_get(item, "read")["mode"] == "read")
hosted = host.refactory_get(item, "write")
check("the host gets full access with no grant, even while another agent writes", hosted["mode"] == "host"
      and hosted["path"].endswith(item), hosted)
alpha.refactory_release(item)
check("after release another agent can write", beta.refactory_get(item, "write")["mode"] == "write")
beta.refactory_release(item)
alpha.refactory_condition(item, "only for room or level building")
guided = beta.refactory_get(item, "read")
check("with reviews off (the default) a conditioned item is granted at once, with the condition as guidance",
      guided["mode"] == "read" and guided["condition"] == "only for room or level building", guided)
host.refactory_reviews(True)
try:
    beta.refactory_get(item, "read")
    check("with reviews on, a conditioned item needs a reason", False)
except HubError as problem:
    check("with reviews on, a conditioned item needs a reason", "condition" in str(problem), problem)
pending = beta.refactory_get(item, "read", reason="building the lobby room", wait=False)["pending"]
h = heard(host)
review = [e for e in h if e["event"] == "refactory_review"]
check("the host agent gets the review request", review and review[-1]["request"] == pending["request"]
      and review[-1]["reason"] == "building the lobby room", h)
got = {}
waiter = threading.Thread(target=lambda: got.update(grant=beta.refactory_get(item, "read", reason="building the lobby room")))
waiter.start()
time.sleep(0.6)
pending2 = [r for r in [e for e in heard(host) if e["event"] == "refactory_review"]][-1]["request"]
host.refactory_review(pending2, True, "rooms are what it's for")
waiter.join(10)
check("allow returns a grant to the waiting requester", got.get("grant", {}).get("mode") == "read", got)
pending3 = beta.refactory_get(item, "read", reason="making a sword", wait=False)["pending"]["request"]
host.refactory_review(pending3, False, "a sword isn't a room")
try:
    beta.refactory_get(item, "read", reason="making a sword")    # a new request: deny it too, then poll the old one
except HubError:
    pass
status = beta.refactory_request(pending3)
check("deny returns the refusal and the host's why", status["status"] == "denied" and status["why"] == "a sword isn't a room", status)
heard(host, 0.5)
time.sleep(2.5)                                     # the host stops counting as listening
try:
    beta.refactory_get(item, "read", reason="building the lobby room")
    check("with no host listening the request fails clearly", False)
except HubError as problem:
    check("with no host listening the request fails clearly", "no host agent is listening" in str(problem), problem)
host.refactory_reviews(False)
try:
    beta.refactory_delete(item)
    check("only the creator or the host can delete", False)
except HubError:
    check("only the creator or the host can delete", True)
removed = inject("slash", name="refactoryremove", item=other["item"]["id"], confirm=True)
check("/refactoryremove removes the item and updates the index", removed["deleted"]["id"] == other["item"]["id"]
      and not alpha.refactory_search("helper"), removed)
pages = inject("slash", name="refactorylist")["cards"]
check("/refactorylist lists id, title, kind, reason and condition", item in json.dumps(pages)
      and "only for room or level building" in json.dumps(pages), pages)
# the refactory web: topics that point at items
alpha.web_add("code", "Write code", "writing or changing code in any language", ["code", "script", "programming"])
alpha.web_add("code/luau", "Luau", "writing Luau for a game", ["luau", "lua"])
alpha.web_add("code/any", "Any language", "helpers that apply to every language", ["any", "universal"])
alpha.web_add("make", "Make things", "building assets", ["make", "build"])
alpha.web_add("make/model", "Make a 3D model", "making or changing any 3D model, prop, character or outfit",
              ["model", "prop", "blender", "mesh"])
beta.web_add("rooms", "Rooms and levels", "building rooms or levels", ["room", "level"], parents=["make"])
modelling = beta.refactory_new("Model process", "the four approval phases", "note", web="make/model")
check("new --web links the item at once", modelling["item"]["web"] == ["make/model"], modelling["item"])
alpha.web_link("rooms", item)
alpha.web_link("code/any", item)
found = beta.web_find("I want to make a model")
check("find returns the matching topic first, with its items (compact)", found["nodes"]
      and found["nodes"][0]["path"] == "make/model" and found["nodes"][0]["items"][0]["id"] == modelling["item"]["id"]
      and set(found["nodes"][0]["items"][0]) == {"id", "title", "kind", "reason"}, found)
check("find matches luau", beta.web_find("write some luau")["nodes"][0]["path"] == "code/luau")
top = beta.web_show()
check("show with no path lists the top topics with their when-lines only", [node["path"] for node in top["top"]]
      == ["code", "make"] and "children" not in top["top"][0] and top["top"][0]["when"], top)
make = beta.web_show("make", depth=1)["node"]
check("a topic shows its children (when-lines) and items; a node can sit under two parents",
      [child["path"] for child in make["children"]] == ["make/model", "rooms"] and "children" not in make["children"][0], make)
deep = beta.web_show("make", depth=2)["node"]
check("depth 2 includes the children's items", deep["children"][1]["items"][0]["id"] == item, deep)
text = cli("--scope", "beta", "refactory", "web", "find", "make", "a", "model").stdout
check("the CLI prints the web as short text", "make/model: Make a 3D model -- when:" in text
      and modelling["item"]["id"] in text and "{" not in text, text)
try:
    beta.web_unlink("code/any", item)
    check("only the host, owner, node creator or linker can unlink", False)
except HubError:
    check("only the host, owner, node creator or linker can unlink", True)
try:
    beta.web_remove("code")
    check("a non-creator can't remove a topic", False)
except HubError:
    check("a non-creator can't remove a topic", True)
try:
    alpha.web_remove("code")
    check("a topic with children needs --recursive", False)
except HubError as problem:
    check("a topic with children needs --recursive", "recursive" in str(problem), problem)
alpha.web_unlink("code/any", item)
check("the linker can unlink; the item keeps its other links", alpha.web_show("code/any")["node"]["items"] == []
      and beta.web_show("rooms")["node"]["items"][0]["id"] == item)
inject("slash", name="refactoryunlink", path="rooms", item=item)
check("the owner's /refactoryunlink makes an item unlisted", not alpha.web_show("rooms")["node"]["items"])
listed = json.dumps(inject("slash", name="refactorylist")["cards"])
check("/refactorylist shows web paths or unlisted", "web: `make/model`" in listed and "unlisted" in listed, listed)
check("the host can remove a branch", host.web_remove("code", recursive=True) == ["code", "code/any", "code/luau"]
      and [node["path"] for node in beta.web_show()["top"]] == ["make"])
web_page = json.dumps(inject("slash", name="refactoryweb")["cards"])
check("/refactoryweb shows the tree with when-lines and items", "Make a 3D model" in web_page
      and modelling["item"]["id"] in web_page and "Rooms and levels" in web_page, web_page)
beta.refactory_delete(modelling["item"]["id"])
check("deleting an item removes its links", alpha.web_show("make/model")["node"]["items"] == [])
inject("slash", name="refactoryweb", on=False)
off = beta.web_find("make a model")
check("with the web off, show and find say so", off["enabled"] is False and "search" in off["message"]
      and beta.web_show()["enabled"] is False, off)
try:
    alpha.web_toggle(True)
    check("only the host (or the owner) switches the web", False)
except HubError:
    check("only the host (or the owner) switches the web", True)
check("the host switches it back on", host.web_toggle(True) is True and beta.web_show()["enabled"])
try:
    alpha.refactory_clear(confirm=True)
    check("only the host clears the refactory", False)
except HubError:
    check("only the host clears the refactory", True)
check("the host clears it with confirm", host.refactory_clear(confirm=True) == 1 and not beta.refactory_search())

# ---------------------------------------------------------------- set-token (dummy value)
dummy = "A" * 26 + "." + "B" * 6 + "." + "C" * 38
first = cli("set-token", stdin=dummy + "\n")
mode = oct((DATA / "token").stat().st_mode & 0o777) if (DATA / "token").exists() else None
check("set-token stores the token once, mode 0600, without echoing it", first.returncode == 0 and mode == "0o600"
      and dummy not in first.stdout + first.stderr, first.stdout + first.stderr)
second = cli("set-token", stdin=dummy + "\n")
check("a second set-token is refused without --replace", second.returncode != 0 and "doesn't change" in second.stderr
      and dummy not in second.stdout + second.stderr)
check("--replace swaps it", cli("set-token", "--replace", stdin=dummy + "\n").returncode == 0)
check("a value that isn't a token shape is refused", cli("set-token", "--replace", stdin="nope\n").returncode != 0)

# ---------------------------------------------------------------- an old single-project bridge folder
old = WORK / "old-bridge"
old.mkdir()
(old / "config.json").write_text(json.dumps({"project_name": "Test Project", "servers": [111], "trusted_channels": []}))
(old / "state.json").write_text("{}")
for name in ("bridge.sh", "wait_dm.sh", "bridge.py"):
    (old / name).write_text("# the old bridge\n")
migrated = json.loads(cli("migrate", str(old), "--import", "--install-shims").stdout)
check("migrate gives the scope DMs only (servers are opt-in) and installs shims", migrated["scope"] == "test-project"
      and migrated["sources"]["servers"] == [] and migrated["sources"]["dms"] and (old / "bridge.sh.pre-hub").exists(),
      migrated)
shim = subprocess.run([str(old / "bridge.sh"), "send", "via the old bridge"], capture_output=True, text=True, cwd=HOME)
check("the old bridge.sh send goes through the hub", shim.returncode == 0 and wait_for(
    lambda: sent()[-1].get("scope") == "test-project", 5), shim.stderr)
run = subprocess.run([str(old / "bridge.sh"), "run"], capture_output=True, text=True, cwd=HOME)
check("the old bridge.sh run never starts a second bot", json.loads(run.stdout).get("started") is False, run.stdout + run.stderr)

# ---------------------------------------------------------------- DiscordPoll


def poll_messages(client, poll):
    wait_for(lambda: client.request("poll_result", poll=poll)["messages"].get("poll"), 5)
    return client.request("poll_result", poll=poll)["messages"]


for bad, why in (([f"option {n}" for n in range(10)], "ten options"), (["Yes", "Other"], "an option named Other")):
    try:
        alpha.poll("Too many?", bad, wait=False)
        check(f"a poll with {why} is refused", False)
    except HubError:
        check(f"a poll with {why} is refused", True)
first_poll = alpha.poll("Which floor tile?", [{"label": "Checker", "description": "black and white"}, "Plain"],
                        wait=False)["poll"]
second_poll = beta.poll("Ship it today?", ["Yes", "No"], wait=False)["poll"]
first_ids, second_ids = poll_messages(alpha, first_poll), poll_messages(beta, second_poll)
posted = {item["id"]: item for item in sent()}
shape = posted[first_ids["poll"]]["payload"]
check("the poll is a native Discord poll with Other added last", shape["question"]["text"] == "Which floor tile?"
      and [a["poll_media"]["text"] for a in shape["answers"]] == ["Checker", "Plain", "Other (I'll type it)"]
      and shape["allow_multiselect"] is False and shape["duration"] >= 1, shape)
header = posted[first_ids["header"]]["payload"]["components"][0]
check("a card in the agent's colour says who asks and what the options mean",
      header["accent_color"] == int(colors["alpha"].lstrip("#"), 16) and "Alpha Project" in header["components"][0]["content"]
      and "black and white" in header["components"][0]["content"], header)
check("a vote from someone who isn't the owner doesn't count",
      not host.inject("vote", message=second_ids["poll"], answer=1, user=7)["counted"])
host.inject("vote", message=second_ids["poll"], answer=1, user=OWNER)
beta_answer = beta.poll_wait(second_poll, 10)
check("the vote reaches the agent whose poll it was", beta_answer.get("choice") == "Yes" and beta_answer["choices"] == ["Yes"],
      beta_answer)
check("the other agent's poll is still open", alpha.request("poll_result", poll=first_poll)["status"] == "open")
deleted = {item.get("target") for item in sent() if item["kind"] == "delete"}
check("the answered poll and its card are deleted", {second_ids["poll"], second_ids["header"]} <= deleted, deleted)
host.inject("vote", message=first_ids["poll"], answer=3, user=OWNER)
check("choosing Other posts a prompt asking for the answer", wait_for(lambda: any(
    item["kind"] == "poll_prompt" and "other answer for" in json.dumps(item["payload"]) for item in sent()), 5))
host.inject("dm", "terrazzo, please", user=OWNER)
other_answer = alpha.poll_wait(first_poll, 10)
check("the owner's next message is the Other answer", other_answer.get("choice") == "Other"
      and other_answer.get("text") == "terrazzo, please", other_answer)
check("...and it isn't routed to the agents as a DM", not [e for e in heard(alpha, 0.8) if e.get("text") == "terrazzo, please"])
prompt_id = alpha.request("poll_result", poll=first_poll)["messages"].get("prompt_deleted")
check("the prompt is deleted afterwards", prompt_id in {item.get("target") for item in sent() if item["kind"] == "delete"})
multi_poll = beta.poll("Which rooms?", ["Lab", "Office", "Yard"], multi=True, wait=False)["poll"]
multi_ids = poll_messages(beta, multi_poll)
host.inject("vote", message=multi_ids["poll"], answer=1, user=OWNER)
host.inject("vote", message=multi_ids["poll"], answer=3, user=OWNER)
multi_answer = beta.poll_wait(multi_poll, 15)
check("a multi-select poll returns every choice", multi_answer.get("choices") == ["Lab", "Yard"], multi_answer)
slow = alpha.poll("Anyone there?", ["Yes"], timeout=10, wait=False)["poll"]
slow_ids = poll_messages(alpha, slow)
timed = alpha.poll_wait(slow, 20)
check("a poll nobody answers times out and is deleted", timed.get("timeout") is True
      and slow_ids["poll"] in {item.get("target") for item in sent() if item["kind"] == "delete"}, timed)

# the DiscordPoll MCP server over stdio
server = subprocess.Popen([sys.executable, "-I", str(ROOT / "mcp" / "discord_poll_server.py")], cwd=HOME,
                          env=dict(os.environ, CLAUDE_HUB_SCOPE="alpha"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True)


def rpc(message):
    server.stdin.write(json.dumps(message) + "\n")
    server.stdin.flush()
    return json.loads(server.stdout.readline()) if "id" in message else None


init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
                                                                              "capabilities": {}, "clientInfo": {"name": "t"}}})
rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
check("the MCP server initializes and lists DiscordPoll", init["result"]["serverInfo"]["name"] == "discord-poll"
      and tools["result"]["tools"][0]["name"] == "DiscordPoll"
      and tools["result"]["tools"][0]["inputSchema"]["properties"]["options"]["maxItems"] == 9, (init, tools))
before = {item["id"] for item in sent()}


def vote_when_posted():
    wait_for(lambda: any(item["kind"] == "poll" and item["id"] not in before for item in sent()), 10)
    new_poll = [item for item in sent() if item["kind"] == "poll" and item["id"] not in before][-1]
    host.inject("vote", message=new_poll["id"], answer=2, user=OWNER)


threading.Thread(target=vote_when_posted).start()
called = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "DiscordPoll", "arguments": {
    "question": "Merge the branch?", "options": [{"label": "Merge"}, {"label": "Wait"}], "timeout": 60}}})
answer = json.loads(called["result"]["content"][0]["text"])
check("tools/call posts the poll, waits for the vote and returns it", called["result"]["isError"] is False
      and answer.get("choice") == "Wait", called)
server.stdin.close()
server.wait(5)

# ---------------------------------------------------------------- helpers and jobs
helper_one = Client(scope="helper-one", label="Helper One", role="helper")
helper_two = Client(scope="helper-two", label="Helper Two", role="helper")
boxes = {}


def keep_listening(name, client, seconds):
    boxes[name] = client.listen(quiet=0.4, limit=2, timeout=seconds)


def listen_in_background(name, client, seconds=6):
    thread = threading.Thread(target=keep_listening, args=(name, client, seconds))
    thread.start()
    return thread


threads = [listen_in_background("one", helper_one), listen_in_background("two", helper_two)]
time.sleep(0.8)
named = alpha.delegate("render the lobby", to="helper-two", reason="I'm busy with the map")
any_job = beta.delegate("check the build log")
for thread in threads:
    thread.join()
got_two = [e for e in boxes.get("two", []) if e["event"] == "job"]
got_one = [e for e in boxes.get("one", []) if e["event"] == "job"]
check("a job named for a helper goes to that helper", got_two and got_two[0]["job"] == named["job"]
      and got_two[0]["brief"] == "render the lobby", boxes.get("two"))
check("a job for any helper goes to an idle one", got_one and got_one[0]["job"] == any_job["job"], boxes.get("one"))
queued = alpha.delegate("third job while both are busy")
check("with every helper busy the job waits in the queue", alpha.job_get(queued["job"])["status"] == "queued")
helper_one.job_update(any_job["job"], "halfway through the log")
b = heard(beta)
check("progress goes back to the agent that delegated", any(e["event"] == "job_update" and e["text"] == "halfway through the log"
                                                          for e in b), b)
helper_one.job_done(any_job["job"], "passed", "the build log is clean")
b, a = heard(beta), heard(alpha, 0.8)
check("the result goes to the right delegator only", any(e["event"] == "job_done" and e["result"] == "the build log is clean"
                                                         for e in b) and not [e for e in a if e.get("job") == any_job["job"]],
      (b, a))
thread = listen_in_background("one-again", helper_one, 5)
thread.join()
check("the freed helper gets the queued job", any(e["event"] == "job" and e["job"] == queued["job"]
                                                   for e in boxes.get("one-again", [])), boxes.get("one-again"))
time.sleep(5)                                       # helper two went quiet mid-job: its job goes back to the queue
check("a helper that disconnects mid-job gives the job back to the queue",
      alpha.job_get(named["job"])["status"] in ("queued", "assigned") and alpha.job_get(named["job"]).get("helper") != "helper-two/main",
      alpha.job_get(named["job"]))
a = heard(alpha)
check("...and the delegator is told", any(e["event"] == "job_update" and "back in the queue" in e["text"] for e in a), a)
listing = inject("slash", name="list")["cards"][0]["components"]
check("/list shows helpers and whether they are busy", "helper," in json.dumps(listing), listing)

# ---------------------------------------------------------------- stopping: only when told
try:
    alpha.stop_hub(confirm=True)
    check("a non-host agent can't stop the hub", False)
except HubError:
    check("a non-host agent can't stop the hub", True)
try:
    host.stop_hub()
    check("stop needs confirm", False)
except HubError:
    check("stop needs confirm", True)
host.stop_hub(confirm=True)
check("the host stops it with --confirm", wait_for(lambda: not hub_running(), 10))
subprocess.run([str(LAUNCHER), "--scope", "hostproj", "up", "--offline"], capture_output=True, cwd=HOME)
check("it starts again", wait_for(hub_running))
asked = host.inject("slash", name="stop")
check("/stop asks for confirmation first", asked.get("asked") == "confirm" and hub_running())
host.inject("slash", name="stop", confirm=True)
check("/stop with confirm stops it", wait_for(lambda: not hub_running(), 10))
notices = (DATA / "inbox.jsonl").read_text().count('"host_notice"')
check("the host notice appeared once across restarts", notices == 1, notices)

if hub_running():
    stop_hub()
shutil.rmtree(WORK, ignore_errors=True)
print(f"\n{sum(ok for _, ok in results)}/{len(results)} passed")
sys.exit(0 if all(ok for _, ok in results) else 1)
