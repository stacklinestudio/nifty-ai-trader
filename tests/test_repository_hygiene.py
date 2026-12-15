"""Phase 2 Piece 21: repository hygiene for a PUBLIC repository.

Local-only artefacts (credentials, the token-exchange script, the Obsidian
vault, databases, private market data, generated reports) must be ignored,
and nothing secret-shaped may be tracked. Read-only git queries only.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (REPO / ".git").exists(), reason="not a git checkout"
)

MUST_BE_IGNORED = (
    ".env.local", "ee.py", "NiftyAITrader/note.md", "NiftyAITrader/06-Trades/x.md", "nifty_ai_trader.db",
    "data/private/nifty_index_minute.csv", "data/private/option_tick_capture/nifty_option_ticks.jsonl",
    "reports/generated/day_report.md", "secrets/kite_access.token", "logs/app.log", "x.token",
)
FORBIDDEN_TRACKED = re.compile(
    r"(^|/)(\.env(\.(?!example$)[^/]+)?|ee\.py|[^/]+\.(db|sqlite|csv|jsonl|token))$|^(NiftyAITrader|data/private|"
    r"reports/generated|secrets|logs)/"
)
SECRET_SHAPES = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_\-]{30,}"),
)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, check=False).stdout


@pytest.mark.parametrize("path", MUST_BE_IGNORED)
def test_local_only_artefacts_are_ignored(path):
    out = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=REPO, check=False)
    assert out.returncode == 0, f"{path} is not git-ignored"


def test_no_local_only_artefact_is_tracked():
    tracked = [p for p in _git("ls-files").splitlines() if FORBIDDEN_TRACKED.search(p)]
    assert tracked == []


def test_no_secret_shaped_value_in_tracked_files():
    offenders = []
    for path in _git("ls-files").splitlines():
        full = REPO / path
        if not full.is_file() or full.stat().st_size > 2_000_000:
            continue
        text = full.read_text(encoding="utf-8", errors="ignore")
        for pattern in SECRET_SHAPES:
            for match in pattern.finditer(text):
                window = text[max(0, match.start() - 80): match.end()]
                if "FIXTURE" in window or "fixture" in window:
                    continue  # explicitly fake test values
                offenders.append((path, match.group(0)[:6] + "..."))
    assert offenders == []
