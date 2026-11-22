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
