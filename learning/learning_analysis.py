"""Phase 2 Piece 16: the learning-analysis orchestration service, run as an
explicit CLI command (`python main.py learning-analysis`) -- never a
thread, timer, or hook in the trade-close, risk, or scheduler paths.

Steps (each isolated: one failing step is recorded and the rest continue;
nothing here can touch a canonical record or the trading loop):
 1. score-component data quality (learning/score_component_quality.py)
 2. archive evaluation of recorded signals (learning/signal_outcome_evaluation.py)
 3. canonical trade evaluations (learning/learning_evidence.py)
 4. calibration per evidence class (learning/calibration.py)
 5. pattern discovery (learning/pattern_discovery.py)
 6. experiment results + prior hypotheses/proposals (context only)
 7. optionally ONE bounded Claude call (learning/ai_learning_context.py)
 8. optionally record (--record): report, archive evaluations, AI evidence,
    proposals (GENERATED -> REVIEW_REQUIRED), failed-experiment sync, and
    -- only with --create-experiments -- at most 5 experiments for
    proposals a HUMAN already accepted.

Default is analysis-only: reads through a read-only SQLite connection
(ReadOnlyLearningStore, mode=ro) and writes nothing. Re-running on
unchanged data writes no duplicate deterministic records (report,
evaluations and proposals are keyed by content hash).

Piece 15 context gap: Piece 15's hypothesis context omits regime,
strategy-version and incident notes (no DB access at its call site). This
command has DB access and includes the regime distribution of signals and
the count of SYSTEM_ERROR audit events as deterministic facts; it does not
include strategy-version notes.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from ai.provider import provider_identity
from ai.router import AIRouter
from evidence.ai_evidence import record_ai_evidence
from knowledge.research_context import frame_untrusted_text
from learning.ai_learning_context import (
    build_learning_analysis_facts,
    parse_learning_response,
    run_learning_ai_analysis,
)
from learning.calibration import UNIT_DAY, UNIT_TRADE, calibrate
from learning.evidence_provenance import (
    EVIDENCE_CLASSES,
    HISTORICAL_ARCHIVE_EVIDENCE,
    INSUFFICIENT_EVIDENCE,
    REAL_PRODUCTION_EVIDENCE,
)
from learning.improvement_proposals import (
    ACCEPTED_FOR_EXPERIMENT,
    EXPERIMENT_CREATED,
    all_proposals,
    create_experiment_for_accepted,
    record_failed_experiment_if_failed,
    submit_generated_proposal,
)
from learning.learning_evidence import (
    archive_evaluations_as_evidence,
    experiment_results,
    trade_prediction_evaluations,
)
from learning.memory import MemoryStore
from learning.pattern_discovery import STRENGTH_EXPLORATORY, discover_patterns
from learning.score_component_quality import component_limitations
from learning.signal_outcome_evaluation import evaluate_signals

LEARNING_ANALYSIS_VERSION = "learning_analysis_v1"
ANALYSIS_REPORT_MEMORY_TYPE = "learning_analysis_report"
PREDICTION_EVALUATION_MEMORY_TYPE = "prediction_evaluation"
MAX_EXPERIMENTS_CREATED_PER_RUN = 5  # mirrors MAX_EXPERIMENTS_EVALUATED_PER_AUTO_RUN
MAX_PRIOR_HYPOTHESES = 10
_LOOKBACK = 100_000
NO_DATA = "NO_DATA"


class ReadOnlyLearningStore:
    """MemoryStore.recent() + signal/audit reads over a read-only SQLite
    connection (mode=ro). Never creates a table or writes a byte; a
    missing database or table reads as empty."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _rows(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        if not self.path.exists():
            return []
        try:
            with sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True) as conn:
                return conn.execute(query, params).fetchall()
        except sqlite3.OperationalError:
            return []

    def recent(self, memory_type: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        query = "SELECT memory_id,timestamp,memory_type,payload FROM learning_memory"
        params: tuple[Any, ...] = ()
        if memory_type:
            query += " WHERE memory_type=?"
            params = (memory_type,)
        query += " ORDER BY timestamp DESC LIMIT ?"
        return [
            {"memory_id": r[0], "timestamp": r[1], "memory_type": r[2], "payload": json.loads(r[3])}
            for r in self._rows(query, params + (limit,))
        ]

    def signals(self) -> list[dict[str, Any]]:
        """Same flattening as storage.database.Database.recent_signals."""
        out = []
        for (payload,) in self._rows("SELECT payload FROM signals ORDER BY timestamp"):
            record = json.loads(payload)
            features = record.pop("features", {}) or {}
            out.append({**features, **record})
        return out

    def system_incident_count(self) -> int | None:
        rows = self._rows("SELECT COUNT(*) FROM audit_events WHERE event_type = 'SYSTEM_ERROR'")
        return rows[0][0] if rows else None


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _prior_hypotheses(reader: Any) -> list[dict[str, Any]]:
    """Earlier AI-proposed hypotheses -- CONTEXT ONLY (labelled HYPOTHESIS),
    never counted as evidence. Newest first, bounded."""
    out = []
    for row in reader.recent(memory_type="experiment", limit=_LOOKBACK):
        params = (row.get("payload") or {}).get("parameters") or {}
        if params.get("source") == "ai_proposed" and isinstance(params.get("hypothesis_condition"), dict):
            out.append({"experiment_id": row.get("memory_id"), "condition": params["hypothesis_condition"]})
        if len(out) >= MAX_PRIOR_HYPOTHESES:
            break
    return out


def run_learning_analysis(
    *,
    reader: Any,
    signals: list[dict[str, Any]],
    capture_dir: Path | None,
    now: datetime,
    as_of: datetime | None = None,
    ai_router: AIRouter | None = None,
    writer: MemoryStore | None = None,
    create_experiments: bool = False,
    max_experiments: int = MAX_EXPERIMENTS_CREATED_PER_RUN,
    system_incident_count: int | None = None,
    evaluator: Callable[..., list[dict[str, Any]]] = evaluate_signals,
) -> dict[str, Any]:
    as_of = as_of or now
    steps: dict[str, dict[str, Any]] = {}

    def step(name: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            value = fn()
            steps[name] = {"status": "OK"}
            return value
        except Exception as exc:  # noqa: BLE001 - a learning step must never break the command or the trading system.
            steps[name] = {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"}
            return default

    if create_experiments and writer is None:
        raise ValueError("create_experiments requires recording (a writer)")
    max_experiments = max(0, min(max_experiments, MAX_EXPERIMENTS_CREATED_PER_RUN))

    limitations = step("component_quality", lambda: component_limitations(signals), [])
    archive_raw = step("archive_evaluation", lambda: evaluator(signals, capture_dir), [])
    archive = step("archive_evidence", lambda: archive_evaluations_as_evidence(archive_raw), [])
    trades = step("trade_evaluations", lambda: trade_prediction_evaluations(reader), [])
    evaluations = archive + trades

    def _calibration() -> dict[str, Any]:
        out = {}
        for cls in sorted({e["evidence_class"] for e in evaluations} - {INSUFFICIENT_EVIDENCE}):
            rows = [e for e in evaluations if e["evidence_class"] == cls]
            out[cls] = calibrate(rows, UNIT_DAY if cls == HISTORICAL_ARCHIVE_EVIDENCE else UNIT_TRADE)
        return out

    calibration = step("calibration", _calibration, {})
    patterns = step(
        "pattern_discovery",
        lambda: discover_patterns(evaluations, as_of=as_of, generated_at=now, component_limitations=limitations),
        {"evidence_classes": {}, "excluded": {}},
    )
    experiments = step("experiment_results", lambda: experiment_results(reader), [])
    prior_hypotheses = step("prior_hypotheses", lambda: _prior_hypotheses(reader), [])
    prior_proposals = step("prior_proposals", lambda: all_proposals(reader), [])

    classes = patterns.get("evidence_classes", {})
    data_sufficiency = {
        cls: (classes[cls]["data_sufficiency"] if cls in classes else NO_DATA)
        for cls in EVIDENCE_CLASSES if cls != INSUFFICIENT_EVIDENCE
    }
    trade_counts = Counter(e["evidence_class"] for e in trades)
    analysis: dict[str, Any] = {
        "learning_analysis_version": LEARNING_ANALYSIS_VERSION,
        "generated_at": now.isoformat(),
        "as_of": as_of.isoformat(),
        "real_closed_trades": trade_counts.get(REAL_PRODUCTION_EVIDENCE, 0),
        "trade_evaluations_by_class": dict(sorted(trade_counts.items())),
        "archive_evaluations": {
            "total": len(archive),
            "by_classification": dict(sorted(Counter(e["classification"] for e in archive).items())),
            "unresolved_reasons": dict(sorted(Counter(
                e["unresolved_reason"] for e in archive if e.get("unresolved_reason")).items())),
            "distinct_trading_days": len({e["trading_day"] for e in archive if e.get("trading_day")}),
        },
        "data_sufficiency": data_sufficiency,
        "calibration": calibration,
        "patterns": patterns,
        "experiment_results": experiments,
        "component_limitations": limitations,
        "regime_distribution_of_signals": dict(sorted(Counter(str(s.get("regime")) for s in signals).items())),
        "system_incident_count": system_incident_count,
        "prior_hypotheses": prior_hypotheses,
        "prior_proposals": prior_proposals,
    }
    stable = {k: v for k, v in analysis.items() if k not in ("generated_at", "as_of", "patterns")}
    stable["pattern_results"] = [
        (f["pattern_id"], f["result"]) for c in sorted(classes) for f in classes[c]["findings"]
    ]
    stable["evaluation_ids"] = sorted((e["evaluation_id"], e["classification"]) for e in evaluations)
    analysis["report_id"] = "lrep-" + _hash(stable)[:24]

    ai_summary: dict[str, Any] = {"requested": ai_router is not None}
    parsed: dict[str, Any] | None = None
    evidence = None
    if ai_router is not None:
        def _ai() -> None:
            nonlocal parsed, evidence
            facts = build_learning_analysis_facts(analysis, frame=frame_untrusted_text)
            result, evidence = run_learning_ai_analysis(ai_router, facts, now)
            known = {f["pattern_id"] for c in classes.values() for f in c["findings"]}
            sufficient = any(classes[c]["data_sufficiency"] == STRENGTH_EXPLORATORY for c in classes)
            structured = (result.source_facts or {}).get("structured") if result is not None else None
            parsed = parse_learning_response(structured, known_pattern_ids=known, data_sufficient=sufficient)
            parsed["provider_id"] = provider_identity(ai_router.provider)
            ai_summary.update(
                context_id=facts["context_id"], available=evidence.available, error=evidence.error,
                provider_id=provider_identity(ai_router.provider),
                provider=evidence.provider, model=evidence.model, ai_evidence_id=evidence.ai_evidence_id,
                proposals_parsed=len(parsed["proposals"]), answers=parsed["answers"],
                unsupported_numeric_claims=parsed["unsupported_numeric_claims"],
                dropped_keys=parsed["dropped_keys"],
            )
        step("claude_analysis", _ai, None)

    recorded: dict[str, Any] = {"enabled": writer is not None}
    if writer is not None:
        recorded.update(_record(writer, analysis, archive, evidence, parsed, now, create_experiments,
                                max_experiments, step))

    return {
        "analysis": analysis,
        "ai": ai_summary,
        "recorded": recorded,
        "steps": steps,
    }


def _record(writer, analysis, archive, evidence, parsed, now, create_experiments, max_experiments, step):
    out: dict[str, Any] = {}

    def _report() -> bool:
        existing = {
            (r.get("payload") or {}).get("report_id")
            for r in writer.recent(memory_type=ANALYSIS_REPORT_MEMORY_TYPE, limit=_LOOKBACK)
        }
        if analysis["report_id"] in existing:
            return False
        writer.append(ANALYSIS_REPORT_MEMORY_TYPE, analysis, now)
        return True

    out["report_written"] = step("record_report", _report, False)

    def _evaluations() -> int:
        existing = {
            (r.get("payload") or {}).get("evaluation_id")
            for r in writer.recent(memory_type=PREDICTION_EVALUATION_MEMORY_TYPE, limit=_LOOKBACK)
        }
        written = 0
        for e in archive:
            if e["evaluation_id"] not in existing:
                writer.append(PREDICTION_EVALUATION_MEMORY_TYPE, e, now)
                existing.add(e["evaluation_id"])
                written += 1
        return written

    out["evaluations_written"] = step("record_evaluations", _evaluations, 0)
    if evidence is not None:
        out["ai_evidence_id"] = step("record_ai_evidence", lambda: record_ai_evidence(writer, evidence, now), None)

    def _proposals() -> list[dict[str, Any]]:
        results = []
        findings = {
            f["pattern_id"]: f for c in analysis["patterns"].get("evidence_classes", {}).values() for f in c["findings"]
        }
        for proposal in (parsed or {}).get("proposals", []):
            supporting = [findings[i] for i in proposal["supporting_pattern_ids"] if i in findings]
            content = {
                **{k: proposal.get(k) for k in (
                    "title", "description", "strategy", "regime", "counterevidence", "limitations",
                    "expected_improvement", "proposed_experiment", "success_criteria", "failure_criteria",
                    "confidence_level", "hypothesis_condition", "supporting_pattern_ids")},
                "source_evidence_ids": sorted({sid for f in supporting for sid in f["source_record_ids"]})[:200],
                "prediction_record_ids": sorted({sid for f in supporting for sid in f["source_record_ids"]
                                                 if sid.startswith("signal:")})[:200],
                "trade_outcome_ids": sorted({sid for f in supporting for sid in f["source_record_ids"]
                                             if not sid.startswith("signal:")})[:200],
            }
            provenance = {
                "ai_provider": evidence.provider if evidence else None,
                # Phase 2 Piece 17: vendor identity for independence checks.
                "ai_provider_id": (parsed or {}).get("provider_id"),
                "ai_model": evidence.model if evidence else None,
                "ai_evidence_id": evidence.ai_evidence_id if evidence else None,
                "learning_context_id": (evidence.knowledge_context or {}).get("context_id") if evidence else None,
                "input_hash": evidence.input_hash if evidence else None,
                "analysis_report_id": analysis["report_id"],
                "measured_evidence": [{"pattern_id": f["pattern_id"], "result": f["result"]} for f in supporting],
                "ai_text_label": "AI_INTERPRETATION",
                "unsupported_numeric_claims": parsed.get("unsupported_numeric_claims", []),
                "confidence_capped": proposal.get("confidence_capped"),
            }
            pid, created = submit_generated_proposal(writer, content, provenance, now)
            results.append({"proposal_id": pid, "created": created})
        return results

    out["proposals"] = step("record_proposals", _proposals, [])

    def _sync_failed() -> list[str]:
        return [
            p["proposal_id"] for p in all_proposals(writer)
            if p["status"] == EXPERIMENT_CREATED and record_failed_experiment_if_failed(writer, p["proposal_id"], now)
        ]

    out["failed_experiments_recorded"] = step("sync_failed_experiments", _sync_failed, [])

    if create_experiments:
        def _create() -> list[dict[str, Any]]:
            created = []
            for p in all_proposals(writer):
                if len(created) >= max_experiments:
                    break
                if p["status"] == ACCEPTED_FOR_EXPERIMENT:
                    created.append({"proposal_id": p["proposal_id"],
                                    "experiment_id": create_experiment_for_accepted(writer, p["proposal_id"], now)})
            return created

        out["experiments_created"] = step("create_experiments", _create, [])
    return out
