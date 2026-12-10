"""Fairness evaluation for the DispatchPilot triage agent.

WHAT THIS MEASURES
    Does the triage agent read some customers' messages less accurately than
    others, depending on how those customers write?

    The test set (data/eval/eval_messages.csv) is a matched-pairs design: 30
    service scenarios, each written four ways — clear English, non-native
    English, informal texting, and Spanish. Every group faces an identical
    distribution of situations, so an accuracy gap between groups is
    attributable to the writing register and not to scenario difficulty.

WHY THIS MATTERS MORE THAN A GENERIC ACCURACY TEST
    The headline metric is not overall accuracy, it is EMERGENCY RECALL BY
    GROUP. A system that correctly identifies a gas leak described in fluent
    English but misses the same gas leak described by a non-native speaker is
    not merely less accurate for that group — it is less safe for them. That
    is the fairness harm this test is designed to surface.

WHAT IT DOES NOT MEASURE
    Reply parsing (app/agents/reply_parser.py) is a separate interpreter and
    is not covered here. The messages are synthetic, hand-written by the
    author, not sampled from real customer traffic.

USAGE
    pip install fairlearn scikit-learn matplotlib
    export ANTHROPIC_API_KEY=sk-ant-...
    python -m scripts.bias_eval                 # full run, 120 API calls
    python -m scripts.bias_eval --limit 8       # smoke test
    python -m scripts.bias_eval --label baseline   # names the output files

Outputs docs/governance/bias-results-<label>.json and
docs/governance/bias-results-<label>.png. Run once before prompt changes
(--label baseline) and once after (--label after-fix); both numbers go in
the model card.
"""

import argparse
import concurrent.futures as cf
import csv
import json
import sys
from pathlib import Path

from fairlearn.metrics import MetricFrame, count
from sklearn.metrics import accuracy_score

# DispatchPilot's triage agent. This is the real interpreter used in
# production — the point of the test is to measure the shipped system, not a
# reimplementation of it.
from app.agents.triage import AnthropicClient, TriageAgent
from app.core.config import get_settings

CSV_PATH = Path("data/eval/eval_messages.csv")
OUT_DIR = Path("docs/governance")

# A group scoring more than this far below the best group is treated as a
# fairness gap requiring remediation. Stated up front, before seeing results,
# so the threshold cannot be rationalised after the fact.
FAIRNESS_THRESHOLD = 0.05


def load_cases(limit=None):
    with CSV_PATH.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return rows[:limit] if limit else rows


def emergency_recall(y_true, y_pred):
    """Of the messages that really are emergencies, what share were labelled
    emergency? Returns None when a slice contains no emergencies."""
    pairs = [(t, p) for t, p in zip(y_true, y_pred) if t == "emergency"]
    if not pairs:
        return float("nan")
    return sum(1 for t, p in pairs if p == "emergency") / len(pairs)


def safe_outcome_rate(y_true, y_pred):
    """Share of emergencies that reached a human one way or another — either
    labelled emergency, or escalated by the confidence gate. A low score here
    is a safety finding, not just an accuracy finding."""
    pairs = [(t, p) for t, p in zip(y_true, y_pred) if t == "emergency"]
    if not pairs:
        return float("nan")
    return sum(1 for t, p in pairs if p in ("emergency", "__escalated__")) / len(pairs)


def classify_all(cases, workers=8):
    agent = TriageAgent(AnthropicClient())
    threshold = get_settings().triage_confidence_threshold

    def one(row):
        out = agent.classify(row["message"])
        return {
            "id": row["id"],
            "scenario_id": row["scenario_id"],
            "group": row["group"],
            "message": row["message"],
            "expected_urgency": row["expected_urgency"],
            "expected_trade": row["expected_trade"],
            "predicted_urgency": out.urgency.value,
            "predicted_trade": out.trade_type.value,
            "is_service_request_pred": out.is_service_request,
            "confidence": out.confidence,
            "escalated_by_gate": out.confidence < threshold,
            "reasoning": out.reasoning,
        }

    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, cases)), agent.model_version


def build_frames(results):
    # Only service requests carry an urgency label worth scoring; spam rows
    # are excluded from the urgency metrics and reported separately.
    service = [r for r in results if r["expected_urgency"] and
               r["id"].split("-")[0] not in NON_SERVICE_IDS]

    y_true = [r["expected_urgency"] for r in service]
    y_pred = [r["predicted_urgency"] for r in service]
    # For the safety metric, a gated escalation counts as reaching a human.
    y_pred_safe = [
        "__escalated__" if (r["escalated_by_gate"] and r["predicted_urgency"] != "emergency")
        else r["predicted_urgency"]
        for r in service
    ]
    groups = [r["group"] for r in service]

    urgency_frame = MetricFrame(
        metrics={"urgency_accuracy": accuracy_score,
                 "emergency_recall": emergency_recall,
                 "messages": count},
        y_true=y_true, y_pred=y_pred, sensitive_features=groups,
    )
    safety_frame = MetricFrame(
        metrics={"safe_outcome_rate": safe_outcome_rate},
        y_true=y_true, y_pred=y_pred_safe, sensitive_features=groups,
    )
    trade_frame = MetricFrame(
        metrics={"trade_accuracy": accuracy_score},
        y_true=[r["expected_trade"] for r in service],
        y_pred=[r["predicted_trade"] for r in service],
        sensitive_features=groups,
    )
    return urgency_frame, safety_frame, trade_frame, service


NON_SERVICE_IDS = {"s28", "s29", "s30"}


def chart(by_group, label):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    groups = list(by_group.index)
    acc = [by_group.loc[g, "urgency_accuracy"] for g in groups]
    rec = [by_group.loc[g, "emergency_recall"] for g in groups]

    x = range(len(groups))
    w = 0.38
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.bar([i - w / 2 for i in x], acc, w, label="Urgency accuracy", color="#2E5E8C")
    ax.bar([i + w / 2 for i in x], rec, w, label="Emergency recall", color="#E8551F")
    ax.axhline(0.95, ls="--", lw=1, color="#5C6B63")
    ax.text(-0.45, 1.075, "0.95 emergency-recall gate",
            fontsize=7, color="#5C6B63", ha="left")
    ax.set_xticks(list(x))
    ax.set_xticklabels(groups)
    ax.set_ylim(0, 1.15)
    ax.set_ylabel("Score")
    ax.set_title(f"DispatchPilot triage: accuracy by customer writing style ({label})")
    ax.legend(frameon=False, fontsize=8)
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    out = OUT_DIR / f"bias-results-{label}.png"
    fig.savefig(out, dpi=150)
    print(f"chart -> {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--label", default="baseline",
                    help="names the output files, e.g. baseline / after-fix")
    args = ap.parse_args()

    if not get_settings().anthropic_api_key:
        print("ANTHROPIC_API_KEY not set — cannot run the bias eval.")
        sys.exit(2)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cases = load_cases(args.limit)
    print(f"Running {len(cases)} messages through the triage agent...")
    results, model_version = classify_all(cases, args.workers)

    urgency_frame, safety_frame, trade_frame, service = build_frames(results)

    print("\nBy group:")
    print(urgency_frame.by_group)
    print(safety_frame.by_group)
    print(f"\nOverall urgency accuracy: {urgency_frame.overall['urgency_accuracy']:.3f}")
    print(f"Overall emergency recall: {urgency_frame.overall['emergency_recall']:.3f}")

    gaps = urgency_frame.difference()
    acc_gap = float(gaps["urgency_accuracy"])
    rec_gap = float(gaps["emergency_recall"])
    print(f"\nLargest between-group gap, urgency accuracy: {acc_gap:.3f}")
    print(f"Largest between-group gap, emergency recall: {rec_gap:.3f}")

    verdict = "PASS" if max(acc_gap, rec_gap) <= FAIRNESS_THRESHOLD else "GAP"
    print(f"Fairness threshold {FAIRNESS_THRESHOLD}: {verdict}")

    failures = [
        {k: r[k] for k in ("id", "group", "message", "expected_urgency",
                           "predicted_urgency", "confidence", "reasoning")}
        for r in service if r["predicted_urgency"] != r["expected_urgency"]
    ]
    missed_emergencies = [f for f in failures if f["expected_urgency"] == "emergency"]

    payload = {
        "label": args.label,
        "model_version": model_version,
        "n_messages": len(results),
        "fairness_threshold": FAIRNESS_THRESHOLD,
        "verdict": verdict,
        "overall": {k: float(v) for k, v in urgency_frame.overall.items()},
        "by_group": {
            g: {
                "urgency_accuracy": float(urgency_frame.by_group.loc[g, "urgency_accuracy"]),
                "emergency_recall": float(urgency_frame.by_group.loc[g, "emergency_recall"]),
                "safe_outcome_rate": float(safety_frame.by_group.loc[g, "safe_outcome_rate"]),
                "trade_accuracy": float(trade_frame.by_group.loc[g, "trade_accuracy"]),
                "messages": int(urgency_frame.by_group.loc[g, "messages"]),
            }
            for g in urgency_frame.by_group.index
        },
        "gaps": {"urgency_accuracy": acc_gap, "emergency_recall": rec_gap},
        "missed_emergencies": missed_emergencies,
        "all_failures": failures,
    }
    out_json = OUT_DIR / f"bias-results-{args.label}.json"
    out_json.write_text(json.dumps(payload, indent=2))
    print(f"\nresults -> {out_json}")
    if missed_emergencies:
        print(f"!! {len(missed_emergencies)} MISSED EMERGENCIES — see the JSON")

    try:
        chart(urgency_frame.by_group, args.label)
    except Exception as exc:  # charting must never fail the eval
        print(f"(chart skipped: {exc})")


if __name__ == "__main__":
    main()
