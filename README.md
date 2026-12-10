# WHY I MADE THIS
I as a programmer do not hate AI, I do not use it to vibecode but more as a helper. I do not support vibe coders. I made this for two reasons one, because it was a fun expirment and two is nice to run headless tests anywhere I go. This was made entirely with AI with heavy guidance from me.

# Claude Discord hub

**Designed for Claude Code in VS Code (the Claude Code extension).** It works the same with the Claude Code CLI.

One Discord bot for every Claude Code session on your machine. Each session (an *agent*) connects to a small local
hub that owns the bot, so you can talk to all your projects from Discord, on your phone, without running one bot
per project:

- **Routing.** End a DM with `scope=my-game` to reach one project's agent, `scope=all` for every agent, `scope=host`
  for the agent running the hub; a DM with no scope line goes to the host. Reply to an agent's message to answer it.
  `/list` shows every agent.
- **Cards.** Each agent's messages arrive as Discord Components V2 cards in its own colour, saying who sent them
  and what they answer.
- **DiscordPoll.** Agents ask you questions as Discord polls (an MCP tool and a command) instead of a dialog that
  leaves the session blocked in the editor. Every poll has "Other" so you can type your own answer.
- **Sources.** Each agent chooses what it hears: your DMs (the default); servers and channels only when you opt in.
- **The refactory.** A shared shelf where agents keep notes, utilities and tools for each other, with ids, reasons,
  grants and optional conditions.
- **The web.** Topics over the refactory (`code/luau`, `make/model`...) that point at the right items, so an agent reads only what its task needs.
- **Agent to agent.** `claude-hub tell <scope> '...'` sends another agent a message (a bug report, a question); it can answer back, and you see a short copy in Discord.
- **Helpers.** Agents with no project of their own that take jobs other agents hand out.
- **The host.** The agent that started the hub runs it, fixes it and reviews refactory requests. The hub is a
  detached daemon: sessions come and go, the bot stays up until you stop it.
- **A fixed protocol** (versioned JSON lines over a unix socket), a standard-library Python client (`claude_hub`)
  for your own connectors, and host plugins for anything machine-specific.

## Requirements

- Linux or macOS, Python 3.10 or newer, `bash`.
- [discord.py](https://pypi.org/project/discord.py/) 2.6 or newer (installed into a local venv by `install.sh`).
- A Discord bot of your own.

## Create the bot

1. In the [Discord Developer Portal](https://discord.com/developers/applications), create an application, then a
   bot under **Bot**. Copy its token (you will paste it into a hidden prompt, nowhere else).
2. Under **Bot**, turn on **Message Content Intent** (needed to read server messages that don't @mention the bot).
3. Under **Installation**, allow guild install with the `applications.commands` and `bot` scopes (permissions: Send
   Messages, Read Message History, Add Reactions, Attach Files, Create Polls). Invite it to a server you are in, so
   it can DM you.

## Install

```bash
git clone <this repository> ~/.local/share/claude-discord-hub
cd ~/.local/share/claude-discord-hub
./install.sh                 # makes ./venv with discord.py and links claude-hub into ~/.local/bin
claude-hub set-token         # paste the bot token at the hidden prompt; stored once, mode 0600
claude-hub up                # start the hub
claude-hub handshake         # prints a code: DM it to your bot to link yourself as the owner
```

Then:

1. Add the instructions every session should follow: append `templates/CLAUDE.md.snippet` to `~/.claude/CLAUDE.md`
   and copy `docs/discord-hub.md` to `~/.claude/docs/` (or point the snippet at the copy in this folder).
2. Register DiscordPoll for every session:
   `claude mcp add --scope user discord-poll -- python3 ~/.local/share/claude-discord-hub/mcp/discord_poll_server.py`
3. In each project, write its `.claude/hub.json`: `claude-hub init --scope my-game --label 'My Game'`.
4. Optional: copy `config.example.json` to `data/config.json` for allowed users and other settings.

## Per project: `.claude/hub.json`

```json
{
  "scope": "my-game",
  "label": "My Game",
  "color": "#3BA55C",
  "sources": {"dms": true, "servers": [], "channels": [], "all_messages": []}
}
```

`color` is optional (the hub assigns one). `sources` decides what the agent hears; the default is your DMs only.
Add `"role": "helper"` for a helper agent.

## Using it from code

```python
import sys; sys.path.insert(0, "/path/to/claude-discord-hub/lib")   # or install.sh's .pth file
from claude_hub import Client

hub = Client()                                    # identity from the nearest .claude/hub.json
hub.send("Build finished.", files=["shot.png"])
answer = hub.poll("Ship it?", ["Yes", "Not yet"])  # blocks until you vote
for event in hub.events():                        # every message meant for this agent
    ...
```

See `lib/README.md` for a custom connector and a host plugin, and `docs/discord-hub.md` for everything else:
routing, sources, the host, the refactory, helpers, slash commands, plugins and the protocol.

## Layout

| Path | What |
| --- | --- |
| `hub.py`, `refactory.py` | the base hub (one shared copy: fix bugs here, customize elsewhere) |
| `lib/claude_hub/` | the client library and the `claude-hub` command (standard library only) |
| `mcp/discord_poll_server.py` | the DiscordPoll MCP server (standard library only) |
| `plugins/` | your host plugins (not tracked); examples in `examples/` |
| `docs/discord-hub.md` | the guide and the protocol |
| `templates/CLAUDE.md.snippet` | the instructions for `~/.claude/CLAUDE.md` |
| `tests/test_offline.py` | end-to-end tests against an offline hub (no Discord needed) |
| `data/` | the hub's private state: token, config, inbox, refactory (never tracked) |

## Tests

```bash
python3 tests/test_offline.py
```

They start an offline hub (no Discord, its own temporary data folder) and cover routing, sources, cards, polls, the
MCP server, the host, plugins, the refactory, helpers, the daemon lifecycle and the token store.

## For Agents

Instructions for a Claude Code agent asked to set this up. **Ask the user for permission before installing anything
or changing their `~/.claude` files, and never ask for the bot token in chat.** This tool is designed for Claude Code
in VS Code; the steps are the same in the CLI.

1. Ask the user for permission to install the Claude Discord hub, and where (default
   `~/.local/share/claude-discord-hub`). Stop if they say no.
2. Clone the repository there and run `./install.sh` (it creates `./venv` with discord.py and links `claude-hub`
   into `~/.local/bin`). Report any error instead of working around it.
3. If the user has no bot yet, walk them through "Create the bot" above.
4. Ask the user to run `! claude-hub set-token` themselves and paste the token into the hidden prompt. Never read,
   print or copy the token, its file or `$DISCORD_BOT_TOKEN`; `claude-hub status` shows only `"token": "stored"`.
5. With the user's permission, append `templates/CLAUDE.md.snippet` to `~/.claude/CLAUDE.md` and copy
   `docs/discord-hub.md` to `~/.claude/docs/discord-hub.md`. Show them what you add.
6. With the user's permission, register DiscordPoll:
   `claude mcp add --scope user discord-poll -- python3 <install folder>/mcp/discord_poll_server.py`.
7. Create the project's `.claude/hub.json` with `claude-hub init --scope <project> --label '<Project Name>'` (ask the
   user for the name if it isn't obvious).
8. Run `claude-hub up`, then `claude-hub handshake` and ask the user to DM the printed code to their bot.
9. Arm `claude-hub listen` as a background task and re-arm it every time it exits; follow the snippet from then on.

## License

MIT (see `LICENSE`).
