import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classification.classify import (  # noqa: E402
    flatten_conversation,
    classify_thread,
    VALID_LABELS,
    MODEL_NAME,
    PROMPT_VERSION,
    RULE_VERSION,
)

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
INDEPENDENT_NOTES = (
    "Reviewed and confirmed by owner during curation pass",
    "Corrected during spot-check",
)


def subset_filter(subset):
    # Holdout rulings are never part of regression. They exist only for final measurement.
    if subset == "independent":
        return " WHERE r.split = 'dev' AND r.notes IN (?, ?)", INDEPENDENT_NOTES
    return " WHERE r.split = 'dev'", ()


def load_cases(cur, subset):
    where, params = subset_filter(subset)

    expected_count = cur.execute(f"SELECT COUNT(*) FROM rulings r{where}", params).fetchone()[0]
    if expected_count == 0:
        raise RuntimeError(f"No rulings found for subset '{subset}'. Nothing to test.")

    rows = cur.execute(f"""
        SELECT r.id, r.thread_id, r.expected_classification,
               t.assembled_conversation, c.extracted_label, c.raw_model_output, c.rule_version_id
        FROM rulings r
        JOIN threads t ON t.stable_id = r.thread_id
        LEFT JOIN classifications c ON c.thread_id = t.id
        {where}
        ORDER BY r.id
    """, params).fetchall()

    # Source-count check: every ruling must resolve to a real thread, never silently dropped
    if len(rows) != expected_count:
        raise RuntimeError(
            f"Source count mismatch: {expected_count} rulings in subset '{subset}' "
            f"but only {len(rows)} resolved to threads. Fix the data before running regression."
        )
    return rows


def get_baseline(cur, subset):
    row = cur.execute("""
        SELECT id FROM regression_runs
        WHERE is_baseline = 1 AND subset = ? AND status = 'completed'
        ORDER BY id DESC LIMIT 1
    """, (subset,)).fetchone()
    if row is None:
        return None, {}
    results = cur.execute(
        "SELECT ruling_id, actual_label, is_match FROM regression_results WHERE run_id = ?", (row[0],)
    ).fetchall()
    return row[0], {rid: (label, match) for rid, label, match in results}


def classify_change(is_error, is_transient, is_match, baseline_entry, is_baseline_run, needs_review=False):
    if needs_review and not is_error and not is_transient:
        return "flagged_for_review"
    if is_transient:
        return "transient_failure"
    if is_error:
        return "error"
    if is_baseline_run:
        return "baseline"
    if baseline_entry is None:
        return "no_baseline"
    was_match = bool(baseline_entry[1])
    if was_match and is_match:
        return "still_correct"
    if was_match and not is_match:
        return "regression"
    if not was_match and is_match:
        return "fix"
    return "still_wrong"


def print_report(cur, run_id):
    run = cur.execute("""
        SELECT rr.mode, rr.subset, rr.is_baseline, rr.baseline_run_id, rr.model_name, rr.prompt_version,
               rr.total_cases, rr.correct, rr.regressions, rr.fixes, rr.still_wrong, rr.errors, rr.run_label,
               rv.version
        FROM regression_runs rr
        LEFT JOIN rule_versions rv ON rv.id = rr.rule_version_id
        WHERE rr.id = ?
    """, (run_id,)).fetchone()
    (mode, subset, is_baseline, baseline_run_id, model_name, prompt_version,
     total, correct, regressions, fixes, still_wrong, errors, label, rule_version) = run

    print("=" * 70)
    print(f"REGRESSION RUN #{run_id}  {label or ''}")
    print("=" * 70)
    print(f"Mode: {mode} | Subset: {subset} | Baseline run: {'this run' if is_baseline else baseline_run_id}")
    print(f"Model: {model_name} | Prompt: {prompt_version} | Rule version: {rule_version}")
    pct = (correct / total) if total else 0
    print(f"Cases: {total} | Correct: {correct} ({pct:.1%})")
    print(f"Regressions (was correct, now wrong): {regressions}")
    print(f"Fixes (was wrong, now correct): {fixes}")
    print(f"Still wrong: {still_wrong}")
    print(f"Errors (invalid output or API failure): {errors}")

    for change_type, title in [
        ("regression", "REGRESSIONS"),
        ("error", "ERRORS"),
        ("transient_failure", "TRANSIENT API FAILURES (not counted as pass/fail)"),
        ("flagged_for_review", "FLAGGED FOR HUMAN REVIEW (low confidence, not counted as pass/fail)"),
        ("fix", "FIXES"),
        ("still_wrong", "STILL WRONG"),
    ]:
        rows = cur.execute("""
            SELECT thread_stable_id, expected_label, baseline_label, actual_label,
                   difference, input_conversation, raw_model_output
            FROM regression_results WHERE run_id = ? AND change_type = ?
        """, (run_id, change_type)).fetchall()
        if not rows:
            continue
        print()
        print(f"--- {title} ({len(rows)}) ---")
        for thread, expected, baseline, actual, diff, conv, raw in rows:
            print(f"thread={thread}")
            print(f"  expected={expected} | baseline={baseline} | actual={actual}")
            print(f"  difference: {diff}")
            if change_type in ("regression", "error"):
                print(f"  input: {(conv or '')[:300]}")
                print(f"  model output: {(raw or '')[:200]}")

        if is_baseline:
            rows = cur.execute("""
                SELECT thread_stable_id, expected_label, actual_label, difference
                FROM regression_results WHERE run_id = ? AND is_match = 0
            """, (run_id,)).fetchall()
            if rows:
                print()
                print(f"--- KNOWN MISMATCHES IN BASELINE ({len(rows)}) ---")
                for thread, expected, actual, diff in rows:
                    print(f"thread={thread}")
                    print(f"  expected={expected} | actual={actual}")
                    print(f"  difference: {diff}")

        print()
        if is_baseline:
            print("RESULT: BASELINE RECORDED")
            return True
    
    transient = cur.execute(
        "SELECT COUNT(*) FROM regression_results WHERE run_id = ? AND change_type = 'transient_failure'", (run_id,)
    ).fetchone()[0]
    if transient:
        print(f"NOTE: {transient} case(s) hit a transient API outage (503) and were not scored. "
              f"Re-run to get a complete result before trusting this pass/fail.")
    if regressions > 0 or errors > 0:
        print("RESULT: FAIL - historical rulings were affected. Do not deploy this change.")
        return False
    if transient:
        print("RESULT: INCOMPLETE - re-run needed to cover the transient-failure cases.")
        return False
    print("RESULT: PASS - no historical ruling regressed.")
    return True


def main():
    parser = argparse.ArgumentParser(description="Run classification regression against the rulings corpus.")
    parser.add_argument("--mode", choices=["stored", "live"], required=True,
                        help="stored: score existing classifications (no API calls). live: re-classify with current code.")
    parser.add_argument("--subset", choices=["independent", "all"], default="independent")
    parser.add_argument("--set-baseline", action="store_true", help="Record this run as the new baseline.")
    parser.add_argument("--label", default="", help="Short description of the change being tested.")
    args = parser.parse_args()

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()

    rule_row = cur.execute("SELECT id FROM rule_versions WHERE version = ?", (RULE_VERSION,)).fetchone()
    if rule_row is None:
        raise RuntimeError(f"Rule version '{RULE_VERSION}' not found in rule_versions.")
    current_rule_id = rule_row[0]

    cases = load_cases(cur, args.subset)

    if args.set_baseline:
        baseline_run_id, baseline = None, {}
    else:
        baseline_run_id, baseline = get_baseline(cur, args.subset)
        if baseline_run_id is None:
            print("WARNING: no baseline exists for this subset. Every case will be tagged 'no_baseline'.")
            print("Create one first: python src/regression/run_regression.py --mode stored --set-baseline")

    cur.execute("""
        INSERT INTO regression_runs
        (run_label, mode, subset, is_baseline, baseline_run_id, rule_version_id, model_name, prompt_version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (args.label, args.mode, args.subset, 1 if args.set_baseline else 0,
          baseline_run_id, current_rule_id, MODEL_NAME, PROMPT_VERSION))
    run_id = cur.lastrowid
    conn.commit()

    counts = {"correct": 0, "regressions": 0, "fixes": 0, "still_wrong": 0, "errors": 0}

    try:
        for i, (ruling_id, stable_id, expected, conv_json, stored_label, stored_raw, stored_rv) in enumerate(cases, 1):
            events = json.loads(conv_json) if conv_json else []
            text = flatten_conversation(events)

            if args.mode == "stored":
                rule_version_used = stored_rv
                if stored_label is None:
                    actual, raw, is_valid, err = None, None, 0, "No stored classification for this thread"
                else:
                    actual, raw = stored_label, stored_raw
                    is_valid = 1 if stored_label in VALID_LABELS else 0
                    err = None if is_valid else f"Stored label invalid: {stored_label}"
            else:
                rule_version_used = current_rule_id
                needs_review = False
                api_exhausted = False
                if not text.strip():
                    actual, raw, is_valid, err = None, None, 0, "Empty conversation, refused to classify"
                else:
                    result = classify_thread(text)
                    actual = result["extracted_label"]
                    raw = result["raw_output"]
                    is_valid = result["is_valid"]
                    err = result["validation_errors"]
                    needs_review = result.get("needs_review", False)
                    api_exhausted = result.get("api_exhausted", False)
                if i % 10 == 0:
                    print(f"  Re-classified {i}/{len(cases)}...")

                        # If the API never returned any output at all after real retries, this is always an
            # infrastructure failure, regardless of the specific error wording (503, 504, timeout, etc).
            # A genuine classification error always has some raw model output, even if malformed.
            is_transient = api_exhausted or (actual is None and raw is None and args.mode == "live")
            is_error = not is_valid
            is_match = 1 if (is_valid and actual == expected) else 0
            baseline_entry = baseline.get(ruling_id)
            baseline_label = baseline_entry[0] if baseline_entry else None
            change_type = classify_change(is_error, is_transient, is_match, baseline_entry, args.set_baseline, needs_review)

            if is_error:
                difference = f"ERROR: {err}"
            elif is_match:
                difference = None
            else:
                difference = f"expected {expected}, got {actual}"
                if baseline_label is not None:
                    difference += f" (baseline had {baseline_label})"
            cur.execute("""
                INSERT INTO regression_results
                (run_id, ruling_id, thread_stable_id, input_conversation, expected_label, actual_label,
                 baseline_label, rule_version_id, raw_model_output, is_match, change_type, difference)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (run_id, ruling_id, stable_id, text, expected, actual, baseline_label,
                  rule_version_used, raw, is_match, change_type, difference))
            if change_type not in ("transient_failure", "flagged_for_review"):
                counts["correct"] += is_match
            if change_type == "regression":
                counts["regressions"] += 1
            elif change_type == "fix":
                counts["fixes"] += 1
            elif change_type == "error":
                counts["errors"] += 1
            elif change_type == "still_wrong":
                counts["still_wrong"] += 1
            if i % 10 == 0:
                conn.commit()

        cur.execute("""
            UPDATE regression_runs
            SET total_cases = ?, correct = ?, regressions = ?, fixes = ?, still_wrong = ?, errors = ?,
                status = 'completed', completed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (len(cases), counts["correct"], counts["regressions"], counts["fixes"],
              counts["still_wrong"], counts["errors"], run_id))
        conn.commit()

    except Exception:
        cur.execute("UPDATE regression_runs SET status = 'failed', completed_at = CURRENT_TIMESTAMP WHERE id = ?", (run_id,))
        conn.commit()
        conn.close()
        raise

    passed = print_report(cur, run_id)
    conn.close()
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()