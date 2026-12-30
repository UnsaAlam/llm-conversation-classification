import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from evaluation.evaluate import compute_metrics  # noqa: E402

# 10 cases, answers worked out by hand:
# hot_lead:       3 correct, 1 predicted as wrong_number
# nurture:        2 correct, 1 predicted as hot_lead
# wrong_number:   2 correct
# not_interested: 1 case, model returned an invalid label
PAIRS = (
    [("hot_lead", "hot_lead")] * 3
    + [("hot_lead", "wrong_number")]
    + [("nurture", "nurture")] * 2
    + [("nurture", "hot_lead")]
    + [("wrong_number", "wrong_number")] * 2
    + [("not_interested", "UNKNOWN")]
)


def test_overall_accuracy():
    m = compute_metrics(PAIRS)
    assert m["total"] == 10
    assert m["correct"] == 7
    assert m["accuracy"] == pytest.approx(0.7)


def test_per_class_counts_and_rates():
    m = compute_metrics(PAIRS)["per_class"]

    assert (m["hot_lead"]["tp"], m["hot_lead"]["fp"], m["hot_lead"]["fn"]) == (3, 1, 1)
    assert m["hot_lead"]["precision"] == pytest.approx(0.75)
    assert m["hot_lead"]["recall"] == pytest.approx(0.75)
    assert m["hot_lead"]["error_rate"] == pytest.approx(0.25)

    assert (m["nurture"]["tp"], m["nurture"]["fp"], m["nurture"]["fn"]) == (2, 0, 1)
    assert m["nurture"]["precision"] == pytest.approx(1.0)
    assert m["nurture"]["recall"] == pytest.approx(2 / 3)

    assert (m["wrong_number"]["tp"], m["wrong_number"]["fp"], m["wrong_number"]["fn"]) == (2, 1, 0)
    assert m["wrong_number"]["precision"] == pytest.approx(2 / 3)
    assert m["wrong_number"]["recall"] == pytest.approx(1.0)

    assert m["not_interested"]["support"] == 1
    assert m["not_interested"]["error_rate"] == pytest.approx(1.0)


def test_invalid_prediction_counts_as_error_under_other():
    m = compute_metrics(PAIRS)
    assert m["confusion"]["not_interested"]["other"] == 1


def test_confusion_matrix_rows():
    c = compute_metrics(PAIRS)["confusion"]
    assert c["hot_lead"]["wrong_number"] == 1
    assert c["nurture"]["hot_lead"] == 1


def test_empty_input_fails_loudly():
    with pytest.raises(ValueError):
        compute_metrics([])


def test_invalid_expected_label_fails_loudly():
    with pytest.raises(ValueError):
        compute_metrics([("maybe_lead", "hot_lead")])