"""One version everywhere: the package, the command, the Claude Code plugin and what the website tells search engines."""

import json
import re
from pathlib import Path

import sniffdog

ROOT = Path(__file__).parents[1]


def test_every_place_names_the_same_version():
    said = {
        "pyproject.toml": re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)[1],
        "plugin.json": json.loads((ROOT / "integrations/claude-code/.claude-plugin/plugin.json").read_text(encoding="utf-8"))["version"],
        "content.ts": re.search(r"export const VERSION = '([^']+)'",
                                (ROOT / "sniffdog-landing/src/content.ts").read_text(encoding="utf-8"))[1],
    }
    assert said == dict.fromkeys(said, sniffdog.__version__)
