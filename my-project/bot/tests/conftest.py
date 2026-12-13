"""bot.py reads its config at import time, so set a harmless test environment first."""

import os
import sys
import tempfile
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent.parent
_state_dir = tempfile.mkdtemp(prefix="pdf-agent-test-")

os.environ.update({
    "TELEGRAM_BOT_TOKEN": "0:test",
    "ALLOWED_USER_IDS": "1",
    "PROJECT_DIR": str(BOT_DIR.parent),
    "BOT_STATE_FILE": str(Path(_state_dir) / "sessions.json"),
})
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, str(BOT_DIR))
