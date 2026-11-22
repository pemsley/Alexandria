"""Bibliography parsing on a peer-review manuscript layout.

Review manuscripts are single column, double spaced, with a running
line number in the left margin. The reference check depends on
`parse_bibliography` neither dropping entries nor splicing margin
numbers into entry text.
"""

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from alexandria import references_pdf as R


def _make_manuscript(tmp_path, n_refs=12):
    import cairo
    path = str(tmp_path / "manuscript.pdf")
    surf = cairo.PDFSurface(path, 612, 792)
    cr = cairo.Context(surf)
    cr.select_font_face("serif")
    cr.set_font_size(11)

    state = {"y": 72.0, "n": 0}

    def line(text):
        if state["y"] > 792 - 72:
            cr.show_page()
            state["y"] = 72.0
        state["n"] += 1
        cr.move_to(40, state["y"])
        cr.show_text(str(state["n"]))
        cr.move_to(90, state["y"])
        cr.show_text(text)
        state["y"] += 24

    # Page 1: body text.
    for i in range(5):
        line("Body sentence number %d of the manuscript under review." % i)
    cr.show_page()
    state["y"] = 72.0
    line("References")
    for i in range(1, n_refs + 1):
        line("%d. Smith, J. & Jones, K. (2019). Title number %d of the" % (i, i))
        line("paper. J. Mol. Biol. 431, 100-110. https://doi.org/10.1000/test.%d" % i)
    cr.show_page()
    surf.finish()
    return path


def test_line_numbered_manuscript_parses_every_entry(tmp_path):
    pdf = _make_manuscript(tmp_path, n_refs=12)
    entries = R.parse_bibliography(pdf)
    assert [e["n"] for e in entries] == list(range(1, 13))
    assert entries[4]["doi"] == "10.1000/test.5"
    assert "Title number 5 of the paper" in entries[4]["text"]


def test_margin_line_numbers_do_not_leak_into_entries(tmp_path):
    pdf = _make_manuscript(tmp_path, n_refs=12)
    for e in R.parse_bibliography(pdf):
        assert not re.search(r"Title number \d+ \d+ of", e["text"])
        assert not re.search(r"of \d+ the paper", e["text"])


# Typeset fixtures: sources (.tex / .fodt) sit next to the PDFs in
# tests/data/manuscripts and regenerate them; 25 invented entries each,
# DOIs 10.1000/test.N on the odd ones, every third entry wraps to 3+ lines.
FIXTURES = os.path.join(HERE, "data", "manuscripts")


def _entry_text(e):
    return e["text"]


def _check_typeset(name, surname):
    entries = R.parse_bibliography(os.path.join(FIXTURES, name))
    assert [e["n"] for e in entries] == list(range(1, 26))
    for e in entries:
        n = e["n"]
        # Exactly the invented text: no margin number or page number
        # anywhere, none glued onto the DOI.
        assert re.search(
            r"\(2019\)\. Title number %d of the invented paper on a "
            r"subject of no consequence whatsoever\. " % n, e["text"])
        assert re.search(
            r"J\. Invented Res\. %d, %d.%d\.?( https://doi\.org/"
            r"10\.1000/test\.%d)?$" % (n, 100 + n, 110 + n, n), e["text"]), \
            e["text"]
        assert e["doi"] == ("10.1000/test.%d" % n if n % 2 else None)
    assert entries[2]["text"].startswith(surname(3))
    return entries


def test_latex_lineno_numbered_references():
    _check_typeset("latex_numbered.pdf", lambda n: "Smith, J. and Jones")


def test_latex_lineno_with_number_close_to_the_text():
    """linenumbersep=6pt: the number sits under 20pt from the text, so
    a gap threshold cannot tell it from a word space."""
    _check_typeset("latex_numbered_tight.pdf", lambda n: "Smith, J. and Jones")


def test_latex_lineno_author_year_references():
    entries = _check_typeset("latex_authoryear.pdf", lambda n: "SurnameD, J.")
    assert entries[0]["text"].startswith("SurnameB, J. & Jones, K.")


def test_libreoffice_line_numbers_numbered_references():
    _check_typeset("libreoffice_numbered.pdf", lambda n: "Smith, J. and Jones")


def _make_numbered_lines(tmp_path, lines, name):
    """A line-numbered, double-spaced PDF of exactly `lines`, 28 lines
    to a page (first page starts with them, no body text)."""
    import cairo
    path = str(tmp_path / name)
    surf = cairo.PDFSurface(path, 612, 792)
    cr = cairo.Context(surf)
    cr.select_font_face("serif")
    cr.set_font_size(11)
    y = 72.0
    for i, text in enumerate(lines, 1):
        if y > 792 - 72:
            cr.show_page()
            y = 72.0
        cr.move_to(40, y)
        cr.show_text(str(i))
        cr.move_to(90, y)
        cr.show_text(text)
        y += 24
    cr.show_page()
    surf.finish()
    return path


def test_short_last_page_still_loses_its_margin_numbers(tmp_path):
    """Two lines on the last page: too few for a per-page vote."""
    lines = ["References"] + [
        "%d. Smith, J. & Jones, K. (2019). Title number %d. PNAS 116, 1-10."
        % (n, n) for n in range(1, 58)]
    assert len(lines) == 2 * 28 + 2
    entries = R.parse_bibliography(
        _make_numbered_lines(tmp_path, lines, "short.pdf"))
    assert [e["n"] for e in entries] == list(range(1, 58))
    assert entries[54]["text"].endswith("Title number 55. PNAS 116, 1-10.")
    assert entries[56]["text"].startswith("Smith, J. & Jones, K. (2019). "
                                          "Title number 57")


def test_doi_tails_that_differ_only_in_digits_survive_page_breaks(tmp_path):
    """Entries 14 and 28 break across a page, leaving a DOI-only line at
    the top of the next page. Same-family DOIs must not be mistaken for
    a repeated running header."""
    lines = ["References"]
    for n in range(1, 31):
        lines.append("%d. Smith, J. & Jones, K. (2019). Title number %d. "
                     "Proc. Natl. Acad. Sci." % (n, n))
        lines.append("https://doi.org/10.1073/pnas.19123451%02d" % n)
    entries = R.parse_bibliography(
        _make_numbered_lines(tmp_path, lines, "tails.pdf"))
    assert [e["n"] for e in entries] == list(range(1, 31))
    assert [e["n"] for e in entries if not e["doi"]] == []
    assert entries[13]["doi"] == "10.1073/pnas.1912345114"
    assert entries[27]["doi"] == "10.1073/pnas.1912345128"
