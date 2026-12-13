"""Phase 2 Piece 16: provenance-based evidence classes.

An evidence class is STAMPED where a record is produced -- never guessed
from its content. A record with no stamp, or an unrecognised one, is
INSUFFICIENT_EVIDENCE: excluded from every count and every statistic.
Different classes are never pooled into one statistic.

- REAL_PRODUCTION_EVIDENCE: paper-executed trades on real live market data,
  produced only by main.py's live-session Orchestrator (the scheduler /
  start-day path). NOT real-money trades -- live money is disabled.
- HISTORICAL_ARCHIVE_EVIDENCE: derived after the fact from archived real
  data (learning/signal_outcome_evaluation.py's underlying direction hit).
- TEST_FIXTURE_EVIDENCE: built by test fixtures.
- SIMULATED_EVIDENCE: backtests, dry runs, demos.
- INSUFFICIENT_EVIDENCE: unknown/missing provenance (including every
  record written before this piece -- left untouched, never re-stamped).
"""

from __future__ import annotations

from typing import Any

REAL_PRODUCTION_EVIDENCE = "REAL_PRODUCTION_EVIDENCE"
HISTORICAL_ARCHIVE_EVIDENCE = "HISTORICAL_ARCHIVE_EVIDENCE"
TEST_FIXTURE_EVIDENCE = "TEST_FIXTURE_EVIDENCE"
SIMULATED_EVIDENCE = "SIMULATED_EVIDENCE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

STAMPABLE_EVIDENCE_CLASSES = (
    REAL_PRODUCTION_EVIDENCE,
    HISTORICAL_ARCHIVE_EVIDENCE,
    TEST_FIXTURE_EVIDENCE,
    SIMULATED_EVIDENCE,
)
EVIDENCE_CLASSES = STAMPABLE_EVIDENCE_CLASSES + (INSUFFICIENT_EVIDENCE,)

EVIDENCE_CLASS_FIELD = "evidence_class"


def validate_evidence_stamp(value: str | None) -> str | None:
    """None (no stamp) is allowed; anything else must be a stampable class."""
    if value is None:
        return None
    if value not in STAMPABLE_EVIDENCE_CLASSES:
        raise ValueError(f"unknown evidence_class {value!r}; expected one of {STAMPABLE_EVIDENCE_CLASSES}")
    return value


def evidence_class_of(payload: dict[str, Any] | None) -> str:
    """The stamped class, or INSUFFICIENT_EVIDENCE when absent/unknown."""
    value = (payload or {}).get(EVIDENCE_CLASS_FIELD)
    return value if value in STAMPABLE_EVIDENCE_CLASSES else INSUFFICIENT_EVIDENCE
