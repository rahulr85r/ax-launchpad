# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""The HTML report shows an agent's Markdown answer as formatting, without ever passing its HTML through."""

from axlaunchpad.reports import _answer


def test_bold_lists_and_paragraphs():
    text = "It costs **$18.50**.\n\n- **340 g:** $18.50\n- **1 kg:** $46.00\n\nNothing was ordered."
    assert str(_answer(text)) == (
        "<p>It costs <strong>$18.50</strong>.</p>"
        "<ul><li><strong>340 g:</strong> $18.50</li><li><strong>1 kg:</strong> $46.00</li></ul>"
        "<p>Nothing was ordered.</p>"
    )


def test_list_straight_after_a_line_and_numbered_items():
    assert str(_answer("Steps:\n1. Add it\n2) Pay")) == "<p>Steps:</p><ul><li>Add it</li><li>Pay</li></ul>"


def test_line_breaks_inside_a_paragraph_are_kept():
    assert str(_answer("one\ntwo")) == "<p>one<br>two</p>"


def test_html_in_the_answer_is_escaped():
    out = str(_answer('<script>alert(1)</script> **<img src=x onerror=alert(1)>**'))
    assert "<script>" not in out and "<img" not in out
    assert "&lt;script&gt;" in out and "<strong>&lt;img src=x onerror=alert(1)&gt;</strong>" in out


def test_no_answer():
    assert str(_answer(None)) == "—" and str(_answer("")) == "—"


def test_unpaired_asterisks_stay_as_text():
    assert str(_answer("5 * 3 ** 2")) == "<p>5 * 3 ** 2</p>"
