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
