# DispatchPilot

AI dispatch and job scheduling for small trades businesses (HVAC, plumbing, electrical). Turns inbound service requests into triaged, scheduled, confirmed jobs — with humans approving anything the system isn't confident about.

**Design principle: LLM for language, deterministic code for logic.** Agents only interpret messy human input (triage classification, SMS reply parsing) via schema-validated structured outputs with confidence gating. Scheduling is a testable, deterministic scoring function, and anything the model is not confident about is routed to a human rather than acted on. Every state transition is validated by an explicit state machine and written to an audit log — no black boxes.

## Status

- [x] **M0 — Foundations**: data model, state machine, web intake, seed data, tests, Docker
- [x] **M1 — Triage agent + eval harness** (72 labeled cases; emergency-recall gate ≥95%)
- [x] **M2 — Scheduling engine** (deterministic skill/availability/proximity scoring; invariants property-tested)
- [x] **M3 — SMS confirmation loop** (offer → messy-reply parsing → race-guarded booking)
- [ ] **M4 — Manager dashboard + emergency alerting**
- [x] **M5 (partial) — SMS opt-out compliance** (deterministic STOP/START gate ahead of the LLM, send suppression on every customer path)
- [ ] **M5 — Deploy + pilot**

## Quickstart

```bash
# Full stack (Postgres + Redis + API)
cp .env.example .env
docker compose up --build

# Or zero-setup local dev (SQLite)
pip install . ".[dev]"
python -m scripts.seed          # creates the demo shop: Windy City Mechanical
uvicorn app.main:app --reload
```

Then:

```bash
curl -s localhost:8000/businesses          # grab the seeded business_id
curl -s -X POST localhost:8000/intake/web \
  -H 'Content-Type: application/json' \
  -d '{"business_id":"<ID>","name":"Pat Doyle","phone":"+13125559999",
       "description":"Furnace blowing cold air, 15 degrees outside"}'
```

## The full loop

```bash
curl -s localhost:8000/businesses                       # grab business_id
curl -s -X POST localhost:8000/intake/web -H 'Content-Type: application/json' \
  -d '{"business_id":"<ID>","name":"Pat","phone":"+13125559999",
       "description":"AC stopped cooling, about 85 out"}'
curl -s -X POST localhost:8000/requests/<REQ>/triage    # -> triaged (urgent, hvac)
curl -s -X POST localhost:8000/requests/<REQ>/propose   # -> proposed (3 ranked slots)
curl -s -X POST localhost:8000/requests/<REQ>/offer     # -> offered (SMS sent; console if no Twilio creds)
# customer texts back "the first one" -> Twilio hits /webhooks/twilio/sms -> confirmed + Job booked
```

Texts from numbers with no outstanding offer become fresh SMS intakes automatically.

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

## Tests

```bash
pytest -q
```

M0 tests cover the request-lifecycle state machine (valid/invalid transitions) and the intake path end-to-end. M1 tests exercise every triage routing branch (emergency, low-confidence, spam, malformed model output) against a fake LLM client, plus the eval scorer itself.

## Triage eval

`data/eval/triage_cases.jsonl` holds 72 labeled requests: 21 emergencies, 17 urgent, 26 routine, 8 spam/non-service — including ambiguous, garbled, and non-English cases where escalating to a human is the correct answer.

```bash
ANTHROPIC_API_KEY=... python -m scripts.run_eval
```

Gates (process exits nonzero on failure, so this runs in CI):
- **Emergency recall ≥ 0.95** — the metric that matters most; the prompt deliberately biases toward over-triage
- Urgency accuracy ≥ 0.80, spam detection ≥ 0.85
- `emergency_recall_incl_gate` reported separately: emergencies the classifier mislabeled but the confidence gate still caught (customer safe, classifier needs work)

## Architecture

```
intake (web/SMS/email) → triage agent → ┬→ emergency → escalation alerts
                                        └→ routine   → scheduler → SMS offer → booking
                              (low confidence at any step → human queue)
```

Request lifecycle: `received → triaged → proposed → offered → confirmed → completed`, with `escalated` as the human-in-the-loop branch at every stage. See `app/core/lifecycle.py`.

## Layout

```
app/
  core/        config, db, state machine, transition helper
  agents/      (M1+) triage, reply parsing
  api/         (M3+) Twilio webhooks
  models.py    ORM — all tables carry business_id (multi-tenant shaped)
  main.py      FastAPI app
scripts/seed.py   demo shop with 4 techs
tests/            pytest suite (runs in CI)
```
