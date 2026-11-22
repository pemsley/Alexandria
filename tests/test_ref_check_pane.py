"""The reference check's results pane: the pure helpers run anywhere; the
widget smoke test needs a display."""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pane_mod = pytest.importorskip("alexandria.ref_check_pane")
from alexandria.ref_check import CheckRun  # noqa: E402
from alexandria.ref_check_pane import (  # noqa: E402
    RefCheckPane, row_visible, summary_text, verdict_label)
from tests.ref_check_fakes import E_DOI, E_NODOI, res  # noqa: E402


def test_summary_while_running():
    assert summary_text([], total=47, done=0) == "Checking 47 references..."


def test_summary_when_done():
    rs = [res("ok-exact")] * 31 + [res("ok-loose")] * 8 \
        + [res("doi-elsewhere")] * 3 + [res("not-found")] * 4 \
        + [res("retracted")]
    assert summary_text(rs, total=47, done=47) == \
        "47 references: 31 exact, 8 loose, 3 DOI elsewhere, 4 not found, 1 retracted"


def test_summary_says_when_retraction_check_was_partial():
    assert summary_text([res("ok-exact")], total=1, done=1,
                        retraction_complete=False) == \
        "1 reference: 1 exact (retraction status from Crossref only)"


def test_summary_with_no_bibliography():
    assert summary_text([], total=0, done=0) == \
        "No reference list could be read from this PDF."


def test_summary_lists_every_group_in_order():
    rs = [res(v) for v in ("not-checked", "unchecked", "details-differ",
                           "doi-not-found")]
    assert summary_text(rs, total=4, done=4) == (
        "4 references: 1 DOI not found, 1 details differ, "
        "1 could not check, 1 not checked")


@pytest.mark.parametrize("verdict,problems,loose,all_", [
    ("retracted", True, True, True), ("doi-elsewhere", True, True, True),
    ("unchecked", True, True, True),
    ("ok-loose", False, True, True), ("not-checked", False, False, True),
    ("ok-exact", False, False, True),
])
def test_row_visible(verdict, problems, loose, all_):
    r = res(verdict)
    assert (row_visible(r, "problems"), row_visible(r, "problems+loose"),
            row_visible(r, "all")) == (problems, loose, all_)


def test_loose_and_exact_have_different_labels():
    assert verdict_label("ok-loose") == "LOOSE MATCH"
    assert verdict_label("ok-exact") == "EXACT"


from gi.repository import Gtk, Pango  # noqa: E402


def _display():
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    return Gtk


def test_pane_lifecycle_smoke():
    _display()
    jumps, retries = [], []
    pane = RefCheckPane(jumps.append, lambda e: [], lambda d: None,
                        retries.append, lambda: None)
    pane.start([E_DOI, E_NODOI])
    assert not pane._copy.get_sensitive()
    pane.set_result(res("doi-elsewhere", n=1,
                        record={"first_author": "Smith", "year": 2020,
                                "title": "T"}))
    run = CheckRun([res("doi-elsewhere", n=1), res("unchecked", n=2)], True)
    pane.finish(run)
    assert pane._copy.get_sensitive() and pane._retry.get_visible()
    assert pane._mode == "problems+loose"
    pane._retry_clicked(None)
    assert retries and [e["n"] for e in retries[0]] == [2]


def test_expanding_a_row_fetches_the_abstract_off_thread():
    _display()
    import threading
    from gi.repository import GLib
    seen = []

    def abstract_for(doi):
        seen.append((doi, threading.current_thread()))
        return "An abstract."

    pane = RefCheckPane(lambda e: None, lambda e: [("A sentence.", lambda: None)],
                        abstract_for, lambda e: None, lambda: None)
    pane.start([E_DOI])
    pane.set_result(res("ok-loose", n=1, entry=E_DOI, differences=["year"],
                        record={"doi": "10.1/x", "title": "T",
                                "authors": ["A B"], "year": 2020}))
    row = pane._rows[0]
    row.toggle()
    ctx = GLib.MainContext.default()
    for _ in range(200):
        while ctx.iteration(False):
            pass
        if row._abstract.get_visible():
            break
        GLib.usleep(10000)
    assert seen[0][0] == "10.1/x"
    assert seen[0][1] is not threading.main_thread()
    assert row._abstract.get_text() == "An abstract."


# --- final review: what a row says, and the chip it wears -------------------

from alexandria.ref_check_pane import _Row  # noqa: E402

ENTRY = {"n": 7, "text": "Jumper, J. et al. (2021).\nNature 596, 583.",
         "doi": None}
SHOWN = "Jumper, J. et al. (2021). Nature 596, 583."
JONES = {"doi": "10.5555/j", "title": "A survey", "year": 2019,
         "first_author": "Ann Jones", "authors": ["Ann Jones", "Bo Li"]}
CROSSREF_RET = {"label": "Retracted", "year": 2022, "doi": "10.5555/ret",
                "type": "retraction", "of": "record", "source": "crossref"}


def _lines(result):
    return _Row._row_lines(result)


def test_every_row_ends_with_a_dim_line_naming_the_reference():
    for r in (res("ok-exact", entry=ENTRY, reason="Agrees."),
              res("ok-loose", entry=ENTRY, differences=["no year printed"]),
              res("not-checked", entry=ENTRY, reason="Not an article."),
              res("unchecked", entry=ENTRY, reason="A lookup failed."),
              res("doi-not-found", entry=ENTRY, reason="Not registered."),
              res("retracted", entry=ENTRY, reason="Retracted.",
                  retraction=CROSSREF_RET)):
        lines = _lines(r)
        assert len(lines) == 2
        assert lines[-1] == (SHOWN, True)


def test_differences_are_on_loose_details_differ_and_retracted_rows():
    assert _lines(res("ok-loose", entry=ENTRY,
                      differences=["no year printed", "page not printed"]))[0] \
        == ("no year printed; page not printed", False)
    assert _lines(res("details-differ", entry=ENTRY,
                      differences=["year printed 2019, record 2015"]))[0] \
        == ("year printed 2019, record 2015", False)
    r = res("retracted", entry=ENTRY, retraction=CROSSREF_RET,
            reason="The cited paper was retracted in 2022 (notice: 10.5555/ret).",
            differences=["no title printed; matched on surname, year, volume, page"])
    assert _lines(r)[0] == (
        "The cited paper was retracted in 2022 (notice: 10.5555/ret) "
        "(matched to the printed reference on no title printed; matched on "
        "surname, year, volume, page).", False)


def test_not_found_names_the_closest_record_its_differences_are_about():
    r = res("not-found", entry=ENTRY, closest=JONES,
            differences=["surname Jumper not printed"],
            reason="The closest record found (10.5555/j) is a different paper.")
    assert _lines(r)[0] == (
        "closest record: Ann Jones 2019 — surname Jumper not printed", False)
    r = res("not-found", entry=ENTRY,
            reason="No matching record was found in Crossref or OpenAlex.")
    assert _lines(r)[0] == (
        "No matching record was found in Crossref or OpenAlex.", False)


@pytest.mark.parametrize("of,who", [
    ("record", "The paper the DOI resolves to"),
    ("intended", "The paper probably meant")])
def test_doi_elsewhere_rows_show_why_and_whose_retraction(of, who):
    r = res("doi-elsewhere", entry=dict(ENTRY, doi="10.5555/x"), record=JONES,
            differences=["journal section C printed, record is section A"],
            retraction=dict(CROSSREF_RET, of=of))
    assert [t for t, _ in _lines(r)] == [
        "printed: " + SHOWN,
        "DOI is: Ann Jones, 2019, A survey",
        "journal section C printed, record is section A",
        who + " was retracted in 2022 (notice: 10.5555/ret)."]
    openalex = dict(of=of, label="Retracted", year=None, doi=None,
                    type=None, source="openalex")
    r = res("doi-elsewhere", entry=dict(ENTRY, doi="10.5555/x"), record=JONES,
            retraction=openalex)
    assert _lines(r)[-1] == (who + " is marked as retracted in OpenAlex.",
                             False)


@pytest.mark.parametrize("typ,chip", [
    ("retraction", "RETRACTED"), (None, "RETRACTED"),
    ("withdrawal", "WITHDRAWN"), ("partial_retraction", "PARTIAL RETRACTION"),
    ("expression_of_concern", "CONCERN")])
def test_a_retraction_chip_says_what_happened(typ, chip):
    _display()
    row = _Row(None, ENTRY)
    row.set_result(res("retracted", entry=ENTRY, reason="x.",
                       retraction=dict(CROSSREF_RET, type=typ)))
    assert row._chip.get_label() == chip
    assert row._chip.has_css_class("ref-problem")


def test_summary_counts_a_concern_apart_from_retractions():
    concern = res("retracted", retraction=dict(CROSSREF_RET,
                                               type="expression_of_concern"))
    rs = [res("ok-exact"), res("retracted", retraction=CROSSREF_RET),
          concern, concern]
    assert summary_text(rs, total=4, done=4) == \
        "4 references: 1 exact, 1 retracted, 2 concern"


def test_loose_and_exact_chips_differ():
    _display()
    loose = _Row(None, ENTRY)
    loose.set_result(res("ok-loose", entry=ENTRY, differences=["no year printed"]))
    exact = _Row(None, ENTRY)
    exact.set_result(res("ok-exact", entry=ENTRY, reason="Agrees."))
    assert loose._chip.has_css_class("ref-loose")
    assert not loose._chip.has_css_class("ref-exact")
    assert exact._chip.has_css_class("ref-exact")
    assert not exact._chip.has_css_class("ref-loose")
    assert loose._chip.get_label() != exact._chip.get_label()
    for verdict in ("retracted", "doi-elsewhere", "doi-not-found",
                    "not-found", "details-differ"):
        row = _Row(None, ENTRY)
        row.set_result(res(verdict, entry=ENTRY, reason="x.",
                           retraction=CROSSREF_RET if verdict == "retracted"
                           else None))
        assert row._chip.has_css_class("ref-problem")
        assert not row._chip.has_css_class("ref-loose")


def _row_texts(row):
    return [label.get_text() for label in row._line_labels]


def test_a_loose_row_and_a_retracted_row_show_their_differences():
    _display()
    row = _Row(None, ENTRY)
    row.set_result(res("ok-loose", entry=ENTRY,
                       differences=["year printed 2021, record 2022"]))
    assert _row_texts(row) == ["year printed 2021, record 2022", SHOWN]
    assert row._line_labels[1].has_css_class("dim-label")
    assert row._line_labels[1].get_ellipsize() == Pango.EllipsizeMode.END
    row = _Row(None, ENTRY)
    row.set_result(res("retracted", entry=ENTRY, retraction=CROSSREF_RET,
                       reason="The cited paper was retracted.",
                       differences=["no year printed"]))
    assert "no year printed" in _row_texts(row)[0]


def test_set_result_twice_for_one_entry_leaves_one_row():
    _display()
    pane = RefCheckPane(lambda e: None, lambda e: [], lambda d: None,
                        lambda e: None, lambda: None)
    pane.start([E_DOI])
    pane.set_result(res("ok-exact", entry=E_DOI, reason="Agrees."))
    pane.set_result(res("retracted", entry=E_DOI, reason="Retracted.",
                        retraction=CROSSREF_RET))
    assert len(pane._rows) == 1 and len(pane.results) == 1
    assert pane._list.get_row_at_index(1) is None
    assert pane._rows[0]._chip.get_label() == "RETRACTED"


def test_markup_characters_in_an_entry_are_shown_as_printed():
    _display()
    entry = {"n": 3, "text": "Smith & Jones <b>bold</b> (2020). Q&A <i>x</i>.",
             "doi": None}
    row = _Row(_FakePane(), entry)
    row.set_result(res("ok-loose", entry=entry, differences=["a & b <c>"],
                       record={"title": "R&D <sub>2</sub>", "year": 2020,
                               "authors": ["A & B"], "doi": "10.5555/a<b>"}))
    assert _row_texts(row) == ["a & b <c>", entry["text"]]
    row.toggle()
    texts = [w.get_text() for w in _labels(row._details)]
    assert entry["text"] in texts and "R&D <sub>2</sub>" in texts


class _FakePane:
    def citing_sentences_for(self, entry):
        return []

    def abstract_for(self, doi):
        return None


def _labels(widget):
    out = []
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Label):
            out.append(child)
        out.extend(_labels(child))
        child = child.get_next_sibling()
    return out


def test_details_give_the_reason_when_the_row_does_not():
    _display()
    row = _Row(_FakePane(), ENTRY)
    row.set_result(res("ok-loose", entry=ENTRY, differences=["no year printed"],
                       reason="Found by search (author-year); the match is loose."))
    row.toggle()
    texts = [w.get_text() for w in _labels(row._details)]
    assert "Found by search (author-year); the match is loose." in texts
    assert "no year printed" in texts
    row = _Row(_FakePane(), ENTRY)
    row.set_result(res("doi-not-found", entry=ENTRY, reason="Not registered."))
    row.toggle()
    texts = [w.get_text() for w in _labels(row._details)]
    assert "Not registered." not in texts, "already the row's text"


@pytest.mark.parametrize("verdict,heading", [
    ("ok-loose", "Abstract"),
    ("doi-elsewhere", "Abstract of the paper the DOI resolves to")])
def test_the_abstract_has_a_heading(verdict, heading):
    _display()
    from gi.repository import GLib

    class Pane(_FakePane):
        def abstract_for(self, doi):
            return "An abstract."

    row = _Row(Pane(), ENTRY)
    row.set_result(res(verdict, entry=dict(ENTRY, doi="10.5555/x"),
                       record=JONES, differences=["no year printed"]))
    row.toggle()
    ctx = GLib.MainContext.default()
    for _ in range(200):
        while ctx.iteration(False):
            pass
        if row._abstract.get_visible():
            break
        GLib.usleep(10000)
    assert row._abstract_heading.get_visible()
    assert row._abstract_heading.get_text() == heading


def test_check_again_is_off_while_a_check_runs():
    _display()
    again = []
    pane = RefCheckPane(lambda e: None, lambda e: [], lambda d: None,
                        lambda e: None, lambda: None,
                        on_check_again=lambda: again.append(1))
    pane.start([E_DOI])
    assert not pane._again.get_sensitive()
    pane.finish(CheckRun([res("unchecked", entry=E_DOI)], True))
    assert pane._again.get_sensitive() and pane._retry.get_sensitive()
    pane.set_busy(True)
    assert not pane._again.get_sensitive() and not pane._retry.get_sensitive()
    pane.set_busy(False)
    pane._again.emit("clicked")
    assert again == [1]


def test_a_row_with_no_record_makes_no_abstract_call():
    """Only a record's DOI is asked about, never the DOI printed in the
    entry (which may be unreadable): no record, no call."""
    _display()
    from gi.repository import GLib
    import time
    asked = []

    class Pane(_FakePane):
        def abstract_for(self, doi):
            asked.append(doi)
            return "An abstract."

    glued = ("10.1000/test.25figurelegendsfigure1.overallstructureofthe"
             "secretcomplex")
    for verdict in ("not-found", "doi-not-found", "unchecked", "not-checked"):
        entry = dict(ENTRY, doi=glued)
        row = _Row(Pane(), entry)
        row.set_result(res(verdict, entry=entry, reason="x."))
        row.toggle()
    ctx = GLib.MainContext.default()
    for _ in range(20):
        while ctx.iteration(False):
            pass
        time.sleep(0.005)
    assert asked == []
