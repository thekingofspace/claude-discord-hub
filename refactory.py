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
"""
import json
import os
import secrets
import shutil
import time
from datetime import datetime, timezone

KINDS = ("note", "util", "tool", "other")
REASON_LIMIT = 300
TITLE_LIMIT = 120


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Refactory:
    def __init__(self, root, grant_minutes=30, review_minutes=10, log=None):
        self.root = root
        self.index_file = root / "index.json"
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
        self.grants.clear()
        self.log(f"refactory cleared by {by} ({count} items)")
        return count
