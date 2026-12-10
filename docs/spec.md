# DispatchPilot — AI Dispatch & Job Scheduler for Trades Businesses

**Spec v1.0 | Author: Bilal | Status: Draft**

Flagship project #1 in the FacilityOps/TradeStack portfolio: an agentic dispatch system for small trades businesses (HVAC, plumbing, electrical) that turns inbound service requests into triaged, scheduled, confirmed jobs with minimal human touch.

---

## 1. Problem Statement

Small trades shops (2–15 technicians) lose revenue and customers to chaotic dispatch: requests arrive by phone, text, web form, and email; an office manager (often the owner's spouse or the owner at 9pm) manually triages urgency, guesses which tech is free and qualified, and plays phone tag to confirm. Missed calls become jobs for competitors, emergencies get scheduled behind tune-ups, and techs burn hours driving inefficient routes. Existing field-service software (ServiceTitan, Housecall Pro) is priced and designed for larger shops and still requires a human dispatcher to make every decision.

## 2. Goals

1. **Zero-touch happy path**: ≥60% of routine (non-emergency) requests go from intake to confirmed appointment with no human intervention.
2. **Emergency accuracy**: ≥95% of true emergencies ("no heat, 10°F outside," "water pouring through ceiling") correctly flagged urgent and offered same-day slots.
3. **Speed to confirmation**: Median time from request received to customer-confirmed appointment under 5 minutes (vs. hours of phone tag).
4. **Portfolio goal**: A deployed, demoable system with a public repo, architecture writeup, and a recorded end-to-end demo — interview-ready.
5. **Business goal**: One real Chicago-area shop piloting it within 60 days of MVP.

## 3. Non-Goals (v1)

- **Phone call handling (voice AI)** — highest-value channel long-term, but STT/telephony (Twilio + realtime voice) doubles complexity. v1 handles web form, SMS, and email; voice is P2.
- **Payments and invoicing** — separate project (#5, Invoice-to-Cash Pipeline). Design job records so invoice data can be exported later.
- **Route optimization across a full day (TSP-style)** — v1 does simple proximity + availability scoring, not multi-stop route solving. Premature complexity.
- **Multi-tenant SaaS billing/onboarding** — v1 is single-tenant per deployment. Architect with a `business_id` on every table so multi-tenancy is a migration, not a rewrite.
- **Parts/inventory awareness** — knowing whether the van has the right capacitor is project #14. v1 assumes techs are stocked.

## 4. Users & User Stories

**Personas**: Owner/office manager (admin), field technician, customer.

Priority order:

1. As a **customer**, I want to describe my problem in plain language and get offered appointment times immediately, so I don't wait on hold or wait for a callback.
2. As an **office manager**, I want emergencies automatically flagged and pushed to the top with an alert, so a burst pipe never sits behind a thermostat swap.
3. As an **office manager**, I want the system to propose the best tech and time slot (skill match, availability, proximity) and let me approve or override, so I stay in control without doing the math.
4. As a **technician**, I want a morning summary of my jobs with addresses, problem descriptions, and customer notes, so I start the day oriented.
5. As a **customer**, I want confirmation and reminder messages with the tech's name and arrival window, so I know who's coming and when.
6. As an **office manager**, I want requests the AI can't confidently handle routed to me with a summary and a suggested response, so nothing falls through silently.
7. As an **office manager**, I want to define business rules (service area zips, hours, emergency surcharge policy, which techs do what) in a config screen, not code.

Edge cases: request outside service area (polite decline + referral message), request outside business hours (emergency → on-call escalation; routine → next-day booking), customer replies to confirm/reschedule/cancel via SMS, duplicate requests from the same customer, gibberish/spam intake.

## 5. Requirements

### P0 — Must Have (MVP cannot ship without)

| # | Requirement | Acceptance criteria |
|---|-------------|---------------------|
| P0-1 | Multi-channel intake: web form + inbound SMS + email forwarding into one queue | Given a request on any channel, when it arrives, then a normalized `ServiceRequest` record exists within 30s with channel, contact, raw text |
| P0-2 | Triage agent: classify trade type, urgency (emergency / urgent / routine), and extract structured fields (address, symptom, equipment, access notes) | ≥95% emergency recall on a 50-case labeled eval set; low-confidence (<threshold) classifications route to human queue, never silently guessed |
| P0-3 | Scheduling engine: score candidate (tech, slot) pairs by skill match, availability, and drive-time proximity; propose top options | Given a triaged routine request, when scheduling runs, then ≥2 valid slot options are produced or the request escalates to the manager queue |
| P0-4 | Customer confirmation loop via SMS: offer slots, parse reply, book, send confirmation | Given offered slots, when customer replies "1" / "the first one" / "Tuesday works," then the correct slot is booked and both sides get confirmation; unparseable replies escalate |
| P0-5 | Manager dashboard: live request queue, urgency badges, approve/override proposed assignments, full audit trail of agent decisions | Every agent decision (classification, score, chosen slot) is visible with its reasoning — no black boxes |
| P0-6 | Emergency path: flagged emergencies trigger immediate SMS/push to manager + on-call tech, bypassing the booking flow | Emergency alert delivered within 60s of intake |
| P0-7 | Business config: service-area zips, hours, techs (skills, working hours), job-type durations | Config changes take effect on next scheduling run without redeploy |

### P1 — Nice to Have (fast follows)

- Tech mobile view (PWA): today's jobs, mark en-route/complete, add notes/photos
- Reminder messages (24h and 1h before) with reply-to-reschedule
- Reschedule/cancel handling as a first-class agent flow
- Calendar sync (Google Calendar per tech)
- Basic analytics: jobs/week, emergency ratio, zero-touch rate, median time-to-confirm
- Customer history: returning-customer recognition by phone number, past-job context injected into triage

### P2 — Future (architect for, don't build)

- Voice intake (Twilio Voice + realtime STT) — the big one
- Multi-tenant SaaS with self-serve onboarding
- Route optimization across each tech's day
- Integration hooks for the other portfolio agents (invoice pipeline, PM forecaster, parts reorder)
- QuickBooks/Jobber import for shops with existing data

## 6. System Architecture

```
                 ┌─────────────────────────────────────────┐
                 │              INTAKE LAYER               │
   Web form ──►  │  FastAPI endpoints + Twilio SMS webhook │
   SMS ───────►  │  + email ingest (forwarding → parser)   │
   Email ─────►  │  → normalize → ServiceRequest (queued)  │
                 └───────────────────┬─────────────────────┘
                                     ▼
                 ┌─────────────────────────────────────────┐
                 │             TRIAGE AGENT                │
                 │  LLM w/ structured output (JSON schema) │
                 │  • trade type  • urgency  • entities    │
                 │  • confidence → below τ = human queue   │
                 └──────────┬───────────────┬──────────────┘
                     emergency          routine/urgent
                            ▼               ▼
             ┌──────────────────┐  ┌─────────────────────────┐
             │ ESCALATION AGENT │  │   SCHEDULING ENGINE     │
             │ alert mgr +      │  │ deterministic scorer:   │
             │ on-call tech     │  │ skills ∧ availability ∧ │
             │ (SMS/push)       │  │ proximity → top-N slots │
             └──────────────────┘  └───────────┬─────────────┘
                                               ▼
                                 ┌─────────────────────────┐
                                 │  CONFIRMATION AGENT     │
                                 │ SMS slot offer → parse  │
                                 │ reply → book → confirm  │
                                 └───────────┬─────────────┘
                                             ▼
                 ┌─────────────────────────────────────────┐
                 │      DASHBOARD (manager) + AUDIT LOG    │
                 │  queue • approvals • overrides • traces │
                 └─────────────────────────────────────────┘
```

**Key design decisions**

1. **LLM for language, code for logic.** The triage and confirmation agents use the LLM only for understanding messy human input (structured-output extraction). Scheduling is a deterministic, testable scoring function — never let the LLM pick the slot. This separation is the strongest engineering signal in the repo and the right answer to the inevitable interview question "how do you keep it reliable?"
2. **Confidence gating everywhere.** Every LLM output carries a confidence self-assessment plus schema validation; anything below threshold or failing validation goes to the human queue with a drafted suggestion. Fail loud, never silent.
3. **Event-driven core.** Requests move through states (`received → triaged → proposed → offered → confirmed → completed / escalated`) via a simple state machine persisted in Postgres. Every transition is an audit-log row. This makes the demo narratable and debugging sane.
4. **Single-tenant now, multi-tenant shaped.** `business_id` foreign key on every table from day one.

## 7. Tech Stack

| Layer | Choice | Why |
|-------|--------|-----|
| Language | Python 3.12 | Your strongest language; async experience from the crawler transfers directly |
| API/backend | FastAPI + Pydantic v2 | Async, typed, structured-output validation for free |
| LLM | Anthropic API (Claude), tool use + JSON schema outputs | Structured extraction, function calling for booking actions |
| Agent orchestration | Hand-rolled state machine first; LangGraph only if genuinely needed | "I built the orchestration myself" > "I wired a framework" for CV purposes |
| DB | PostgreSQL (SQLite for local dev) | Relational fits jobs/techs/slots; you know SQL well |
| Queue/jobs | Redis + arq (or Postgres LISTEN/NOTIFY to stay lean) | Reminders, retries, delayed sends |
| SMS | Twilio (Messaging API + webhooks) | Industry standard, free trial covers the demo |
| Geo/drive time | Google Maps Distance Matrix (or OpenRouteService free tier) | Proximity scoring |
| Dashboard | React + Tailwind (Vite), or HTMX if you want to stay Python-heavy | React version doubles as frontend evidence on the CV |
| Deploy | Docker Compose → Railway/Fly.io | One-command demo deploy |
| Eval/tests | pytest + a labeled triage eval set (50–100 cases) run in CI | The eval harness is itself a portfolio artifact |

## 8. Data Model (core tables)

- `businesses` (id, name, config JSONB: hours, service_zips, emergency_policy)
- `technicians` (id, business_id, name, phone, skills[], working_hours, home_base_latlng)
- `customers` (id, business_id, name, phone, email, addresses[])
- `service_requests` (id, business_id, customer_id, channel, raw_text, status, created_at)
- `triage_results` (request_id, trade_type, urgency, extracted JSONB, confidence, model_version)
- `jobs` (id, request_id, technician_id, scheduled_start, scheduled_end, status, address, notes)
- `messages` (id, request_id, direction, channel, body, sent_at) — full conversation log
- `audit_log` (id, request_id, event, payload JSONB, actor [agent|manager], created_at)

## 9. Milestones

**M0 — Foundations (Week 1)**
Repo scaffold, Docker Compose (Postgres + Redis + API), data model + migrations, seed script with a fictional shop ("Windy City Mechanical": 4 techs, realistic skills/schedules). CI with pytest.
*Exit: `docker compose up` gives a running API with seeded data.*

**M1 — Triage Agent + Eval Harness (Weeks 2–3)**
Web-form intake endpoint, triage agent with structured outputs, confidence gating, and the labeled eval set (write 60–80 realistic requests: emergencies, routine, ambiguous, spam, out-of-area). Eval runs in CI and prints precision/recall per urgency class.
*Exit: ≥95% emergency recall on the eval set; misclassifications route to human queue.*

**M2 — Scheduling Engine (Week 4)**
Deterministic scorer over (tech, slot) pairs: skill match hard-filter, availability from working hours + booked jobs, proximity via distance API with caching. Property-based tests (a proposed slot is never double-booked, never outside hours, never skill-mismatched).
*Exit: any triaged request yields ranked valid slots or a clean escalation.*

**M3 — SMS Loop (Weeks 5–6)**
Twilio integration: outbound slot offers, inbound reply webhook, reply-parsing agent (confirm/reschedule/cancel/unclear), booking transaction, confirmations to customer + tech. Handle the ugly replies ("yeah tuesday i guess if he can come after 3").
*Exit: full happy path — form submission to confirmed SMS booking — with zero human touches, on video.*

**M4 — Dashboard + Emergency Path (Weeks 7–8)**
Manager dashboard (queue, urgency badges, approve/override, audit trail viewer), emergency alerting path, business config screen.
*Exit: the recorded demo — one routine request auto-booked end-to-end, one emergency escalated in under 60 seconds, one ambiguous request landing in the human queue with a drafted reply.*

**M5 — Polish & Pilot Prep (Weeks 9–10)**
README with the architecture diagram and a "design decisions" writeup, demo video, deploy to Fly/Railway, P1 reminders if time allows. Then the cold-walk: offer a Chicago shop a free 30-day pilot.
*Exit: public repo + live demo URL + pilot conversation started.*

## 10. Success Metrics

**Leading (demo/pilot, first 30 days)**: zero-touch booking rate (target ≥60%), emergency recall (≥95% on eval, 100% on pilot incidents), median time-to-confirmation (<5 min), escalation rate (target 15–30% — near-zero means the gate is too loose, not that the AI is perfect).
**Lagging (pilot, 60–90 days)**: missed-request rate vs. shop's baseline, office-manager hours saved per week (ask them to estimate before and after), whether the shop would pay — the only metric that matters commercially.
**Portfolio**: repo stars are noise; what counts is one recorded end-to-end demo, one architecture writeup, and one sentence in an interview: "a real business used it."

## 11. Open Questions

- **(You, before M1)** Which trade to seed the demo around? Recommendation: HVAC — clearest seasonal emergencies, richest triage vocabulary, and the most shops per zip in Chicago.
- **(You, M3)** Twilio A2P 10DLC registration for SMS takes days-to-weeks for a real number; start registration in Week 1, use test credentials meanwhile.
- **(Engineering, M2)** Distance API cost control: cache pairwise distances at zip-centroid level vs. exact addresses? Start with zip centroids.
- **(Pilot, M5)** Data handling for a real shop's customer phone numbers — draft a one-page data agreement before the pilot; even informal, it signals professionalism.
- **(Non-blocking)** Naming: "DispatchPilot" is a placeholder; check trademark/domain before publishing.

## 12. Risks

| Risk | Mitigation |
|------|-----------|
| Triage misses a real emergency | Bias the classifier toward over-triage; emergencies are cheap false positives, catastrophic false negatives. Eval set weighted accordingly. |
| SMS reply parsing hits weird human phrasing | Confidence gate + human queue; log every unparsed reply and fold into the eval set weekly. |
| Scope creep toward voice/payments/routing | Non-goals section is the contract with yourself. Parking-lot file in the repo. |
| Twilio/Maps costs | Both have free tiers ample for demo + one-shop pilot; cache aggressively. |
| Pilot shop never materializes | The recorded demo with the fictional shop still delivers 80% of the CV value. Pilot is upside, not dependency. |
