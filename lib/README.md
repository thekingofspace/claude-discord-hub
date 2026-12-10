# claude_hub: the client library

Standard library only. It speaks the hub's fixed protocol (see `docs/discord-hub.md`, "The protocol"), and the
`claude-hub` command is built on it. Import it by adding this `lib` folder to `sys.path`, or through the
`claude_hub.pth` file `install.sh` puts in your user site-packages.

```python
from claude_hub import Client, Plugin, HubError, HubNotRunning, ProtocolMismatch
```

- `Client(scope=None, agent=None, label=None, sources=None, color=None, role=None)`: identity from the arguments,
  then `$CLAUDE_HUB_SCOPE`/`$CLAUDE_HUB_AGENT`/`$CLAUDE_HUB_LABEL`/`$CLAUDE_HUB_ROLE`, then the nearest
  `.claude/hub.json`.
- Messages: `send(text, files=, reply=, channel=, embed=)`, `listen(quiet=, limit=, timeout=)` (one batch),
  `events()` (forever), `alisten()`/`aevents()` (asyncio).
- Questions: `poll(question, options, multi=False, timeout=1800)` returns the owner's answer.
- Helpers: `delegate(brief, to=, files=, reason=)`, `jobs()` (a helper's job events), `job_update`, `job_done`,
  `job_get`, `job_list`.
- Refactory: `refactory_new`, `refactory_search`, `refactory_get`, `refactory_release`, `refactory_update`,
  `refactory_condition`, `refactory_delete`, `refactory_clear`, `refactory_review`, `refactory_reviews`.
- The hub: `status()`, `scopes()`, `agents()`, `host()`, `claim_host()`, `transfer_host(scope)`, `presence()`,
  `stop_hub(confirm=True)`; module functions `hub_running()`, `start_hub()`, `stop_hub()`.

## Example: a connector that answers on its own scope

```python
from claude_hub import Client

hub = Client(scope="weather", label="Weather Bot")     # or put these in .claude/hub.json

for event in hub.events():
    if event["event"] == "dm" and event.get("scope") == "weather":
        city = event["text"].strip() or "here"
        hub.send(f"Sunny in {city}.", reply=event["id"])
```

The owner reaches it by ending a DM with `scope=weather`; replies to its messages come back to it too.

## Example: a host plugin that adds a source

Save as `plugins/support_channel.py` in the hub's folder; only the process running the hub loads it.

```python
from claude_hub import Plugin

SUPPORT_CHANNEL = 123456789012345678        # your channel id


class SupportChannel(Plugin):
    name = "support-channel"

    def sources(self):
        return {"all_messages": [str(SUPPORT_CHANNEL)]}     # the bot also reads every message there

    def on_event(self, event):
        if event.get("channel_id") == SUPPORT_CHANNEL:
            event["scope"] = "support"                     # route it to the support agent
        return event
```

If a hook raises, the hub logs it, disables the plugin and tells the host agent; the bot keeps running.
