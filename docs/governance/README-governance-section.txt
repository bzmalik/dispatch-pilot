PASTE THIS INTO YOUR REPO'S README.md
=====================================
Copy everything between the lines below and paste it into README.md, just
above the "## Tests" section. (This .txt wrapper is only so you can open it
easily — the content itself is Markdown for the README.)

--------------------------------8<--------------------------------

## Governance

This system is governed as well as built. The artifacts below are the
author's own work, in `docs/governance/`.

| Artifact | What it is |
|---|---|
| [Risk assessment](docs/governance/risk-assessment.pdf) | 10-risk register scored on a 5×5 likelihood × impact matrix, with 13 controls tagged to NIST AI RMF functions and ISO/IEC 42001 Annex A areas |
| [Model card](docs/governance/model-card.pdf) | Fact sheet for the triage agent: intended use, out-of-scope uses, evaluation, limitations, oversight, change log |
| [Rules tracker](docs/governance/rules-tracker.csv) | 10 messaging and AI instruments — TCPA, CTIA, A2P 10DLC, three state mini-TCPAs, Utah AI Policy Act, California BOT Act, Colorado AI Act, EU AI Act Art. 50 — each with applicability, reasoning, required control and current status |
| [Fairness test set](data/eval/eval_messages.csv) · [script](scripts/bias_eval.py) | 120 messages in a matched-pairs design: 30 scenarios × 4 writing registers (clear English, non-native English, informal texting, Spanish), scored with Fairlearn |

**The design principle.** The language model is bounded to interpreting
language. It never makes a decision: routine decisions are made by
deterministic code, and anything the model is not confident about is routed to
a human. Every decision, whoever made it, is logged with its actor and
reasoning. The model holds no tools, no database access and no ability to send
a message, so the worst outcome of a bad model response is a wrong
classification — which the confidence gate and the state machine already
contain.

**Fairness testing.** The headline metric is emergency recall *by customer
writing style*, not overall accuracy. A system that recognises a gas leak in
fluent English but misses the same gas leak written by a non-native speaker is
not merely less accurate for that group, it is less safe for them. The
matched-pairs design — the same 30 scenarios written four ways — means any
between-group gap is attributable to the writing register rather than to
scenario difficulty. The fairness threshold (5 percentage points) was fixed
before the first run.

```bash
pip install fairlearn scikit-learn matplotlib
export ANTHROPIC_API_KEY=sk-ant-...
python -m scripts.bias_eval --label baseline
```

**Known gaps**, recorded rather than hidden: no AI-disclosure responder, no
HELP keyword handler, no automated data-retention purge, and A2P 10DLC
registration still outstanding. Each is tracked in the rules tracker and in
the risk register.

--------------------------------8<--------------------------------
