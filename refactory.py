"""The refactory: a shared shelf the agents keep things on (part of the base hub).

Notes (.md), utilities and tools that more than one agent can use: design notes, how something is made, a
helper script. Every item has an id (rf-xxxxxx), a title, a kind (note | util | tool | other), a short reason
(required) and tags, in one folder per item. Only the hub writes index.json; agents find items through the hub
(search/list), never by listing the folder, and touch an item's folder only while they hold a grant for it:
any number of readers, one writer at a time, each grant for 30 minutes (asking again renews it).
The whole refactory can be cleared at any time (the host agent, or the owner with /refactoryclear).

An item can carry a condition on its use. With condition reviews on (off by default, for speed), a grant for a
conditioned item needs the requester's reason and the host agent's approval: the hub sends the host a review
request, the host allows or denies it with a why, and the requester gets the grant or the refusal. With reviews
off, the grant comes at once and carries the condition as guidance.

The web (web.json, written only by the hub) is a map over the items so agents find the right ones without reading
everything: topic nodes keyed by a path (`code`, `code/luau`, `make/model`), each with a title, a one-line `when`
(when to follow it), keywords, child nodes and linked item ids. An agent runs `web find "<task>"` or walks
`web show` from the top and reads only what the matching node links. A node can sit under several parents (a web,
not only a tree); paths stay unique. Items linked nowhere are "unlisted": agents use them only when the owner names
them. The whole web can be switched off; agents then fall back to search.
"""
import json
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timezone

KINDS = ("note", "util", "tool", "other")
REASON_LIMIT = 300
TITLE_LIMIT = 120
WHEN_LIMIT = 200
WEB_PATH = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}(/[a-z0-9][a-z0-9-]{0,31}){0,5}$")
FIND_SKIP = {"a", "an", "the", "to", "i", "im", "i'm", "want", "wanna", "need", "some", "for", "of", "and", "or",
             "in", "on", "with", "my", "me", "please", "can", "you", "it", "is", "be", "do", "how", "new"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Refactory:
    def __init__(self, root, grant_minutes=30, review_minutes=10, log=None):
        self.root = root
        self.index_file = root / "index.json"
        self.web_file = root / "web.json"
        self.settings_file = root / "settings.json"
        self.grant_log = root / "grants.log"
        self.review_log = root / "reviews.log"
        self.grant_seconds = grant_minutes * 60
        self.review_seconds = review_minutes * 60
        self.grants = {}                     # item id -> {agent key: grant}
        self.requests = {}                   # review request id -> request
        self.log = log or (lambda text: None)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)

    # -------------------------------------------- settings

    def reviews_on(self):
        try:
            return bool(json.loads(self.settings_file.read_text(encoding="utf-8")).get("conditions_review", False))
        except (OSError, json.JSONDecodeError):
            return False

    def set_reviews(self, on, by):
        temp = self.settings_file.with_name(f"settings.json.{os.getpid()}.tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"conditions_review": bool(on)}))
        os.replace(temp, self.settings_file)
        self.log(f"refactory condition reviews {'on' if on else 'off'} (by {by})")
        return bool(on)

    # -------------------------------------------- the index (only the hub writes it)

    def load(self):
        try:
            data = json.loads(self.index_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and isinstance(data.get("items"), dict) else {"items": {}}
        except (OSError, json.JSONDecodeError):
            return {"items": {}}

    def save(self, index):
        temp = self.index_file.with_name(f"index.json.{os.getpid()}.tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(index, indent=2, ensure_ascii=False))
        os.replace(temp, self.index_file)

    def item(self, item_id):
        entry = self.load()["items"].get(str(item_id))
        if entry is None:
            raise ValueError(f"no refactory item {item_id} (search with `claude-hub refactory search`)")
        return entry

    # -------------------------------------------- grants

    def _active(self, item_id):
        held = self.grants.get(item_id, {})
        for key in [key for key, grant in held.items() if grant["expires_ts"] < time.time()]:
            del held[key]
        return held

    def _note(self, action, grant):
        line = json.dumps({"at": _now(), "action": action, **{k: v for k, v in grant.items() if k != "expires_ts"}})
        with self.grant_log.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self.log(f"refactory {action}: {grant.get('mode')} {grant.get('id')} for {grant.get('agent_key')}")

    def request(self, key, item_id, mode, reason=None, host_ready=True):
        """What an agent's get returns: a grant, or (for a conditioned item while reviews are on) a pending review
        request for the host. Raises ValueError when refused."""
        entry = self.item(item_id)
        if entry.get("condition") and self.reviews_on():
            reason = " ".join((reason or "").split())
            if not reason:
                raise ValueError(f"{entry['id']} has a condition on its use: “{entry['condition']}”. Ask again with your "
                                 f"reason (--reason) and the host agent reviews it")
            if not host_ready:
                raise ValueError(f"{entry['id']} needs the host agent's review, but no host agent is listening; try later "
                                 f"(or the owner turns reviews off with /refactoryconditions off)")
            self.grant_checks(key, entry, mode)
            request = {"request": f"rq-{secrets.token_hex(4)}", "id": entry["id"], "title": entry["title"],
                       "condition": entry["condition"], "agent_key": key, "mode": mode, "reason": reason[:REASON_LIMIT],
                       "status": "pending", "created": _now(), "expires_ts": time.time() + self.review_seconds}
            self.requests[request["request"]] = request
            self._review_note("requested", request)
            return {"pending": self.public(request)}
        return {"grant": self.grant(key, entry["id"], mode)}

    @staticmethod
    def public(request):
        return {k: v for k, v in request.items() if k != "expires_ts"}

    def request_status(self, key, request_id):
        request = self.requests.get(request_id)
        if request is None or request["agent_key"] != key:
            raise ValueError(f"no review request {request_id} for you")
        if request["status"] == "pending" and request["expires_ts"] < time.time():
            request["status"] = "expired"
            request["why"] = "the host agent didn't answer in time"
            self._review_note("expired", request)
        return self.public(request)

    def review(self, request_id, allow, why, reviewer):
        """The host agent's answer to a review request: allow returns a grant to the requester."""
        request = self.requests.get(request_id)
        if request is None:
            raise ValueError(f"no review request {request_id}")
        if request["status"] != "pending":
            raise ValueError(f"{request_id} is already {request['status']}")
        if request["expires_ts"] < time.time():
            request.update(status="expired", why="the host agent didn't answer in time")
            raise ValueError(f"{request_id} expired before the review")
        why = " ".join((why or "").split())[:REASON_LIMIT]
        if allow:
            request["grant"] = self.grant(request["agent_key"], request["id"], request["mode"])
            request.update(status="allowed", why=why, reviewer=reviewer)
        else:
            request.update(status="denied", why=why or "the host didn't give a reason", reviewer=reviewer)
        self._review_note(request["status"], request)
        return self.public(request)

    def _review_note(self, action, request):
        line = json.dumps({"at": _now(), "action": action, **self.public(request)}, ensure_ascii=False)
        with self.review_log.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self.log(f"refactory review {action}: {request['request']} {request['id']} for {request['agent_key']}")

    def grant_checks(self, key, entry, mode):
        if mode not in ("read", "write"):
            raise ValueError("mode must be read or write")
        if mode == "write":
            writers = [grant for other, grant in self._active(entry["id"]).items()
                       if other != key and grant["mode"] == "write"]
            if writers:
                raise ValueError(f"{entry['id']} is being written by {writers[0]['agent_key']} until "
                                 f"{writers[0]['expires']}; ask for a read grant, or try again later")

    def grant(self, key, item_id, mode):
        """A read or write grant for one agent. Refused if the item doesn't exist, or (for write) while another
        agent holds a write grant on it. Asking again renews the agent's own grant."""
        entry = self.item(item_id)
        self.grant_checks(key, entry, mode)
        held = self._active(entry["id"])
        previous = held.get(key)
        if previous and previous["mode"] == "write" and mode == "read":
            mode = "write"                   # a writer reading its own item keeps its write grant
        expires = time.time() + self.grant_seconds
        grant = {"grant": f"g-{secrets.token_hex(4)}", "id": entry["id"], "agent_key": key, "mode": mode,
                 "path": str(self.root / entry["id"]), "condition": entry.get("condition"),
                 "expires": datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="seconds"),
                 "expires_ts": expires}
        self.grants.setdefault(entry["id"], {})[key] = grant
        self._note("renewed" if previous else "granted", grant)
        return {k: v for k, v in grant.items() if k != "expires_ts"}

    def release(self, key, item_id):
        grant = self._active(str(item_id)).pop(key, None)
        if grant:
            self._note("released", grant)
        return bool(grant)

    # -------------------------------------------- items

    def new(self, key, scope, agent, title, kind, reason, tags):
        title, reason = (title or "").strip(), " ".join((reason or "").split())
        if not title:
            raise ValueError("a refactory item needs a title")
        if not reason:
            raise ValueError("a refactory item needs a short reason (why it exists, who it helps)")
        if len(reason) > REASON_LIMIT or len(title) > TITLE_LIMIT:
            raise ValueError(f"keep the title under {TITLE_LIMIT} and the reason under {REASON_LIMIT} characters")
        kind = (kind or "note").strip().lower()
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        index = self.load()
        item_id = f"rf-{secrets.token_hex(3)}"
        while item_id in index["items"]:
            item_id = f"rf-{secrets.token_hex(3)}"
        (self.root / item_id).mkdir(mode=0o700)
        stamp = _now()
        entry = {"id": item_id, "title": title, "kind": kind, "reason": reason,
                 "tags": sorted({str(tag).strip().lower() for tag in tags or [] if str(tag).strip()}),
                 "scope": scope, "agent": agent, "created": stamp, "updated": stamp, "path": str(self.root / item_id)}
        index["items"][item_id] = entry
        self.save(index)
        self.log(f"refactory new {item_id} by {key}: {title}")
        return entry, self.grant(key, item_id, "write")

    def search(self, text=None, kind=None, tag=None, scope=None):
        """Index entries matching every given filter (text looks in id, title, reason and tags)."""
        needle = (text or "").strip().lower()
        found = []
        for entry in self.load()["items"].values():
            if kind and entry["kind"] != kind.lower():
                continue
            if tag and tag.lower() not in entry["tags"]:
                continue
            if scope and entry["scope"] != scope:
                continue
            haystack = " ".join([entry["id"], entry["title"], entry["reason"], " ".join(entry["tags"])]).lower()
            if needle and not all(word in haystack for word in needle.split()):
                continue
            found.append(entry)
        return sorted(found, key=lambda entry: entry["created"])

    def update(self, key, scope, item_id, title=None, reason=None, tags=None, is_host=False):
        index = self.load()
        entry = index["items"].get(str(item_id))
        if entry is None:
            raise ValueError(f"no refactory item {item_id}")
        writing = self._active(entry["id"]).get(key, {}).get("mode") == "write"
        if not (writing or is_host or entry["scope"] == scope):
            raise ValueError(f"only its creator ({entry['scope']}), the host, or an agent holding its write grant can "
                             f"change {entry['id']}")
        if title is not None:
            entry["title"] = title.strip()[:TITLE_LIMIT] or entry["title"]
        if reason is not None:
            reason = " ".join(reason.split())
            if not reason:
                raise ValueError("the reason can't be empty")
            entry["reason"] = reason[:REASON_LIMIT]
        if tags is not None:
            entry["tags"] = sorted({str(tag).strip().lower() for tag in tags if str(tag).strip()})
        entry["updated"] = _now()
        self.save(index)
        return entry

    def set_condition(self, key, scope, item_id, text, is_host=False, by_owner=False):
        index = self.load()
        entry = index["items"].get(str(item_id))
        if entry is None:
            raise ValueError(f"no refactory item {item_id}")
        if not (by_owner or is_host or entry["scope"] == scope):
            raise ValueError(f"only its creator ({entry['scope']}), the host or the owner can set {entry['id']}'s condition")
        text = " ".join((text or "").split())[:REASON_LIMIT]
        entry["condition"] = text or None
        entry["updated"] = _now()
        self.save(index)
        self.log(f"refactory condition on {entry['id']} {'set' if text else 'cleared'} by {key}")
        return entry

    def delete(self, key, scope, item_id, is_host=False, force=False):
        index = self.load()
        entry = index["items"].get(str(item_id))
        if entry is None:
            raise ValueError(f"no refactory item {item_id}")
        if not (is_host or entry["scope"] == scope):
            raise ValueError(f"only its creator ({entry['scope']}) or the host can delete {entry['id']}")
        writers = [grant for other, grant in self._active(entry["id"]).items() if other != key and grant["mode"] == "write"]
        if writers and not force:
            raise ValueError(f"{entry['id']} is being written by {writers[0]['agent_key']}; try again later")
        del index["items"][entry["id"]]
        self.save(index)
        self._web_forget(entry["id"])
        shutil.rmtree(self.root / entry["id"], ignore_errors=True)
        self.grants.pop(entry["id"], None)
        self.log(f"refactory deleted {entry['id']} by {key}")
        return entry

    def clear(self, by):
        count = len(self.load()["items"])
        for child in self.root.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        self.save({"items": {}})
        self._web_forget(None)
        self.grants.clear()
        self.log(f"refactory cleared by {by} ({count} items)")
        return count

    # -------------------------------------------- the web (a map over the items; only the hub writes it)

    def web_load(self):
        try:
            data = json.loads(self.web_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("nodes"), dict):
                data.setdefault("enabled", True)
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"enabled": True, "nodes": {}}

    def web_save(self, web):
        temp = self.web_file.with_name(f"web.json.{os.getpid()}.tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(web, indent=2, ensure_ascii=False))
        os.replace(temp, self.web_file)

    def web_enabled(self):
        return bool(self.web_load().get("enabled", True))

    def web_toggle(self, on, by):
        web = self.web_load()
        web["enabled"] = bool(on)
        self.web_save(web)
        self.log(f"refactory web {'on' if on else 'off'} (by {by})")
        return web["enabled"]

    @staticmethod
    def web_path(path):
        path = "/".join(part for part in str(path or "").strip().lower().split("/") if part)
        if not WEB_PATH.match(path):
            raise ValueError("a web path is up to 6 parts of a-z, 0-9 and -, joined by / (e.g. code/luau, make/model)")
        return path

    def _node(self, web, path):
        node = web["nodes"].get(self.web_path(path))
        if node is None:
            raise ValueError(f"no web node {path} (see `claude-hub refactory web show`)")
        return node

    def _parents(self, web, path):
        return sorted(other["path"] for other in web["nodes"].values() if path in other["children"])

    def _may_edit(self, node, key, is_host, by_owner):
        return by_owner or is_host or node.get("created_by") == key

    def web_add(self, key, path, title, when, keywords=(), parents=()):
        """A new node. Its natural parent (the path without its last part) must exist, unless it is top level;
        `parents` adds it under more nodes."""
        web = self.web_load()
        path = self.web_path(path)
        if path in web["nodes"]:
            raise ValueError(f"web node {path} exists already (link items with `web link {path} <id>`)")
        title, when = (title or "").strip()[:TITLE_LIMIT], " ".join((when or "").split())[:WHEN_LIMIT]
        if not title or not when:
            raise ValueError("a web node needs a title and a one-line `when` (when an agent should follow it)")
        wanted = [path.rsplit("/", 1)[0]] if "/" in path else []
        wanted += [self.web_path(parent) for parent in parents or []]
        for parent in wanted:
            if parent not in web["nodes"]:
                raise ValueError(f"no web node {parent}: add it first")
        web["nodes"][path] = {"path": path, "title": title, "when": when,
                              "keywords": sorted({str(word).strip().lower() for word in keywords or [] if str(word).strip()}),
                              "children": [], "items": [], "linked_by": {}, "created_by": key, "created": _now()}
        for parent in dict.fromkeys(wanted):
            web["nodes"][parent]["children"].append(path)
        self.web_save(web)
        self.log(f"refactory web node {path} added by {key}")
        return web["nodes"][path]

    def web_link(self, key, path, item_id):
        self.item(item_id)                        # it must exist
        web = self.web_load()
        node = self._node(web, path)
        if item_id not in node["items"]:
            node["items"].append(item_id)
            node["linked_by"][item_id] = key
            self.web_save(web)
            self.log(f"refactory web {node['path']} links {item_id} (by {key})")
        return node

    def web_unlink(self, key, path, item_id, is_host=False, by_owner=False):
        web = self.web_load()
        node = self._node(web, path)
        if item_id not in node["items"]:
            raise ValueError(f"{node['path']} doesn't link {item_id}")
        if not (self._may_edit(node, key, is_host, by_owner) or node["linked_by"].get(item_id) == key):
            raise ValueError(f"only the host, the owner, the node's creator or whoever linked it can unlink {item_id} "
                             f"from {node['path']}")
        node["items"].remove(item_id)
        node["linked_by"].pop(item_id, None)
        self.web_save(web)
        self.log(f"refactory web {node['path']} unlinked {item_id} (by {key})")
        return node

    def web_remove(self, key, path, recursive=False, is_host=False, by_owner=False):
        web = self.web_load()
        node = self._node(web, path)
        if not self._may_edit(node, key, is_host, by_owner):
            raise ValueError(f"only the host, the owner or its creator ({node.get('created_by')}) can remove {node['path']}")
        doomed = [node["path"]] + ([other for other in web["nodes"] if other.startswith(node["path"] + "/")]
                                  if recursive else [])
        if not recursive and (node["children"] or node["items"]):
            raise ValueError(f"{node['path']} still has children or items: unlink them first, or use --recursive")
        for gone in doomed:
            web["nodes"].pop(gone, None)
        for other in web["nodes"].values():
            other["children"] = [child for child in other["children"] if child not in doomed]
        self.web_save(web)
        doomed.sort()
        self.log(f"refactory web removed {', '.join(doomed)} (by {key})")
        return doomed

    def _web_forget(self, item_id):
        """An item was deleted (or everything was cleared, item_id None): drop its links."""
        web = self.web_load()
        changed = False
        for node in web["nodes"].values():
            keep = [] if item_id is None else [other for other in node["items"] if other != item_id]
            if keep != node["items"]:
                node["items"] = keep
                node["linked_by"] = {other: who for other, who in node["linked_by"].items() if other in keep}
                changed = True
        if changed:
            self.web_save(web)

    def item_paths(self, item_id):
        """The web nodes linking an item ([] means unlisted)."""
        return sorted(node["path"] for node in self.web_load()["nodes"].values() if item_id in node["items"])

    def _brief_items(self, ids):
        items = self.load()["items"]
        return [{"id": item, "title": items[item]["title"], "kind": items[item]["kind"], "reason": items[item]["reason"]}
                for item in ids if item in items]

    def _brief(self, web, path, depth):
        node = web["nodes"][path]
        out = {"path": path, "title": node["title"], "when": node["when"], "items": self._brief_items(node["items"])}
        if depth > 0:
            out["children"] = [self._brief(web, child, depth - 1) if depth > 1 else
                               {"path": child, "title": web["nodes"][child]["title"], "when": web["nodes"][child]["when"]}
                               for child in node["children"] if child in web["nodes"]]
        return out

    def web_show(self, path=None, depth=1):
        """A node (or the top of the web), its children with their `when` lines and its linked items, kept short.
        depth: how many levels of children to include (1 = just the children's names and when-lines)."""
        web = self.web_load()
        if not web.get("enabled", True):
            return {"enabled": False, "message": "the refactory web is off: use `claude-hub refactory search`"}
        depth = max(0, min(int(depth or 1), 6))
        if path:
            return {"enabled": True, "node": self._brief(web, self._node(web, path)["path"], depth)}
        children = {child for node in web["nodes"].values() for child in node["children"]}
        top = sorted(path for path in web["nodes"] if path not in children)
        return {"enabled": True, "top": [self._brief(web, path, depth - 1) if depth > 1 else
                                         {"path": path, "title": web["nodes"][path]["title"],
                                          "when": web["nodes"][path]["when"]} for path in top]}

    def web_find(self, text, limit=5):
        """The nodes that match a task description, best first, each with its linked items."""
        web = self.web_load()
        if not web.get("enabled", True):
            return {"enabled": False, "message": "the refactory web is off: use `claude-hub refactory search`"}
        words = [word for word in re.findall(r"[a-z0-9][a-z0-9-]*", (text or "").lower()) if word not in FIND_SKIP]
        if not words:
            raise ValueError("describe the task in a few words, e.g. `web find \"make a model\"`")
        scored = []
        for node in web["nodes"].values():
            parts = set(node["path"].replace("-", "/").split("/"))
            title = set(re.findall(r"[a-z0-9-]+", node["title"].lower()))
            when = set(re.findall(r"[a-z0-9-]+", node["when"].lower()))
            keywords = set(node["keywords"])

            def hit(word, pool):
                return any(word == other or (len(word) > 3 and (other.startswith(word) or word.startswith(other)))
                           for other in pool)
            score = sum(3 * hit(word, keywords) + 2 * hit(word, title) + 2 * hit(word, parts) + hit(word, when)
                        for word in words)
            if score:
                scored.append((score, -node["path"].count("/"), node["path"]))
        scored.sort(key=lambda item: (-item[0], item[1], item[2]))
        return {"enabled": True, "nodes": [{"path": path, "score": score, "title": web["nodes"][path]["title"],
                                            "when": web["nodes"][path]["when"],
                                            "items": self._brief_items(web["nodes"][path]["items"]),
                                            "children": web["nodes"][path]["children"]}
                                           for score, _, path in scored[:max(1, int(limit or 5))]]}

    def web_lines(self, path=None):
        """The whole web (or one branch) as indented lines, for /refactoryweb."""
        web = self.web_load()
        children = {child for node in web["nodes"].values() for child in node["children"]}
        starts = [self._node(web, path)["path"]] if path else sorted(p for p in web["nodes"] if p not in children)
        items = self.load()["items"]
        lines = []

        def walk(node_path, level, seen):
            node = web["nodes"].get(node_path)
            if node is None or node_path in seen:
                return
            seen = seen | {node_path}
            pad = "\u2003" * level
            lines.append(f"{pad}**{node['title']}** `{node_path}`\n{pad}-# {node['when']}")
            for item in node["items"]:
                if item in items:
                    lines.append(f"{pad}\u2003• `{item}` {items[item]['title']}")
            for child in node["children"]:
                walk(child, level + 1, seen)
        for start in starts:
            walk(start, 0, frozenset())
        return lines
