# LLM Conversation Classification Pipeline

LLM Conversation Classification and Follow-Up Automation is a bilingual (English/Spanish) AI lead classification pipeline processing SMS, calls, transcripts, and voicemails. Implemented contact resolution, deduplicated conversation threads, LLM-based lead scoring, confidence validation, and Streamlit human review. Automated follow-up creation with approval workflows, opt-out compliance, do-not-call checks, quiet hours, and duplicate-send prevention. Added rule versioning, drift detection, and JSON logging. Achieved 100% accuracy on a 50-case blind holdout, passed 229 automated tests, and verified scalability across 28,000 contacts and 500,000 messages.

## Tech Stack

| Area | Tools |
|---|---|
| Language | Python |
| AI | Google Gemini API |
| Review interface | Streamlit |
| Data | SQLite, pandas, PyYAML rules |
| Integrations | Quo, Monday.com |
| Testing and deployment | pytest, Vercel |

## What it does

1. Ingests contact and conversation data from a messaging source (Quo) and syncs lead status to a CRM (Monday.com)
2. Assembles raw messages/calls/transcripts/voicemails into ordered, deduplicated conversation threads per contact
3. Classifies each thread into one of four categories: `hot_lead`, `nurture`, `not_interested`, `wrong_number`
4. Validates every model output against a strict schema; anything invalid or low-confidence is routed to human review, never passed downstream silently
5. Drives follow-up messages through an eligibility and suppression engine (opt-out, DNC, quiet hours, approval gating, idempotency)
6. Monitors itself: drift detection against a baseline, structured logging, a QC review interface

## Architecture

```mermaid
flowchart LR
  Q[Quo: SMS, calls, voicemail] --> I[Ingestion] --> DB[(SQLite)]
  DB --> A[Thread assembly] --> C[LLM classification] --> V{Valid and confident?}
  V -->|no| H[QC review]
  V -->|yes| F[Follow-up engine: approval and suppression] --> M[Monday.com]
  DB --> D[Drift monitoring]
```

## Access

The QC review screen needs a sign-in. Set `APP_USERS=name:password,name2:password2` in the environment. If it is empty, nobody can sign in.

## Requirements

- Python 3.9+
- A Gemini API key 
- A Monday.com API key and board 

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python src/database/init_db.py
```

This creates `data/pipeline.db` with the full schema.

## Running the test suite

```bash
pytest -v
```

229 tests across unit, integration, regression, and failure-injection suites. All should pass with no external services running,the Quo and Monday.com clients are tested against local mock servers.

## Running each component

### Generate sample data (for local development/testing only)

```bash
python src/ingestion/scale_sample_data.py
```

### Ingest from Quo (mock or real, depending on `.env`)

```bash
python src/ingestion/ingest_from_quo.py
```

### Resolve phone entities (missing/malformed/shared detection)

```bash
python src/ingestion/resolve_phone_entities.py
```

### Run classification

```bash
python src/classification/classify_pending.py
```

### Sync classifications to the CRM

```bash
python -c "
from follow_up.crm_sync import sync_classification_to_crm
# see src/follow_up/crm_sync.py for usage
"
```

### Run the follow-up engine

The follow-up engine (`src/follow_up/follow_up_engine.py`) is called per-contact after
classification. It is not a standalone script, it's invoked as part of the classification
pipeline via `process_classified_contact()`.

### Run drift detection

```bash
python -c "
import sqlite3
from monitoring.drift_detection import run_drift_check
from monitoring.alerts import raise_alert

conn = sqlite3.connect('data/pipeline.db')
report = run_drift_check(conn, raise_alert_fn=raise_alert, save=True)
print('Drifted:', report.drifted, report.reasons)
"
```

Run this on a schedule (daily, via cron) in production. The first run establishes a baseline; every run after that compares against it.

### View logs

```bash
tail -f logs/pipeline.jsonl
```

Structured JSON lines — one event per line, with timestamps and elapsed time for timed stages.

## QC review interface

```bash
streamlit run src/qc/qc_app.py -- --db data/pipeline.db
```

Opens at `http://localhost:8501`.

**How to use it:**

1. Enter your name or ID in the **Reviewer ID** field in the sidebar.
2. Each card shows one flagged classification: the contact's full conversation, the model's
   label, its confidence, and its reasoning.
3. A case appears here only if the model's output failed validation, or the model routed
   itself to review because it was not confident.
4. Select the correct label from the dropdown (defaults to the model's choice). If you
   disagree, optionally explain why in the reason field.
5. Click **Submit review**. The case clears from the queue immediately.

**Sidebar stats:**
- **Pending review** — cases waiting for a human decision
- **Reviewed total** — how many cases have been reviewed so far
- **Agreement rate** — the fraction of reviewed cases where the human agreed with the
  model. This number feeds directly into drift detection: if it drops, that's a signal the
  model's judgment is diverging from a person's.

## Project structure

```
src/
  database/           schema and initializer
  mock_services/       mock Quo and Monday.com servers (FastAPI)
  api_clients/          Quo and Monday.com clients (retries, rate limits, write gates)
  ingestion/             Quo -> SQLite ingestion, phone entity resolution
  classification/        the classification pipeline, prompt assembly, output validation
  evaluation/             accuracy measurement, regression suite
  follow_up/               eligibility, suppression, cadence, CRM sync
  monitoring/            alerts, drift detection, structured logging
  qc/                         QC review data layer and Streamlit interface
tests/
  unit/                     fast, isolated tests — most of the suite
  integration/              tests against the mock Quo/Monday.com servers
  failure/                   fault-injection tests (timeouts, bad data, rate limits)
  regression/           the rulings-corpus regression gate
data/
  pipeline.db             the SQLite database (gitignored — generate locally)
logs/
  pipeline.jsonl            structured operational log (gitignored)
```
