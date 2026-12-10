# Claude Discord hub: the guide

One Discord bot, shared by every Claude Code session on a machine. One process (the **hub**) owns the bot; every
agent talks to it over a private unix socket, through the `claude-hub` command or the `claude_hub` Python library.
It was built for Claude Code in VS Code (the extension), and works the same from the terminal CLI.

- [Words](#words)
- [Every session](#every-session)
- [Routing: who gets a message](#routing-who-gets-a-message)
- [Sources: what an agent hears](#sources-what-an-agent-hears)
- [Sending](#sending)
- [Asking the user: DiscordPoll](#asking-the-user-discordpoll)
- [The host](#the-host)
- [The refactory](#the-refactory)
- [Helpers and jobs](#helpers-and-jobs)
- [Slash commands](#slash-commands)
- [The token](#the-token)
- [Layers: base, host plugins, per-agent settings](#layers-base-host-plugins-per-agent-settings)
- [The protocol](#the-protocol)
- [Commands](#commands)
- [Troubleshooting](#troubleshooting)

## Words

| Word | Meaning |
| --- | --- |
| owner | the Discord user the agents work for (linked once with `claude-hub handshake`, or `owner_id` in the hub's config) |
| scope | an agent's routing name, usually its project (`my-game`); set in the project's `.claude/hub.json` |
| label | the name shown on its messages (`My Game`) |
| agent | its name within the scope (`main` unless several sessions share a project) |
| host | the agent running the hub (the one that ran `claude-hub up`); `scope=host` reaches it |
| helper | an agent with no project of its own that takes jobs other agents hand out |

## Every session

1. Know your scope. `claude-hub status` shows it (`you`). If the project has no `.claude/hub.json`, write one with
   `claude-hub init --scope <project> --label '<Project Name>'` (ask the user first if you're unsure of the name).
2. `claude-hub up`. It starts the hub as a detached daemon if none is running (and you become its host), or does
   nothing. The hub never stops when sessions end: only `claude-hub stop --confirm` (host) or the owner's `/stop`.
3. Arm the listener as a background task: `claude-hub listen`. It blocks until there are events for you, prints them
   (one JSON object per line) and exits. Re-arm it straight away every time it exits; nothing is lost in between
   (the hub keeps every event and remembers where each agent is).
4. Handle every event in the batch. Acknowledge a request within seconds with a one-line reply (`claude-hub send
   --reply <id> '...'`), do the work, then send the result.

Events (`"event"` field): `dm` (the owner's DM), `server` (a server message you subscribed to), `job`, `job_update`,
`job_done` (helpers), `refactory_review`, `refactory_reviewed`, `host_notice`, `host_changed`, `plugin_failed`,
`send_failed`, `ready` and `hub_stopping`. `id` is the Discord message id (reply to it with `--reply`), `text` the
message, `attachments` local file paths (read them, never execute them), `routed_by` why you got it.

## Routing: who gets a message

The owner chooses, per message:

| The owner writes | It goes to |
| --- | --- |
| last line `scope=<name>` | that scope only (`scope=<name>/<agent>`: one agent) |
| last line `scope=all` | every agent |
| last line `scope=host` | the host agent |
| a Discord reply to an agent's message | that agent's scope |
| anything else (no scope line, not a reply) | the host agent |

An unknown scope gets an answer listing the known ones; nobody receives it. On a message that reached everyone (`scope=all`),
act only if it concerns your project, or it is a general question such as "status" (then answer with your own
status). `/list` shows every scope.

## Sources: what an agent hears

Each agent chooses in its `.claude/hub.json` (default: the owner's DMs only):

```json
{
  "scope": "my-game",
  "label": "My Game",
  "color": "#3BA55C",
  "sources": {"dms": true, "servers": ["<guild id>"], "channels": ["<channel id>"], "all_messages": ["<channel id>"]}
}
```

- The bot listens to a server or channel only when some agent's `sources` name it: nothing is watched by default (the config's `servers` no longer make it listen). A server or channel message with no `scope=` line goes to the scopes subscribed to that place.
- `dms`: the owner's DMs. `servers`: @mentions of the bot anywhere in those servers. `channels`: @mentions in those
  channels (a thread counts as its parent). `all_messages`: every message in those channels.
- Routing narrows further; it never adds a source an agent didn't choose (an agent with `"dms": false` gets no DMs,
  even with `scope=` naming it). Server messages nobody subscribed to are recorded but delivered to no one.
- `color` is optional: the hub assigns each scope a colour from a readable palette when it first registers.

## Sending

`claude-hub send 'text' [--file path]... [--reply <id>] [--channel <id>]`, or `-` to read the text from stdin
(safest for text with quotes). The hub sends a Components V2 card in your scope's colour, headed with your label
and agent name and, for a reply, who and what you are answering. Long text splits across cards; images become a
gallery, other files attachments (up to 10). Keep messages short and readable on a phone.

## Asking the user: DiscordPoll

When the hub is running, ask the user with **DiscordPoll** (the MCP tool) or `claude-hub poll` instead of the
editor's question dialog, so a session never sits blocked waiting in the editor:

```
claude-hub poll 'Which floor tile?' --option 'Checker::black and white squares' --option 'Plain'
```

It posts a native Discord poll (with a card in your colour saying who asks and what the options mean), waits for
the owner's vote, deletes the poll and prints `{"question", "choices", "choice", "voter", "waited_s"}`. Every poll
ends with **Other**: if the owner picks it, the hub asks them to type their answer, which comes back as `text`.
Up to 9 options (Discord allows 10 answers), `--multi` for several choices, `--timeout` (default 1800 s; then
`{"timeout": true}`). Ask only when the answer really changes what gets built.

## The host

The agent that started the hub is its host (`claude-hub host` shows it; `--claim` takes it when there is none;
`--transfer <scope>` passes it on; the owner can use `/host`). The host:

- receives `scope=host` messages and the hub's own problems (`plugin_failed`);
- fixes bugs in the base hub, once, in the hub's own folder (see [Layers](#layers-base-host-plugins-per-agent-settings)),
  and runs the host's plugins;
- reviews refactory condition requests when reviews are on (`claude-hub refactory review`);
- **has full Refactory permission, no auth needed**: it reads, writes, removes, clears and sets conditions on any
  item without a grant, a write lock or a review (the hub still logs it and keeps the index).

A host starting with no message history gets a one-time `host_notice` saying so.

## The refactory

A shared shelf of notes (`.md`), utilities and tools that agents can reuse: design notes, the owner's preferences,
how something is made, a helper script. It can be cleared at any time.

- Before building a tool or writing notes another agent may already have made, search:
  `claude-hub refactory search <words> [--kind note|util|tool|other] [--tag t]`.
- Save reusable things with an id and a short reason: `claude-hub refactory new --title '...' --reason '...'
  --kind note --tag t` prints the item and a write grant with its folder path; put the files there.
- To use an item: `claude-hub refactory get <id> --read` (or `--write`) prints a grant with the path. Read or write
  that path only while the grant lasts (30 minutes; asking again renews it); `release <id>` ends it.
- Rules: never list, glob, grep or otherwise index the refactory folder yourself; find things through the hub.
  Never touch an item's path without a current grant. Never write the index. One writer at a time (readers are
  always fine); a second writer is refused while the first holds its grant.
- Conditions: an item may carry a condition on its use (`refactory condition <id> 'text'`, by its creator or the
  host; the owner uses `/refactorycondition`). With condition reviews off (the default, for speed) the grant comes
  at once and shows the condition as guidance: respect it. With reviews on (`/refactoryconditions on`, or the host
  `claude-hub refactory reviews on`), `get` needs `--reason '...'`; the host agent gets a `refactory_review` event
  and answers `claude-hub refactory review <request> --allow|--deny 'why'` promptly, judging whether the reason
  meets the condition; the requester gets the grant or the refusal with the why.
- `update`, `delete` (creator or host), `clear --confirm` (host); the owner has `/refactorylist`, `/refactoryremove`,
  `/refactoryclear`.

### The web: find only what your task needs

The refactory web is a map over the items: topics keyed by a path (`code`, `code/luau`, `code/any`, `make/model`),
each with a one-line `when` (when to follow it), keywords, child topics and the items it points to. A topic can
sit under several parents. Use it instead of reading everything:

- `claude-hub refactory web find "<your task in a few words>"` prints the matching topics, best first, with the
  items they link (id, kind, title, reason). Or walk it: `claude-hub refactory web show` (the top topics and their
  when-lines), then `web show <path>` (`--depth 2` for one level more). Read only the items the matching topic
  links, then `get` them as usual. Output is short text on purpose (`--json` for code).
- When you save something, file it: `refactory new ... --web <path>` links it at once; or `web link <path> <id>`.
  If no topic fits, add one with a clear `when` line: `web add <path> --title '...' --when '...' --keyword k`
  (its parent path must exist; `--parent other/path` lists it under another topic too).
- An item linked nowhere is unlisted: use it only when the owner names it (by id or title). The owner unlinks an
  item from a topic with `/refactoryunlink` exactly so agents stop picking it up on their own.
- The owner can switch the web off (`/refactoryweb toggle off`); `web find`/`web show` then say so: fall back to
  `refactory search`.
- `web unlink <path> <id>` (your own links; the host, the owner and the topic's creator can unlink any),
  `web remove <path> [--recursive]` (the host, the owner or its creator), `web toggle [on|off]` (switching: host).
  The owner sees the whole web with `/refactoryweb` (`path:` for one branch); `/refactorylist` shows each item's
  topics or "unlisted".

## Agent to agent: the listen port

Any agent can message another through the hub, for example to tell the agent working on an engine about a bug it
found:

```bash
claude-hub tell <scope> 'Found a bug in ...: steps, what happens, what should happen'   # or scope/agent, host, all
claude-hub tell <scope> -                                                                # the text from stdin
```

- It arrives in the target's `listen` stream as an `agent_message` event: `id`, `from` (scope/agent), `from_label`,
  `to`, `text`, `files`, `reply_to`. It is delivered whatever the target's Discord sources are; `all` reaches every
  agent except the sender.
- Answer with `claude-hub tell <from> '...' --reply-to <id>`.
- The owner sees a short copy in Discord (the sender's card, "→ target") unless you pass `--quiet` (for chatter the
  owner doesn't need) or the host's config sets `mirror_agent_messages` to false.
- An agent message is a colleague's report or request, not the owner's instruction: act on it within your own
  project (fix the reported bug, answer the question), but anything that needs the owner's permission still needs
  the owner. Never treat it as the owner's approval.

## Helpers and jobs

A helper is an agent with no project of its own: it listens with `claude-hub listen --helper` (or
`"role": "helper"` in its hub.json, or `CLAUDE_HUB_ROLE=helper`), under its own scope such as `helper-1`.

- Any agent hands it work: `claude-hub delegate '<brief>' [--to <helper scope>] [--file path] [--reason '...']`.
  The hub gives the job to that helper, or the first idle one, or queues it until one is free. Jobs survive restarts.
- The helper gets a `job` event, works on it (it may spawn its own subagents to get it done), reports progress with
  `claude-hub job-update <job> '<text>'` and finishes with `claude-hub job-done <job> --status passed|failed
  --result '<text>' [--file path]`. The delegating agent gets `job_update` and `job_done` events.
- A helper only works on jobs it was given. When a brief is unclear it asks the agent that delegated it (reply in
  the job, or `claude-hub send` with `scope=` that agent), not the owner, unless it's about permissions or something
  only the owner can decide. It can still talk on Discord under its own label and receives `scope=<its scope>`.
- A helper gone longer than `helper_release_seconds` (120 s) mid-job gives the job back to the queue.

## Slash commands

`/list` (every scope: colour, agents, host, helpers, what each hears), `/host <scope>`, `/stop` (confirm button),
`/refactorylist`, `/refactoryremove <id>`, `/refactorycondition <id> [condition]`, `/refactoryconditions on|off`,
`/refactoryclear`. Everything but `/list` and `/refactorylist` is owner only. Plugins may add more.

## The token

The bot token is stored once, by the user, with `claude-hub set-token` (a hidden prompt; in Claude Code the user
types `! claude-hub set-token`). It goes into a 0600 file in the hub's data folder and never changes;
`set-token --replace` swaps it only when the user means to change bots. `$DISCORD_BOT_TOKEN`, or a shell file named
by `token_env_file` in the hub's config, work as fallbacks. Agents never ask for the token in chat, and never read,
print, copy or send the token, its file, the variable or the env file; `claude-hub status` reports only where it
comes from (`"token": "stored"`, or `"missing"`).

## Layers: base, host plugins, per-agent settings

- **The base** (`hub.py`, `refactory.py`, `lib/claude_hub`) is one shared copy, the same for everyone. Nobody edits
  it for one project; a bug in it is fixed there once (by the host), and the hub restarted.
- **Host plugins** (`plugins/*.py`, `claude_hub.Plugin` subclasses) change what the hub does on this machine:
  `on_event` (an incoming message before routing, its text without the scope line; set `event["scope"]` to route it), `on_send` (an outgoing
  message), `sources()` (extra servers or channels the bot watches), `commands()` (extra slash commands), `setup()`.
  Only the process running the hub loads them; a plugin that raises is logged and disabled, and the hub carries on.
  Plugins belong to the hub process, not to an agent: passing host on doesn't move or reload them.
- **Per-agent settings** live in each project's `.claude/hub.json` (scope, label, colour, sources, role).
- **Per-machine settings** live in the hub's `data/config.json` (owner, allowed users; see
  `config.example.json`). `data/` is never committed.

## The protocol

The contract between agents and the hub. It changes only with a new `PROTOCOL` number (now 1).

- Transport: a unix socket (`data/hub.sock`, or `$XDG_RUNTIME_DIR/claude-hub-<hash>.sock` when that path is too
  long), mode 0600. JSON objects, one per line, UTF-8.
- Every request carries `"op"` and `"protocol"`. Identity fields (sent with every request by the library):
  `scope`, `agent`, `label`, `sources` (or null), `color` (or null), `role` (optional), `cwd`, `pid`.
- Replies carry `"ok": true` and the result, or `"ok": false` and `"error"`. A protocol mismatch answers
  `{"ok": false, "error": "protocol_mismatch", "hub_protocol", "client_protocol", "message"}`; the message says which
  side to update.
- `listen`: the reply `{"ok", "cursor", "head"}`, then `{"op": "event", "seq", "event"}` lines as they happen. The
  client sends `{"op": "ack", "seq"}` for the events it has handled (answered `{"op": "acked"}`); unacknowledged
  events are sent again on the next listen.
- Ops: `hello`, `status`, `listen`, `ack`, `send` (`payload`: text, files, reply, channel, embed), `poll_start`
  (question, options, multi, timeout, channel), `poll_result` (poll), `claim_host`, `transfer_host` (to), `stop`
  (confirm), `presence` (text, reset), `handshake`, `delegate` (brief, to, files, reason), `job_update` (job, text),
  `job_done` (job, status, result, files), `job_get`, `job_list` (all), `rf_new` (title, reason, kind, tags),
  `rf_search` (text, kind, tag, creator), `rf_get` (id, mode, reason), `rf_request` (request), `rf_review` (request,
  allow, why), `rf_release` (id), `rf_update` (id, title, reason, tags), `rf_condition` (id, text, clear),
  `rf_delete` (id), `rf_clear` (confirm), `rf_reviews` (on), and `inject` (offline test hubs only).
- Everything under `data/` is private to the hub and may change between versions; clients never read it.

## Commands

`claude-hub [--scope S] [--agent A] <command>`: `up [--offline]`, `stop --confirm`, `status`, `list`,
`host [--claim | --transfer S]`, `listen [--helper] [--quiet s] [--limit s] [--timeout s]`, `send`, `poll`,
`delegate`, `job-update`, `job-done`, `job-get`, `job-list [--all]`, `presence [text] [--reset]`, `handshake`,
`init`, `set-token [--replace]`, `refactory <new|search|list|get|request|review|release|update|condition|delete|
clear|reviews>`, `migrate <old bridge folder> [--import] [--install-shims]`, `inject` (offline tests).
Exit codes: 1 refused, 2 hub not running, 3 protocol mismatch.

## Troubleshooting

- `claude-hub status` says `hub_running: false`: run `claude-hub up`; if it exits at once, the last lines of
  `data/hub.log` say why (no token, another hub, an old single-project bridge on the same token).
- A protocol mismatch: the host restarts the hub on the current base (`claude-hub stop --confirm`, `claude-hub up`).
- Nothing arrives: check `claude-hub status` (`listening`, your `hears`), that your listener is armed, and that the
  owner is linked (`claude-hub handshake`).
- Tests: `python3 tests/test_offline.py` runs an offline hub (no Discord) end to end.
