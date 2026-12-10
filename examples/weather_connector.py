"""A minimal custom connector: answers DMs sent to its scope (end a DM with `scope=weather`)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from claude_hub import Client  # noqa: E402

hub = Client(scope="weather", label="Weather Bot")
for event in hub.events():
    if event["event"] == "dm" and event.get("scope") == "weather":
        city = event["text"].strip() or "here"
        hub.send(f"Sunny in {city}.", reply=event["id"])
