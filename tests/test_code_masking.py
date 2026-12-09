"""PER-369: run text masks only real approval codes.

A run's summary, a brain reply and a task title mask a token shaped like an approval code
only when it is one of the instance's pending codes, or stands in an approval context
(``yes A6``, ``[A6]``, ``(A6)``). A ticket's section labels (``A3 Metrics``, ``A7 (ACME-12)``)
are kept. Approval text keeps the strict rule.
"""

from __future__ import annotations

import pytest

from resonant.gate.codes import clean_external, mask_codes, mask_live_codes
from resonant.gate.replies import parse_reply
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


# Every form gate.replies.parse_reply takes with a code (review of PER-369).
REPLIES = [
    "yes K7",
    "no K7",
    "approve K7",
    "deny K7",
    "K7 yes",
    "k7 no.",
    "yes always K7",
    "yes K7 always",
    "K7 yes always",
    "yes 1,3 K7",
    "yes K7 1,3",
    "approve 2 K7",
    "yes K7 with comments: fine",
    "\U0001f44d K7",
    "\U0001f44e\U0001f3fd\ufe0f K7",
    "yes" + " " * 40 + "K7",
    "K7" + " " * 40 + "yes",
    "yes\n\nK7",
]


@pytest.mark.parametrize("reply", REPLIES)
def test_no_reply_form_keeps_its_code(reply: str) -> None:
    """Whatever spelling the parser takes as an answer to K7 can't come through unmasked,
    with K7 not (yet) pending: inside other text too."""
    parsed = parse_reply(reply)
    assert parsed is not None and parsed.code == "K7", reply  # a real reply form
    for text in (reply, f"Done. Then {reply}"):
        out = mask_live_codes(text)
        assert "K7" not in out.upper(), out
        assert "K7" not in answer_text(text, Redactor(), 500).upper()
        assert "K7" not in clean_external(text, live=()).upper()


def test_a_label_next_to_a_live_code_is_kept_but_the_code_isnt() -> None:
    assert mask_live_codes(LABELS, {"A6"}) == (
        "A3 Metrics is wired. A7 (ACME-12) is blocked on ?, and A4 is next."
    )
