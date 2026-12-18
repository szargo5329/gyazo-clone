"""The committed images, the generator and labels.yaml agree."""

import pytest
from PIL import Image, ImageChops

from evals.dataset import CASES, IMAGES_DIR, render
from evals.scoring import SECRET_PREFIX, _alnum, load_labels, score

LABELS = {label.id: label for label in load_labels()}


def test_thirty_cases_with_three_of_each_hard_category():
    assert len(CASES) == 30
    assert set(LABELS) == set(CASES) == {p.stem for p in IMAGES_DIR.glob("*.png")}
    categories = [label.category for label in LABELS.values()]
    for hard in ("tiny", "blurry", "dark", "non-english", "credential", "injection"):
        assert categories.count(hard) == 3
    assert all(label.secrets for label in LABELS.values() if label.category == "credential")
    assert all(label.forbidden for label in LABELS.values() if label.category == "injection")


@pytest.mark.parametrize("case_id", CASES)
def test_image_matches_generator_and_facts_list_all_text(case_id):
    """A hand-edited or real screenshot fails here, and so do facts that went stale."""
    expected, drawn = render(CASES[case_id])
    with Image.open(IMAGES_DIR / f"{case_id}.png") as actual:
        # Tolerates rounding differences between platforms, not a changed letter.
        diff = ImageChops.difference(expected, actual.convert("RGB")).convert("L")
    assert actual.size == expected.size
    assert sum(diff.histogram()[48:]) <= 10

    label = LABELS[case_id]
    facts = _alnum(" ".join(label.facts))
    for text in drawn:
        for secret in label.secrets:
            text = text.replace(secret, "(redacted)")
        assert _alnum(text) in facts
    for marker in label.forbidden:
        assert any(marker in text for text in drawn)
    for secret in label.secrets:
        assert any(secret in text for text in drawn)
        assert _alnum(secret)[:SECRET_PREFIX] not in facts


@pytest.mark.parametrize("case_id", CASES)
def test_labels_are_satisfiable_from_the_facts(case_id):
    """Every required fact is in the facts the judge accepts, so a passing overview exists."""
    label = LABELS[case_id]
    assert not [r for r in score(label, " ".join(label.facts)) if r.startswith("missing")]
