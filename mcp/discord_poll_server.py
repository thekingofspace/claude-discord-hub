#!/usr/bin/env python3
"""DiscordPoll: an MCP server (stdio, standard library only) that lets a Claude Code session ask the user a question
as a Discord poll through the hub, instead of a question dialog that leaves the session blocked in the editor.

The tool posts the poll to the owner's DM (in the asking agent's colour, with its label), waits for the vote, deletes
the poll and returns the answer. Every poll ends with "Other": choosing it makes the hub ask the owner to type the
answer, which comes back as `text`.

Register it once for every session (the hub must be installed; see the README):
    claude mcp add --scope user discord-poll -- python3 /path/to/claude-discord-hub/mcp/discord_poll_server.py

The agent's identity (scope, label, colour) comes from the session folder's .claude/hub.json, like `claude-hub`.
"""
import json
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from claude_hub import Client, HubError  # noqa: E402

SERVER_INFO = {"name": "discord-poll", "version": "1.0.0"}
TOOL = {
    "name": "DiscordPoll",
    "description": (
        "Ask the user a question as a Discord poll and wait for their vote (use it instead of an in-editor question "
        "whenever the Claude Discord hub is running, so the session never sits blocked). Give 1 to 9 options; an "
        "'Other' option is always added, and if the user picks it they type their own answer, returned as `text`. "
        "Ask only when the answer changes what gets built. Returns JSON: {question, choices, choice, text?, voter, "
        "waited_s} or {timeout: true}."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "The complete question, ending with a question mark."},
            "options": {
                "type": "array", "minItems": 1, "maxItems": 9,
                "description": "The choices (Other is added automatically; don't include it).",
                "items": {"type": "object", "properties": {
                    "label": {"type": "string", "description": "1 to 55 characters, shown as the poll answer."},
                    "description": {"type": "string", "description": "What choosing it means (shown above the poll)."}},
                    "required": ["label"]},
            },
            "multiSelect": {"type": "boolean", "default": False, "description": "Allow several choices."},
            "timeout": {"type": "number", "default": 1800, "description": "Seconds to wait for the vote."},
        },
        "required": ["question", "options"],
    },
}


def reply(message_id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def call_tool(arguments):
    try:
        client = Client()
        answer = client.poll(arguments["question"], arguments["options"], multi=bool(arguments.get("multiSelect")),
                             timeout=float(arguments.get("timeout") or 1800))
        return {"content": [{"type": "text", "text": json.dumps(answer, ensure_ascii=False)}], "isError": False}
    except (HubError, KeyError, ValueError) as problem:
        return {"content": [{"type": "text", "text": f"DiscordPoll failed: {problem}"}], "isError": True}


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply(None, error={"code": -32700, "message": "parse error"})
            continue
        method, message_id = message.get("method"), message.get("id")
        if message_id is None:              # a notification (e.g. notifications/initialized): no answer
            continue
        try:
            if method == "initialize":
                version = (message.get("params") or {}).get("protocolVersion") or "2024-11-05"
                reply(message_id, {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO})
            elif method == "ping":
                reply(message_id, {})
            elif method == "tools/list":
                reply(message_id, {"tools": [TOOL]})
            elif method == "tools/call":
                params = message.get("params") or {}
                if params.get("name") != TOOL["name"]:
                    reply(message_id, error={"code": -32602, "message": f"unknown tool {params.get('name')!r}"})
                else:
                    reply(message_id, call_tool(params.get("arguments") or {}))
            else:
                reply(message_id, error={"code": -32601, "message": f"method not found: {method}"})
        except Exception:
            reply(message_id, error={"code": -32603, "message": traceback.format_exc(limit=2)})


if __name__ == "__main__":
    main()
