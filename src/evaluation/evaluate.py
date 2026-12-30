import argparse
import json
import sqlite3
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from assembly.conversation_format import flatten_conversation  # noqa: E402
from classification.classify import classify_thread, MODEL_NAME, PROMPT_VERSION, RULE_VERSION  # noqa: E402

DB_PATH = Path(__file__).resolve().parents[2] / "data" / "pipeline.db"
LABELS = ["hot_lead", "nurture", "not_interested", "wrong_number"]
OTHER = "other"
INDEPENDENT_NOTES = (
    "Reviewed and confirmed by owner during curation pass",
    "Corrected during spot-check",
)

METHODOLOGY = (
    "Exact match between the curated ruling (expected) and the model's stored extracted_label "
    "(predicted), joined on thread. Class error rate = share of that class's true cases the model "
    "got wrong (1 - recall). Predictions outside the four valid labels count as errors under 'other'. "
    "Macro averages are the unweighted mean over classes with at least one true case."
)


def compute_metrics(pairs, labels=LABELS):
    """Pure function. pairs is a list of (expected, predicted). Returns all metrics as a dict."""
    if not pairs:
        raise ValueError("No cases to evaluate. Refusing to report metrics on an empty set.")

    columns = labels + [OTHER]
    confusion = {e: {p: 0 for p in columns} for e in labels}
    for expected, predicted in pairs:
        if expected not in labels:
            raise ValueError(f"Expected label '{expected}' is not a valid class")
        confusion[expected][predicted if predicted in labels else OTHER] += 1

    total = len(pairs)
    correct = sum(confusion[label][label] for label in labels)

    per_class = {}
    for label in labels:
        tp = confusion[label][label]
        fn = sum(confusion[label].values()) - tp
        fp = sum(confusion[e][label] for e in labels) - tp
        support = tp + fn
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / support if support else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
        per_class[label] = {
            "support": support, "tp": tp, "fp": fp, "fn": fn,
            "precision": precision, "recall": recall, "f1": f1,
            "error_rate": (fn / support) if support else 0.0,
        }

    scored = [label for label in labels if per_class[label]["support"] > 0]
    macro = {
        key: sum(per_class[label][key] for label in scored) / len(scored)
        for key in ("precision", "recall", "f1")
    }

    return {
        "total": total,
        "correct": correct,
        "accuracy": correct / total,
        "per_class": per_class,
        "macro": macro,
        "confusion": confusion,
        "columns": columns,
    }


def print_metrics(title, metrics, mismatches):
    print("=" * 78)
    print(title)
    print("=" * 78)
    print(f"Dataset size: {metrics['total']}")
    print(f"Overall accuracy: {metrics['accuracy']:.1%} ({metrics['correct']}/{metrics['total']})")
    print(f"Macro precision: {metrics['macro']['precision']:.1%} | "
          f"Macro recall: {metrics['macro']['recall']:.1%} | Macro F1: {metrics['macro']['f1']:.1%}")
    print()
    print(f"{'Class':<16}{'Support':>8}{'TP':>6}{'FP':>6}{'FN':>6}"
          f"{'Precision':>11}{'Recall':>9}{'F1':>8}{'ErrRate':>9}")
    print("-" * 78)
    for label, m in metrics["per_class"].items():
        print(f"{label:<16}{m['support']:>8}{m['tp']:>6}{m['fp']:>6}{m['fn']:>6}"
              f"{m['precision']:>11.1%}{m['recall']:>9.1%}{m['f1']:>8.1%}{m['error_rate']:>9.1%}")

    print()
    print("Confusion matrix (rows = expected, columns = predicted)")
    header = "".join(f"{c[:12]:>14}" for c in metrics["columns"])
    print(f"{'':<16}{header}")
    for expected, row in metrics["confusion"].items():
        cells = "".join(f"{row[c]:>14}" for c in metrics["columns"])
        print(f"{expected:<16}{cells}")

    print()
    print(f"Mismatches: {len(mismatches)}")
    for thread_id, expected, predicted in mismatches:
        print(f"  thread={thread_id} | expected={expected} | predicted={predicted}")
    print()


def load_dev_rows(cur, independent_only):
    where = "WHERE r.split = 'dev'"
    params = ()
    if independent_only:
        where += " AND r.notes IN (?, ?)"
        params = INDEPENDENT_NOTES

    expected_count = cur.execute(f"SELECT COUNT(*) FROM rulings r {where}", params).fetchone()[0]
    rows = cur.execute(f"""
        SELECT r.thread_id, r.expected_classification, c.extracted_label,
               c.model_name, c.prompt_version, rv.version
        FROM rulings r
        JOIN threads t ON t.stable_id = r.thread_id
        JOIN classifications c ON c.thread_id = t.id
        LEFT JOIN rule_versions rv ON rv.id = c.rule_version_id
        {where}
    """, params).fetchall()

    # Source-count check: every ruling in the subset must have a classification to score against
    if len(rows) != expected_count:
        raise RuntimeError(
            f"Source count mismatch: {expected_count} rulings in subset but only {len(rows)} "
            f"have a classification. Evaluation would silently skip cases."
        )
    return rows


def load_holdout_rows(cur):
    rows = cur.execute("""
        SELECT r.thread_id, r.expected_classification, t.assembled_conversation
        FROM rulings r
        JOIN threads t ON t.stable_id = r.thread_id
        WHERE r.split = 'holdout'
    """).fetchall()
    if not rows:
        raise RuntimeError("No holdout rulings found.")
    return rows


def run_holdout_evaluation(cur, label=""):
    import json
    rows = load_holdout_rows(cur)
    pairs, mismatches = [], []

    case_rows = []
    print(f"Classifying {len(rows)} holdout cases live (this calls the API, no rule or prompt change)...")
    for i, (thread_id, expected, conv_json) in enumerate(rows, 1):
        events = json.loads(conv_json)
        text = flatten_conversation(events)
        result = classify_thread(text)
        predicted = result["extracted_label"] if result["is_valid"] else "UNKNOWN"
        pairs.append((expected, predicted))
        case_rows.append((thread_id, expected, predicted, result["raw_output"]))
        if predicted != expected:
            mismatches.append((thread_id, expected, predicted))
        if i % 10 == 0:
            print(f"  {i}/{len(rows)}...")

    metrics = compute_metrics(pairs)
    print_metrics(f"HOLDOUT SET ({MODEL_NAME}, prompt {PROMPT_VERSION})", metrics, mismatches)
    run_id = save_run(cur, "holdout", label, metrics, (MODEL_NAME, PROMPT_VERSION, RULE_VERSION), case_rows=case_rows)
    return run_id, metrics


def run_dev_live_evaluation(cur, subset="dev_independent", label=""):
    independent_only = subset == "dev_independent"
    rows = load_dev_rows(cur, independent_only=independent_only)

    pairs, mismatches, case_rows, flagged, infra_failures = [], [], [], [], []
    print(f"Re-classifying {len(rows)} dev cases live with the current model/prompt/rule version...")
    for i, (thread_id, expected, _stored_label, _model, _prompt, _rule_version) in enumerate(rows, 1):
        conv_json = cur.execute(
            "SELECT t.assembled_conversation FROM threads t WHERE t.stable_id = ?", (thread_id,)
        ).fetchone()[0]
        events = json.loads(conv_json)
        text = flatten_conversation(events)
        result = classify_thread(text)
        predicted = result["extracted_label"] if result["is_valid"] else "UNKNOWN"
        needs_review = result.get("needs_review", False)
        # Same infrastructure-failure signature used in the regression runner: if the API never
        # returned any output at all, this is an outage, not a real classification error.
        api_exhausted = result.get("raw_output") is None

        if api_exhausted:
            infra_failures.append((thread_id, expected, result.get("validation_errors")))
        elif needs_review:
            flagged.append((thread_id, expected, predicted))
        else:
            pairs.append((expected, predicted))
            if predicted != expected:
                mismatches.append((thread_id, expected, predicted))
        case_rows.append((thread_id, expected, predicted, result["raw_output"]))
        if i % 10 == 0:
            print(f"  {i}/{len(rows)}...")

    metrics = compute_metrics(pairs) if pairs else None
    title = f"DEV LIVE RE-EVALUATION ({MODEL_NAME}, prompt {PROMPT_VERSION}) — {len(flagged)} flagged for review, excluded from metrics below"
    if metrics:
        print_metrics(title, metrics, mismatches)
    else:
        print(title)
        print("All cases were flagged for review, no scoreable cases.")

    if flagged:
        print(f"\nFLAGGED FOR REVIEW ({len(flagged)}), not counted in metrics above:")
        for tid, exp, pred in flagged:
            print(f"  thread={tid} | expected={exp} | predicted={pred}")

    if infra_failures:
        print(f"\nINFRASTRUCTURE FAILURES ({len(infra_failures)}), API never responded, not counted in metrics above:")
        for tid, exp, err in infra_failures:
            print(f"  thread={tid} | expected={exp} | error={err}")
        print("These cases were not scored. Re-run to get a complete result before trusting this as final.")

    run_id = None
    if metrics:
        run_id = save_run(cur, subset, label, metrics, (MODEL_NAME, PROMPT_VERSION, RULE_VERSION), case_rows=case_rows)
        print(f"\nSaved evaluation run #{run_id}")
        print(f"Scoreable accuracy: {metrics['accuracy']:.1%} ({metrics['correct']}/{metrics['total']} scored cases)")
        print(f"Total dev cases: {len(rows)} = {metrics['total']} scored + {len(flagged)} flagged for review + {len(infra_failures)} infrastructure failures")
        
    return run_id, metrics, flagged


def describe_versions(rows):
    versions = {(r[3], r[4], r[5]) for r in rows}
    if len(versions) == 1:
        return versions.pop()
    print(f"WARNING: cases come from {len(versions)} different model/prompt/rule combinations: {versions}")
    return ("mixed", "mixed", "mixed")


def save_run(cur, subset, label, metrics, versions, case_rows=None):
    model_name, prompt_version, rule_version = versions
    cur.execute("""
        INSERT INTO evaluation_runs
        (run_label, subset, model_name, prompt_version, rule_version, dataset_size, correct, accuracy,
         macro_precision, macro_recall, macro_f1, per_class_metrics, confusion_matrix, methodology)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        label, subset, model_name, prompt_version, rule_version,
        metrics["total"], metrics["correct"], metrics["accuracy"],
        metrics["macro"]["precision"], metrics["macro"]["recall"], metrics["macro"]["f1"],
        json.dumps(metrics["per_class"]), json.dumps(metrics["confusion"]), METHODOLOGY,
    ))
    run_id = cur.lastrowid

    if case_rows:
        cur.executemany("""
            INSERT INTO evaluation_case_results
            (run_id, thread_stable_id, expected_label, predicted_label, is_match, raw_model_output)
            VALUES (?, ?, ?, ?, ?, ?)
        """, [(run_id, tid, exp, pred, 1 if exp == pred else 0, raw) for tid, exp, pred, raw in case_rows])

    return run_id


def evaluate(label=""):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    independent_rows = load_dev_rows(cur, independent_only=True)
    full_rows = load_dev_rows(cur, independent_only=False)

    print("=" * 78)
    print("METHODOLOGY")
    print("=" * 78)
    print(METHODOLOGY)
    print()
    print(f"Full dev corpus: {len(full_rows)} cases, of which {len(full_rows) - len(independent_rows)} were")
    print("auto-accepted from the model's own prediction. That part is circular and inflates accuracy.")
    print("The independently reviewed subset is the trustworthy number.")
    print()

    saved = []
    for subset, title, rows in [
        ("dev_independent", "DEV, INDEPENDENTLY REVIEWED (trustworthy accuracy)", independent_rows),
        ("dev_full", "DEV, FULL CORPUS (includes circular auto-accepted cases, reference only)", full_rows),
    ]:
        pairs = [(r[1], r[2]) for r in rows]
        mismatches = [(r[0], r[1], r[2]) for r in rows if r[1] != r[2]]
        metrics = compute_metrics(pairs)
        print_metrics(title, metrics, mismatches)
        case_rows = [(r[0], r[1], r[2], None) for r in rows]
        run_id = save_run(cur, subset, label, metrics, describe_versions(rows), case_rows=case_rows)
        saved.append((subset, run_id))

    conn.commit()
    conn.close()
    for subset, run_id in saved:
        print(f"Saved evaluation run #{run_id} ({subset})")



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate classifications against rulings.")
    parser.add_argument("--label", default="", help="Short description of what is being evaluated.")
    parser.add_argument("--holdout", action="store_true", help="Score the holdout set live instead of dev.")
    parser.add_argument("--dev-live", action="store_true",
                        help="Re-classify dev cases live with the current rule version instead of reading stored classifications.")
    args = parser.parse_args()

    if args.holdout or args.dev_live:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        if args.holdout:
            run_holdout_evaluation(cur, label=args.label)
        else:
            run_dev_live_evaluation(cur, label=args.label)
        conn.commit()
        conn.close()
    else:
        evaluate(label=args.label)
