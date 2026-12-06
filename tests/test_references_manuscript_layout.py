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


# At single and 1.5 spacing poppler hands each margin number over as a
# line of its own, half the page's lines; they used to survive and get
# glued onto the end of an entry and onto its DOI ("test.1164").
def test_latex_lineno_single_spaced_references():
    _check_typeset("latex_numbered_single.pdf", lambda n: "Smith, J. and Jones")


def test_latex_lineno_one_and_a_half_spaced_references():
    _check_typeset("latex_numbered_onehalf.pdf",
                   lambda n: "Smith, J. and Jones")


def test_libreoffice_single_spaced_references():
    _check_typeset("libreoffice_numbered_single.pdf",
                   lambda n: "Smith, J. and Jones")


# Submission layout: figure legends and tables follow the reference
# list. None of that text may join the last entry (it would be sent to
# Crossref, OpenAlex and doi.org as part of a "DOI").
_LEGEND_WORDS = ("legend", "Figure", "secret", "confidential", "Table",
                 "angstrom")


def _check_last_entry_alone(name, first):
    entries = _check_typeset(name, first)
    last = entries[-1]
    assert last["doi"] == "10.1000/test.25"
    assert last["text"].endswith(
        "J. Invented Res. 25, 125–135. https://doi.org/10.1000/test.25")
    for word in _LEGEND_WORDS:
        assert word not in last["text"]


def test_figure_legends_after_numbered_list_stay_out_of_last_entry():
    _check_last_entry_alone("latex_numbered_legends.pdf",
                            lambda n: "Smith, J. and Jones")


def test_figure_legends_after_author_year_list_stay_out_of_last_entry():
    _check_last_entry_alone("latex_authoryear_legends.pdf",
                            lambda n: "SurnameD, J.")


class _R:
    def __init__(self, x1, x2, y):
        self.x1, self.x2, self.y1, self.y2 = x1, x2, y, y + 10


def _chars(text, x, y, numbered=None):
    """A char line as `_page_raw` returns it, 5 pt per glyph from `x`."""
    out = []
    for i, ch in enumerate(text):
        out.append((ch, _R(x + 5 * i, x + 5 * i + 4.5, y)))
    return out


def test_margin_column_found_from_number_only_lines():
    """Single spacing: as many number-only lines as text lines. The
    share is measured against the text lines, so the column is found."""
    lines = []
    for i in range(1, 31):
        lines.append(_chars(str(i), 40, 12.0 * i))
    for i in range(1, 31):
        lines.append(_chars("Sentence %d of the manuscript." % i, 72, 12.0 * i))
    assert R._margin_column([lines]) is not None


def test_margin_column_ignores_empty_lines_in_the_share():
    lines = []
    for i in range(1, 21):
        lines.append(_chars("%dSentence of the manuscript." % i, 40, 24.0 * i))
        lines.append([])
        lines.append(_chars(" ", 300, 24.0 * i + 12))
    assert R._margin_column([lines]) is not None


def test_no_margin_column_on_a_page_of_ordinary_text():
    lines = [_chars("Sentence %d of a paper." % i, 72, 12.0 * i)
             for i in range(1, 41)]
    lines.append(_chars("7", 300, 700))
    assert R._margin_column([lines]) is None


def _make_tail_pdf(tmp_path, tail, name="tail.pdf", gap=24.0):
    """Numbered list of five entries, the last ending in a DOI, then
    `tail` lines after a vertical gap of `gap` points."""
    import cairo
    path = str(tmp_path / name)
    surf = cairo.PDFSurface(path, 612, 792)
    cr = cairo.Context(surf)
    cr.select_font_face("serif")
    cr.set_font_size(11)
    y = 72.0

    def show(text, x=72):
        nonlocal y
        if y > 792 - 72:
            cr.show_page()
            y = 72.0
        cr.move_to(x, y)
        cr.show_text(text)
        y += 14

    show("References")
    for n in range(1, 6):
        show("%d. Smith, J. & Jones, K. (2019). Title number %d of the paper."
             % (n, n))
        show("J. Mol. Biol. 431, 100-110. https://doi.org/10.1000/test.%d" % n,
             x=90)
    y += gap
    for text in tail:
        show(text)
    cr.show_page()
    surf.finish()
    return path


import pytest  # noqa: E402


@pytest.mark.parametrize("heading", [
    "Figure legends", "FIGURE CAPTIONS", "Figures", "Tables",
    "Extended Data", "Supplementary information", "Supplementary Material",
    "Supplementary data", "Supplementary figures", "Supplementary Tables",
    "Supporting Information", "Appendix", "Acknowledgements",
    "Acknowledgments", "Author contributions", "Competing interests",
    "Data availability", "Funding", "7. Funding", "Funding:",
])
def test_heading_after_the_list_ends_it(tmp_path, heading):
    pdf = _make_tail_pdf(tmp_path, [
        heading,
        "Overall structure of the secret complex in this confidential work.",
        "The ligand density is shown in blue mesh contoured at one sigma."])
    entries = R.parse_bibliography(pdf)
    assert [e["n"] for e in entries] == [1, 2, 3, 4, 5]
    assert entries[-1]["doi"] == "10.1000/test.5"
    assert entries[-1]["text"].endswith("https://doi.org/10.1000/test.5")


@pytest.mark.parametrize("caption", [
    "Figure 1. Overall structure of the secret complex.",
    "Fig. 1: Overall structure of the secret complex.",
    "Figure S2 | Overall structure of the secret complex.",
    "Table 1. Data collection and refinement statistics.",
    "Table 2 Data collection and refinement statistics.",
])
def test_caption_line_after_a_manuscripts_list_ends_it(tmp_path, caption):
    """In a line-numbered manuscript the legends and tables follow the
    list: a caption line with no reference after it ends it."""
    pdf = _make_numbered_lines(tmp_path, _numbered_list_then([
        caption, "The ligand density is shown in blue mesh at one sigma."]),
        "caption.pdf")
    entries = R.parse_bibliography(pdf)
    assert [e["n"] for e in entries] == [1, 2, 3, 4, 5]
    assert entries[-1]["doi"] == "10.1000/test.5"
    assert "secret" not in entries[-1]["text"]
    assert "ligand" not in entries[-1]["text"]


def _published_list_with(float_lines, after=25, n_refs=40):
    """A published-style list (no margin numbers): `n_refs` numbered
    entries over two pages, with `float_lines` (a table float) set
    between entry `after` and the next."""
    lines = ["References"]
    for n in range(1, n_refs + 1):
        lines.append("%d. Smith, J. & Jones, K. (2019). Title number %d. "
                     "J. Mol. Biol. 431, 100-110. https://doi.org/10.1000/"
                     "test.%d" % (n, n, n))
        if n == after:
            lines.extend(float_lines)
    return lines


def _make_lines(tmp_path, lines, name, per_page=32):
    import cairo
    path = str(tmp_path / name)
    surf = cairo.PDFSurface(path, 612, 792)
    cr = cairo.Context(surf)
    cr.select_font_face("serif")
    cr.set_font_size(10)
    y = 72.0
    for text in lines:
        if y > 72 + 20 * per_page:
            cr.show_page()
            y = 72.0
        cr.move_to(72, y)
        cr.show_text(text)
        y += 20
    cr.show_page()
    surf.finish()
    return path


@pytest.mark.parametrize("caption", [
    "Table 1: Data collection statistics for the crystal form.",
    "Figure 3. Overall structure of the complex.",
])
def test_a_float_inside_a_published_list_does_not_end_it(tmp_path, caption):
    """A table or figure float placed on a page of a published paper's
    reference list: the references after it are still read."""
    pdf = _make_lines(tmp_path, _published_list_with(
        [caption, "Resolution 2.1 50.0", "Completeness 99.1 98.2"]),
        "published.pdf")
    entries = R.parse_bibliography(pdf)
    assert [e["n"] for e in entries] == list(range(1, 41))
    assert entries[25]["text"].startswith("Smith, J. & Jones, K. (2019). "
                                          "Title number 26.")
    assert entries[39]["doi"] == "10.1000/test.40"


def test_a_reference_line_starting_table_n_keeps_the_list_going(tmp_path):
    """Entry 5 wraps so that a line starts "Table 2 of ...": in a
    manuscript and in a published paper the list goes on after it."""
    lines = ["References"]
    for n in range(1, 11):
        if n == 5:
            lines.append("5. Smith, J. & Jones, K. (2019). Title number 5, a "
                         "reanalysis of")
            lines.append("Table 2 of the companion paper. J. Mol. Biol. 431, "
                         "100-110.")
        else:
            lines.append("%d. Smith, J. & Jones, K. (2019). Title number %d. "
                         "J. Mol. Biol. 431, 100-110." % (n, n))
    # Body text first, so that most margin numbers have two digits and
    # the margin column is the numbers' left edge without a tie.
    body = ["Body sentence %d of the manuscript under review." % i
            for i in range(1, 10)]
    for make in (lambda: _make_numbered_lines(tmp_path, body + lines, "ms.pdf"),
                 lambda: _make_lines(tmp_path, lines, "pub.pdf")):
        entries = R.parse_bibliography(make())
        assert [e["n"] for e in entries] == list(range(1, 11))
        assert "Table 2 of the companion paper" in entries[4]["text"]


def test_wrapped_doi_is_not_joined_across_a_blank_line(tmp_path):
    """Text after a blank line, under a heading the parser does not know,
    stays out of the DOI."""
    pdf = _make_tail_pdf(tmp_path, [
        "Notes", "Overall structure of the secret complex."], gap=30.0)
    entries = R.parse_bibliography(pdf)
    assert entries[-1]["doi"] == "10.1000/test.5"


def test_wrapped_doi_is_still_joined_across_a_line_break(tmp_path):
    import cairo
    path = str(tmp_path / "wrap.pdf")
    surf = cairo.PDFSurface(path, 612, 792)
    cr = cairo.Context(surf)
    cr.select_font_face("serif")
    cr.set_font_size(11)
    rows = [("References", 72)]
    for n in range(1, 6):
        rows.append(("%d. Smith, J. & Jones, K. (2019). Title number %d. "
                     "J. Mol. Biol. 431, 100-110. https://doi.org/10.1016/"
                     % (n, n), 72))
        rows.append(("j.jmb.2019.01.%03d" % n, 90))
    for i, (text, x) in enumerate(rows):
        cr.move_to(x, 72 + 14 * i)
        cr.show_text(text)
    cr.show_page()
    surf.finish()
    entries = R.parse_bibliography(path)
    assert [e["doi"] for e in entries] == [
        "10.1016/j.jmb.2019.01.%03d" % n for n in range(1, 6)]


def test_doi_joined_only_onto_what_can_be_its_tail():
    j = R._join_entry_lines
    assert j([("doi:10.1038/s41586-", False),
              ("021-03819-2, 2021.", False)]) == \
        "doi:10.1038/s41586-021-03819-2, 2021."
    assert j([("https://doi.org/10.1000/test.5", False),
              ("J. Smith wrote this.", False)]) == \
        "https://doi.org/10.1000/test.5 J. Smith wrote this."
    assert j([("https://doi.org/10.1000/test.5", False),
              ("PMID: 31234567", False)]) == \
        "https://doi.org/10.1000/test.5 PMID: 31234567"
    assert j([("https://doi.org/10.1016/j.", False),
              ("1.5 angstrom resolution", True)]) == \
        "https://doi.org/10.1016/j. 1.5 angstrom resolution"
    # a word hyphenated at a line end is still rejoined
    assert j([("Crystallo-", False), ("graphy of proteins.", False)]) == \
        "Crystallography of proteins."


def _numbered_list_then(tail):
    lines = ["References"]
    for n in range(1, 6):
        lines.append("%d. Smith, J. & Jones, K. (2019). Title number %d. "
                     "J. Mol. Biol. 431, 100-110. https://doi.org/10.1000/test.%d"
                     % (n, n, n))
    return lines + tail


def test_an_entry_that_runs_on_is_capped_at_12_lines_in_a_manuscript(
        tmp_path):
    """Whatever follows the list without a heading stops after 12 lines
    of the entry; the rest is dropped, not attached."""
    pdf = _make_numbered_lines(tmp_path, _numbered_list_then([
        "Unheaded text line %d of the confidential manuscript body." % i
        for i in range(1, 31)]), "runon.pdf")
    entries = R.parse_bibliography(pdf)
    assert [e["n"] for e in entries] == [1, 2, 3, 4, 5]
    last = entries[-1]
    assert last["doi"] == "10.1000/test.5"
    assert "line 11 of" in last["text"]
    assert "line 12 of" not in last["text"]
    assert "line 30 of" not in last["text"]


def test_an_entry_that_runs_on_is_capped_at_1200_characters(tmp_path):
    pdf = _make_tail_pdf(tmp_path, [
        "Unheaded text line %d of the confidential manuscript body." % i
        for i in range(1, 40)], gap=0.0)
    last = R.parse_bibliography(pdf)[-1]
    assert last["doi"] == "10.1000/test.5"
    assert len(last["text"]) <= 1200
    assert "line 39 of" not in last["text"]
    assert not last["text"].endswith("confidential")    # cut at a space


def test_a_doi_cut_by_the_cap_is_not_reported(tmp_path):
    """The 12th line ends in a DOI that wraps onto the 13th: what is kept
    may be cut short, so no DOI is reported rather than a wrong one."""
    tail = ["Continued line %d of a long list of authors, A. B." % i
            for i in range(1, 11)]
    tail += ["Final line of authors. https://doi.org/10.1016/j.jmb.",
             "2019.01.001"]
    pdf = _make_numbered_lines(tmp_path, ["References"] + [
        "1. Smith, J. & Jones, K. (2019). Title number 1."] + tail + [
        "2. Smith, J. & Jones, K. (2019). Title number 2."], "cut.pdf")
    entries = R.parse_bibliography(pdf)
    assert entries[0]["doi"] is None
    assert "2019.01.001" not in entries[0]["text"]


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
