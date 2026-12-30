-- CONTACTS
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT UNIQUE NOT NULL,
    phone_number TEXT,
    email TEXT,
    full_name TEXT,
    language TEXT DEFAULT 'en',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- MESSAGES (inbound SMS)
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT UNIQUE NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    direction TEXT CHECK(direction IN ('inbound', 'outbound')) NOT NULL,
    body TEXT,
    language TEXT DEFAULT 'en',
    is_noisy INTEGER DEFAULT 0,
    received_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- CALLS
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT UNIQUE NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    direction TEXT CHECK(direction IN ('inbound', 'outbound')) NOT NULL,
    duration_seconds INTEGER,
    status TEXT,
    called_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- CALL SUMMARIES
CREATE TABLE IF NOT EXISTS call_summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id INTEGER NOT NULL REFERENCES calls(id),
    summary_text TEXT,
    generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- TRANSCRIPTS
CREATE TABLE IF NOT EXISTS transcripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id INTEGER NOT NULL REFERENCES calls(id),
    raw_text TEXT,
    is_noisy INTEGER DEFAULT 0,
    language TEXT DEFAULT 'en',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- VOICEMAILS
CREATE TABLE IF NOT EXISTS voicemails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT UNIQUE NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    call_id INTEGER REFERENCES calls(id),
    transcript_text TEXT,
    duration_seconds INTEGER,
    is_noisy INTEGER DEFAULT 0,
    language TEXT DEFAULT 'en',
    received_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- RULE VERSIONS
CREATE TABLE IF NOT EXISTS rule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT UNIQUE NOT NULL,
    description TEXT,
    rules_yaml TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- RULINGS (owner labeled ground truth)
-- split = 'dev': used for evaluation, regression, and error analysis
-- split = 'holdout': labeled blind, never used for tuning, only for final measurement
CREATE TABLE IF NOT EXISTS rulings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER REFERENCES contacts(id),
    thread_id TEXT,
    expected_classification TEXT NOT NULL,
    notes TEXT,
    rule_version_id INTEGER REFERENCES rule_versions(id),
    split TEXT NOT NULL DEFAULT 'dev',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- ASSEMBLED THREADS (contact-level conversation)
CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT UNIQUE NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    assembled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    message_count INTEGER DEFAULT 0,
    has_transcript INTEGER DEFAULT 0,
    has_voicemail INTEGER DEFAULT 0,
    language TEXT DEFAULT 'en',
    is_multilingual INTEGER DEFAULT 0,
    assembly_warnings TEXT,
    assembled_conversation TEXT
);

-- CLASSIFICATIONS
CREATE TABLE IF NOT EXISTS classifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    rule_version_id INTEGER NOT NULL REFERENCES rule_versions(id),
    model_name TEXT,
    prompt_version TEXT,
    raw_model_output TEXT NOT NULL,
    extracted_label TEXT NOT NULL,
    confidence TEXT,
    reasoning TEXT,
    is_valid INTEGER DEFAULT 1,
    validation_errors TEXT,
    routed_to_review INTEGER DEFAULT 0,
    classified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- HUMAN REVIEW / QC
CREATE TABLE IF NOT EXISTS human_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    classification_id INTEGER NOT NULL REFERENCES classifications(id),
    reviewer_id TEXT,
    human_decision TEXT,
    agreed_with_model INTEGER,
    disagreement_reason TEXT,
    reviewed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- CRM ROWS (Monday.com mirror)
CREATE TABLE IF NOT EXISTS crm_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    monday_item_id TEXT UNIQUE,
    pipeline_stage TEXT,
    lead_status TEXT,
    last_classification_id INTEGER REFERENCES classifications(id),
    last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- CRM WRITE LOG (per-write undo logging)
CREATE TABLE IF NOT EXISTS crm_write_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crm_row_id INTEGER REFERENCES crm_rows(id),
    field_name TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    write_gate_passed INTEGER DEFAULT 1,
    written_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    undone INTEGER DEFAULT 0,
    undone_at TIMESTAMP
);

-- FOLLOW-UPS
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    crm_row_id INTEGER REFERENCES crm_rows(id),
    lead_status TEXT,
    eligibility_met INTEGER DEFAULT 0,
    eligibility_reasons TEXT,
    cadence_day INTEGER,
    template_id TEXT,
    approval_status TEXT CHECK(approval_status IN ('pending', 'approved', 'rejected')) DEFAULT 'pending',
    approved_by TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- OUTBOUND LOG (every SMS send attempt)
CREATE TABLE IF NOT EXISTS outbound_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    followup_id INTEGER REFERENCES followups(id),
    phone_number TEXT NOT NULL,
    template_id TEXT NOT NULL,
    message_body TEXT NOT NULL,
    trigger_reason TEXT,
    suppressed INTEGER DEFAULT 0,
    suppression_reason TEXT,
    sent INTEGER DEFAULT 0,
    send_status TEXT,
    idempotency_key TEXT UNIQUE NOT NULL,
    attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- SUPPRESSION LIST
CREATE TABLE IF NOT EXISTS suppression_list (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER REFERENCES contacts(id),
    phone_number TEXT,
    reason TEXT CHECK(reason IN ('opt_out', 'dnc', 'invalid_number', 'active_conversation')) NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- DRIFT MONITORING
CREATE TABLE IF NOT EXISTS drift_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date DATE NOT NULL,
    total_classified INTEGER,
    disagreement_count INTEGER,
    disagreement_rate REAL,
    unknown_rate REAL,
    label_distribution TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- INGESTION LOG
CREATE TABLE IF NOT EXISTS ingestion_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    expected_count INTEGER,
    actual_count INTEGER,
    status TEXT CHECK(status IN ('ok', 'partial', 'failed')) NOT NULL,
    notes TEXT,
    ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- REGRESSION RUNS
CREATE TABLE IF NOT EXISTS regression_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_label TEXT,
    mode TEXT CHECK(mode IN ('stored', 'live')) NOT NULL,
    subset TEXT CHECK(subset IN ('independent', 'all')) NOT NULL,
    is_baseline INTEGER DEFAULT 0,
    baseline_run_id INTEGER REFERENCES regression_runs(id),
    rule_version_id INTEGER REFERENCES rule_versions(id),
    model_name TEXT,
    prompt_version TEXT,
    total_cases INTEGER DEFAULT 0,
    correct INTEGER DEFAULT 0,
    regressions INTEGER DEFAULT 0,
    fixes INTEGER DEFAULT 0,
    still_wrong INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    status TEXT CHECK(status IN ('running', 'completed', 'failed')) DEFAULT 'running',
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP
);

-- REGRESSION RESULTS (one row per ruling per run)
CREATE TABLE IF NOT EXISTS regression_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES regression_runs(id),
    ruling_id INTEGER NOT NULL REFERENCES rulings(id),
    thread_stable_id TEXT NOT NULL,
    input_conversation TEXT,
    expected_label TEXT NOT NULL,
    actual_label TEXT,
    baseline_label TEXT,
    rule_version_id INTEGER REFERENCES rule_versions(id),
    raw_model_output TEXT,
    is_match INTEGER NOT NULL,
    change_type TEXT CHECK(change_type IN ('baseline', 'still_correct', 'still_wrong', 'regression', 'fix', 'no_baseline', 'error', 'transient_failure', 'flagged_for_review')) NOT NULL,
    difference TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- THREAD DEDUP RECORDS (ingestion duplicates removed during assembly)
CREATE TABLE IF NOT EXISTS thread_dedup_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_stable_id TEXT NOT NULL,
    record_type TEXT CHECK(record_type IN ('message', 'call', 'transcript', 'voicemail')) NOT NULL,
    kept_stable_id TEXT,
    dropped_stable_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- EVALUATION RUNS (stored metrics, so baseline and final results can be compared)
CREATE TABLE IF NOT EXISTS evaluation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_label TEXT,
    subset TEXT CHECK(subset IN ('dev_independent', 'dev_full', 'holdout')) NOT NULL,
    model_name TEXT,
    prompt_version TEXT,
    rule_version TEXT,
    dataset_size INTEGER NOT NULL,
    correct INTEGER NOT NULL,
    accuracy REAL NOT NULL,
    macro_precision REAL,
    macro_recall REAL,
    macro_f1 REAL,
    per_class_metrics TEXT NOT NULL,
    confusion_matrix TEXT NOT NULL,
    methodology TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- EVALUATION CASE RESULTS (one row per case per evaluation run, so any prediction can be traced back)
CREATE TABLE IF NOT EXISTS evaluation_case_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES evaluation_runs(id),
    thread_stable_id TEXT NOT NULL,
    expected_label TEXT NOT NULL,
    predicted_label TEXT,
    is_match INTEGER NOT NULL,
    raw_model_output TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- RULE CHANGE LOG (what changed between rule versions, and why)
CREATE TABLE IF NOT EXISTS rule_change_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_version_id INTEGER NOT NULL REFERENCES rule_versions(id),
    previous_version_id INTEGER REFERENCES rule_versions(id),
    change_summary TEXT NOT NULL,
    diff TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- INTEGRITY CONSTRAINTS
CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_thread_classification ON classifications(thread_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_ruling_thread ON rulings(thread_id);

-- PERFORMANCE INDEXES (per-contact and per-call lookups used by assembly, evaluation, and regression)
CREATE INDEX IF NOT EXISTS idx_messages_contact_time ON messages(contact_id, received_at);
CREATE INDEX IF NOT EXISTS idx_calls_contact_time ON calls(contact_id, called_at);
CREATE INDEX IF NOT EXISTS idx_transcripts_call ON transcripts(call_id);
CREATE INDEX IF NOT EXISTS idx_call_summaries_call ON call_summaries(call_id);
CREATE INDEX IF NOT EXISTS idx_voicemails_contact ON voicemails(contact_id);
CREATE INDEX IF NOT EXISTS idx_voicemails_call ON voicemails(call_id);
CREATE INDEX IF NOT EXISTS idx_dedup_thread ON thread_dedup_records(thread_stable_id);
CREATE INDEX IF NOT EXISTS idx_regression_results_run ON regression_results(run_id);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    severity TEXT CHECK(severity IN ('info', 'warning', 'critical')) NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT,
    acknowledged INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_transcripts_call ON transcripts(call_id);
CREATE INDEX IF NOT EXISTS idx_call_summaries_call ON call_summaries(call_id);


CREATE TABLE IF NOT EXISTS contact_phone_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts(id),
    stable_id TEXT NOT NULL,
    phone_number TEXT,
    status TEXT NOT NULL
        CHECK(status IN ('ok', 'missing', 'malformed', 'shared_primary', 'shared_duplicate')),
    shared_group_phone TEXT,
    notes TEXT,
    resolved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(contact_id)
);