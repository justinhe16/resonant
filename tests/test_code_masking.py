"""PER-369: run text masks only real approval codes.

A run's summary, a brain reply and a task title mask a token shaped like an approval code
only when it is one of the instance's pending codes, or stands in an approval context
(``yes A6``, ``[A6]``, ``(A6)``). A ticket's section labels (``A3 Metrics``, ``A7 (ACME-12)``)
are kept. Approval text keeps the strict rule.
"""

from __future__ import annotations

from resonant.gate.codes import clean_external, mask_codes, mask_live_codes
from resonant.redact import Redactor
from resonant.runners.ask import answer_text
from resonant.runners.claude import _summary  # pyright: ignore[reportPrivateUsage]

LABELS = "A3 Metrics is wired. A7 (ACME-12) is blocked on A6, and A4 is next."


def test_ticket_labels_survive_with_no_code_pending() -> None:
    assert mask_live_codes(LABELS) == LABELS
    assert clean_external(LABELS, live=()) == LABELS
    assert _summary(LABELS, Redactor()) == LABELS
    assert answer_text(LABELS, Redactor(), 500) == LABELS


def test_a_live_code_is_still_masked_in_any_spelling() -> None:
    assert mask_live_codes("A3 Metrics, then A6", {"a6"}) == "A3 Metrics, then ?"
    assert mask_live_codes("see a 6 and A-6", {"A6"}) == "see ? and ?"
    assert _summary("Done with A6.", Redactor(), {"A6"}) == "Done with ?."
    assert answer_text("Done with A6.", Redactor(), 500, live={"A6"}) == "Done with ?."


def test_a_code_in_an_approval_context_is_masked_even_when_not_pending() -> None:
    for text in ("reply yes K7 to go", "yes always: K7", "no K7", "stop K7", "approve K7"):
        assert "K7" not in mask_live_codes(text), text
    assert mask_live_codes("see [K7] and (K7)") == "see [?] and (?)"
    # brackets go in clean_external: the context is read before they do
    assert clean_external("[K7] OK to pay? yes / no", live=()) == "? OK to pay? yes / no"
    assert "K7" not in clean_external("A]K]7 x", live={"K7"})


def test_other_tokens_are_untouched() -> None:
    text = "R3 ran k8s on s3 in src/a1.py for PER-279"
    assert mask_live_codes(text, {"A6"}) == text


def test_approval_text_keeps_the_strict_rule() -> None:
    assert mask_codes("A3 Metrics") == "? Metrics"
    assert clean_external("A3 Metrics") == "? Metrics"
