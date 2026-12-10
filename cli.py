#!/usr/bin/env python3
"""Entry point of the `claude-hub` command (the launcher runs it); the code is lib/claude_hub/cli.py."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from claude_hub.cli import main  # noqa: E402

sys.exit(main())
