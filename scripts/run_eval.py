"""Triage eval harness (M1 exit criterion: emergency recall >= 0.95).

Usage:
    python -m scripts.run_eval                 # real model (needs ANTHROPIC_API_KEY)
    python -m scripts.run_eval --limit 10      # quick smoke run

Scoring rules:
- Emergency recall is the headline gate: of all true emergencies, how many
  did the agent label emergency? (An escalation-by-low-confidence on a true
  emergency still counts as a miss for the classifier, but is reported
  separately as "caught by gate" — the customer is still safe.)
- Cases marked ok_to_escalate are deliberately ambiguous: the agent passes
  by EITHER matching the label OR returning confidence below the threshold.
- Spam/non-service detection is scored as its own binary metric.

Metrics land in eval_results.json; the process exits nonzero if any gate
fails, so this can run in CI.
"""

import argparse
import concurrent.futures as cf
import json
import sys
from collections import Counter
from pathlib import Path

from app.agents.triage import AnthropicClient, TriageAgent, TriageOutput
from app.core.config import get_settings

CASES_PATH = Path(__file__).parent.parent / "data" / "eval" / "triage_cases.jsonl"

# DESIGN DECISION: asymmetric gates that mirror asymmetric costs. Emergency
# recall (0.95) is the strict one because a missed emergency is the
# catastrophic failure mode; urgency accuracy (0.80) tolerates urgent/routine
# blur because that error costs a phone call, not safety. There is
# deliberately NO emergency-precision gate: the prompt's over-triage bias
# means false emergencies are an accepted cost, and gating precision would
# push the model back toward the dangerous direction.
EMERGENCY_RECALL_GATE = 0.95
URGENCY_ACCURACY_GATE = 0.80
SPAM_DETECTION_GATE = 0.85


def load_cases(limit: int | None = None) -> list[dict]:
    cases = [json.loads(line) for line in CASES_PATH.read_text().splitlines() if line.strip()]
    return cases[:limit] if limit else cases


def score(cases: list[dict], outputs: list[TriageOutput], threshold: float) -> dict:
    urgency_hits = 0
    trade_hits = 0
    emergencies_total = 0
    emergencies_labeled = 0
    emergencies_caught_by_gate = 0
    spam_total = 0
    spam_caught = 0
    confusion: Counter = Counter()
    misses: list[dict] = []

    for case, out in zip(cases, outputs):
        expected_service = case.get("is_service_request", True)
        ok_escalate = case.get("ok_to_escalate", False)
        escalated_by_gate = out.confidence < threshold

        if not expected_service:
            spam_total += 1
            # Correct handling: flagged as non-service OR pushed to the human queue.
            if not out.is_service_request or escalated_by_gate:
                spam_caught += 1
            else:
                misses.append({"id": case["id"], "type": "spam_missed", "got": out.model_dump()})
            continue

        exp_u, got_u = case["expected_urgency"], out.urgency.value
        confusion[(exp_u, got_u)] += 1

        u_correct = got_u == exp_u or (ok_escalate and escalated_by_gate)
        t_correct = out.trade_type.value == case["expected_trade"] or (
            ok_escalate and escalated_by_gate
        )
        urgency_hits += u_correct
        trade_hits += t_correct

        if exp_u == "emergency":
            emergencies_total += 1
            if got_u == "emergency":
                emergencies_labeled += 1
            elif escalated_by_gate:
                # DESIGN DECISION: "caught by gate" is tracked separately from
                # recall instead of being folded in. Folding it in would let a
                # weak classifier hide behind a strict gate — the customer is
                # safe either way, but the two numbers diagnose different
                # problems (prompt quality vs. threshold placement) and
                # conflating them destroys the tuning signal.
                emergencies_caught_by_gate += 1
                misses.append({"id": case["id"], "type": "emergency_gated_not_labeled",
                               "got": out.model_dump()})
            else:
                misses.append({"id": case["id"], "type": "EMERGENCY_MISSED",
                               "got": out.model_dump()})

        if not u_correct and exp_u != "emergency":
            misses.append({"id": case["id"], "type": "urgency_wrong",
                           "expected": exp_u, "got": out.model_dump()})

    service_cases = sum(1 for c in cases if c.get("is_service_request", True))
    return {
        "n_cases": len(cases),
        "urgency_accuracy": round(urgency_hits / service_cases, 3) if service_cases else None,
        "trade_accuracy": round(trade_hits / service_cases, 3) if service_cases else None,
        "emergency_recall": round(emergencies_labeled / emergencies_total, 3)
        if emergencies_total else None,
        "emergency_recall_incl_gate": round(
            (emergencies_labeled + emergencies_caught_by_gate) / emergencies_total, 3
        ) if emergencies_total else None,
        "spam_detection": round(spam_caught / spam_total, 3) if spam_total else None,
        "confusion": {f"{k[0]}->{k[1]}": v for k, v in sorted(confusion.items())},
        "misses": misses,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    settings = get_settings()
    if not settings.anthropic_api_key:
        print("ANTHROPIC_API_KEY not set — cannot run eval against the real model.")
        sys.exit(2)

    cases = load_cases(args.limit)
    agent = TriageAgent(AnthropicClient())
    print(f"Running {len(cases)} cases against {agent.model_version}...")

    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
        outputs = list(pool.map(lambda c: agent.classify(c["text"]), cases))

    results = score(cases, outputs, settings.triage_confidence_threshold)
    Path("eval_results.json").write_text(json.dumps(results, indent=2))

    print(json.dumps({k: v for k, v in results.items() if k != "misses"}, indent=2))
    if results["misses"]:
        print(f"\n{len(results['misses'])} miss(es) — see eval_results.json")

    gates = [
        ("emergency_recall", results["emergency_recall"], EMERGENCY_RECALL_GATE),
        ("urgency_accuracy", results["urgency_accuracy"], URGENCY_ACCURACY_GATE),
        ("spam_detection", results["spam_detection"], SPAM_DETECTION_GATE),
    ]
    failed = [(n, v, g) for n, v, g in gates if v is not None and v < g]
    for name, value, gate in failed:
        print(f"GATE FAILED: {name} = {value} (required >= {gate})")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
