"""Phase 2 Piece 18: deterministic strategy comparison.

Compares strategy results ONLY when they share the same data snapshot,
evaluation methodology, cost-scenario assumptions and research version --
otherwise the comparison is refused (INCOMPATIBLE), never silently made.

Never ranks on a single metric and never names a "winner": strategies
with sufficient evidence are listed apart from insufficient ones, and the
only ordering relation offered is multi-metric Pareto dominance over
(out-of-sample MODERATE_SLIPPAGE mean, out-of-sample max drawdown,
walk-forward consistency). AI confidence is never an input.
"""

from __future__ import annotations

from typing import Any

COMPARISON_VERSION = "strategy_comparison_v1"
COMPATIBLE = "COMPATIBLE"
INCOMPATIBLE = "INCOMPATIBLE"


def _fingerprint(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "research_version": report["research_version"],
        "evidence_class": report["evidence_class"],
        "snapshot_id": report["data"]["snapshot_id"],
        "methodology": {k: report["methodology"][k] for k in (
            "warmup_days", "final_holdout_days", "walk_forward", "walk_forward_mode", "trade_rules")},
        "cost_scenarios": report["methodology"]["cost_scenarios"],
    }


def _row(strategy: dict[str, Any]) -> dict[str, Any]:
    oos = strategy["out_of_sample"]
    moderate = oos.get("MODERATE_SLIPPAGE", {})
    windows = strategy["walk_forward"]["windows"]
    tested = [w for w in windows if w["test"]["base_mean_points"] is not None]
    positive = sum(1 for w in tested if w["test"]["base_mean_points"] > 0)
    return {
        "strategy_id": strategy["strategy_id"],
        "classification": strategy["classification"]["classification"],
        "sufficient": strategy["classification"]["check_status"].get("sample") == "PASS",
        "oos_trade_days": oos["trade_days"],
        "oos_moderate_mean_points": moderate.get("mean_points"),
        "oos_max_drawdown_points": (moderate.get("daily") or {}).get("max_drawdown"),
        "walk_forward_consistency": (positive / len(tested)) if tested else None,
        "fragility": strategy["checks"]["fragility"]["status"],
        "cost_sensitivity": strategy["checks"]["cost_sensitivity"]["status"],
        "regime_dependence": strategy["checks"]["regime_dependence"]["status"],
    }


def _dominates(a: dict[str, Any], b: dict[str, Any]) -> bool:
    keys = (("oos_moderate_mean_points", 1), ("oos_max_drawdown_points", 1), ("walk_forward_consistency", 1))
    if any(a[k] is None or b[k] is None for k, _ in keys):
        return False
    at_least = all(a[k] * s >= b[k] * s for k, s in keys)
    strictly = any(a[k] * s > b[k] * s for k, s in keys)
    return at_least and strictly


def compare(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Accepts one or more research reports; compares every strategy in
    them if (and only if) all share one fingerprint."""
    if not reports:
        return {"comparison_version": COMPARISON_VERSION, "status": INCOMPATIBLE, "reason": "no reports"}
    prints = [_fingerprint(r) for r in reports]
    if any(p != prints[0] for p in prints[1:]):
        differing = sorted({k for p in prints[1:] for k in p if p[k] != prints[0][k]})
        return {"comparison_version": COMPARISON_VERSION, "status": INCOMPATIBLE,
                "reason": f"evaluation assumptions differ: {differing}; results are not comparable"}
    rows = [_row(s) for r in reports for s in r["strategies"]]
    sufficient = [r for r in rows if r["sufficient"]]
    insufficient = [r for r in rows if not r["sufficient"]]
    pareto = sorted(
        r["strategy_id"] for r in sufficient if not any(_dominates(o, r) for o in sufficient if o is not r)
    )
    return {
        "comparison_version": COMPARISON_VERSION,
        "status": COMPATIBLE,
        "fingerprint": prints[0],
        "sufficient_evidence": sorted(sufficient, key=lambda r: r["strategy_id"]),
        "insufficient_evidence": sorted(insufficient, key=lambda r: r["strategy_id"]),
        "pareto_non_dominated": pareto if len(sufficient) >= 2 else [],
        "winner": None,
        "winner_note": ("no winner is selected: single-metric ranking is not used, and "
                        + ("fewer than two strategies have sufficient evidence for any comparison"
                           if len(sufficient) < 2 else "Pareto non-domination is not a recommendation")),
        "underlying_proxy_note": reports[0]["underlying_proxy_note"],
    }
