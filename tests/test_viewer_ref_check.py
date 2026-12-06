"""The viewer's "Check references": a toolbar button, a bottom pane, and
the check itself run on a worker thread with each result handed to the
pane on the main thread.

The lookups are faked (`Lookups.live` patched), so nothing here touches
the network. The manuscript is opened under a distinctive file name so a
test can tell whether that name reached stdout or stderr: a manuscript
under review must leave no trace in the log users attach to bug reports.
Skips when there is no display.
"""

import os
import shutil
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk
    _display_ok = bool(Gtk.init_check())
    if _display_ok:
        Adw.init()
except Exception:
    _display_ok = False

pytestmark = pytest.mark.skipif(
    not _display_ok, reason="no display for GTK tests")

from alexandria import ref_check, sidecar, viewer  # noqa: E402
from tests import ref_check_fakes  # noqa: E402

MANUSCRIPT = os.path.join(HERE, "data", "manuscripts", "latex_numbered.pdf")
N_ENTRIES = 25
NAME = "confidential-q7x-manuscript.pdf"


# ---- main loop -------------------------------------------------------

def _pump(seconds=20.0, until=None):
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        if until is not None and until():
            return True
        time.sleep(0.005)
    return until() if until is not None else False


def pump_until_idle(seconds=20.0):
    """Run the main loop until every reference-check thread has ended
    and everything it handed the main loop has been dispatched."""
    def idle():
        return (not any(t.name == "ref-check" and t.is_alive()
                        for t in threading.enumerate())
                and not GLib.MainContext.default().pending())
    assert _pump(seconds, until=idle), "the reference check did not finish"


# ---- fixtures --------------------------------------------------------

def _open(pdf, sidecar_path=None):
    win = viewer.PdfViewerWindow(None, pdf, sidecar_path)
    # close() only acts on a realized window; realizing does not map it.
    win.realize()
    assert _pump(until=lambda: win._citation_links_ready)
    return win


@pytest.fixture
def manuscript(tmp_path):
    path = str(tmp_path / NAME)
    shutil.copy(MANUSCRIPT, path)
    return path


@pytest.fixture
def viewer_no_sidecar(manuscript):
    win = _open(manuscript)
    yield win
    win.close()
    pump_until_idle()


def _use_lookups(monkeypatch, lookups):
    monkeypatch.setattr(ref_check.Lookups, "live",
                        classmethod(lambda cls: lookups))
    return lookups


@pytest.fixture
def fake_live(monkeypatch):
    return _use_lookups(monkeypatch, ref_check_fakes.fake())


class _Slow:
    """Counts the entries whose check began; each takes a little while."""

    def __init__(self):
        self.started = 0
        self.first = threading.Event()
        self.lock = threading.Lock()


@pytest.fixture
def slow_fake_live(monkeypatch, fake_live):
    slow = _Slow()
    real = ref_check.check_entry

    def check_entry(entry, lookups):
        with slow.lock:
            slow.started += 1
        slow.first.set()
        time.sleep(0.1)
        return real(entry, lookups)

    monkeypatch.setattr(ref_check, "check_entry", check_entry)
    return slow


def _check(win):
    win._on_check_references(None)
    pump_until_idle()


def _record_calls(monkeypatch, obj, name):
    """Calls of `obj.name`, recorded and passed through."""
    calls = []
    real = getattr(obj, name)

    def spy(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(obj, name, spy)
    return calls


# ---- the button and the pane ----------------------------------------

def test_button_exists_for_a_pdf_with_no_sidecar(viewer_no_sidecar):
    assert viewer_no_sidecar.ref_check_btn.get_label() == "Check references"


def test_button_exists_for_a_library_pdf(manuscript):
    sc = sidecar.sidecar_path_for(manuscript)
    sidecar.write(sc, sidecar.new_record(manuscript))
    win = _open(manuscript, sc)
    try:
        assert win.ref_check_btn.get_label() == "Check references"
    finally:
        win.close()
        pump_until_idle()


def test_button_sits_after_the_reference_button(viewer_no_sidecar):
    win = viewer_no_sidecar
    assert win.ref_btn.get_next_sibling() is win.ref_check_btn
    tip = win.ref_check_btn.get_tooltip_text()
    assert all(s in tip for s in ("Crossref", "OpenAlex", "doi.org"))


def test_the_pane_sits_below_the_pages_hidden_until_used(viewer_no_sidecar):
    win = viewer_no_sidecar
    paned = win.split.get_parent()
    assert isinstance(paned, Gtk.Paned)
    assert paned.get_orientation() == Gtk.Orientation.VERTICAL
    assert paned.get_start_child() is win.split
    assert paned.get_end_child() is win.ref_check_pane
    assert not paned.get_shrink_start_child()
    assert not win.ref_check_pane.get_visible()


def test_check_fills_the_pane(viewer_no_sidecar, fake_live):
    win = viewer_no_sidecar
    _check(win)
    assert win.ref_check_pane.get_visible()
    assert len(win.ref_check_pane.results) == N_ENTRIES
    assert win.ref_check_btn.get_sensitive(), "free for another check"


def test_the_pane_takes_about_a_third_of_the_height(viewer_no_sidecar,
                                                    fake_live):
    win = viewer_no_sidecar
    _check(win)
    paned = win.split.get_parent()
    height = paned.get_height() or win.get_default_size()[1]
    assert 0.55 * height <= paned.get_position() <= 0.75 * height


def _check_again(win):
    win.ref_check_pane._again.emit("clicked")
    pump_until_idle()


def test_closing_the_pane_hides_it_and_the_button_brings_it_back(
        viewer_no_sidecar, fake_live):
    """Results live for the life of the window: closing the pane only
    hides it, and the button shows the same rows again, looking nothing
    up."""
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    _check(win)
    first = list(pane.results)
    asked = len(fake_live.calls)
    pane.on_close()
    assert not pane.get_visible()
    _check(win)
    assert pane.get_visible()
    assert pane.results == first
    assert all(a is b for a, b in zip(first, pane.results))
    assert len(fake_live.calls) == asked
    assert win.ref_check_btn.get_sensitive()


def test_check_again_brings_fresh_rows(viewer_no_sidecar, fake_live):
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    _check(win)
    first = list(pane.results)
    assert pane._again.get_sensitive()
    _check_again(win)
    assert len(pane.results) == N_ENTRIES
    assert all(a is not b for a, b in zip(first, pane.results))


def test_a_pdf_with_no_reference_list(tmp_path, fake_live):
    import cairo
    pdf = str(tmp_path / NAME)
    surf = cairo.PDFSurface(pdf, 595, 842)
    cr = cairo.Context(surf)
    cr.move_to(72, 720)
    cr.show_text("A page and nothing else")
    cr.show_page()
    surf.finish()
    win = _open(pdf)
    try:
        _check(win)
        pane = win.ref_check_pane
        assert pane.get_visible() and pane.results == []
        assert pane._summary.get_text() == \
            "No reference list could be read from this PDF."
        assert fake_live.calls == []
    finally:
        win.close()
        pump_until_idle()


# ---- running the check -----------------------------------------------

def test_closing_the_window_stops_the_run(viewer_no_sidecar, slow_fake_live,
                                          monkeypatch):
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    win._on_check_references(None)
    assert _pump(until=slow_fake_live.first.is_set)
    win.close()
    late = []
    monkeypatch.setattr(pane, "start", lambda *a: late.append(a))
    monkeypatch.setattr(pane, "set_result", lambda *a: late.append(a))
    monkeypatch.setattr(pane, "finish", lambda *a: late.append(a))
    pump_until_idle()
    assert slow_fake_live.started < N_ENTRIES
    assert late == [], "nothing may reach the pane once the window is closed"


def test_a_second_press_during_a_run_shows_the_pane_and_starts_nothing(
        viewer_no_sidecar, slow_fake_live):
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    win._on_check_references(None)
    assert win.ref_check_btn.get_sensitive(), "the button stays usable"
    assert _pump(until=slow_fake_live.first.is_set)
    assert not pane._again.get_sensitive()
    pane.on_close()
    win._on_check_references(None)
    assert pane.get_visible(), "the running check is shown again"
    pump_until_idle()
    assert slow_fake_live.started == N_ENTRIES
    assert len(pane.results) == N_ENTRIES
    assert pane._again.get_sensitive()


def test_retry_and_check_again_during_a_run_start_nothing(
        viewer_no_sidecar, monkeypatch):
    """A finished run exists, so only the running-check guard can stop a
    Retry pressed while Check again is running."""
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    _use_lookups(monkeypatch, ref_check_fakes.fake(fail=("find",)))
    _check(win)
    unchecked = [r.entry for r in pane.results if r.verdict == "unchecked"]
    assert unchecked and win._ref_check_run is not None

    slow = _Slow()
    real = ref_check.check_entry

    def check_entry(entry, lookups):
        with slow.lock:
            slow.started += 1
        slow.first.set()
        time.sleep(0.05)
        return real(entry, lookups)

    monkeypatch.setattr(ref_check, "check_entry", check_entry)
    _use_lookups(monkeypatch, ref_check_fakes.fake())
    pane._again.emit("clicked")
    assert _pump(until=slow.first.is_set)
    assert win._ref_check_running and win._ref_check_run is not None
    win._on_ref_check_retry(unchecked)
    win._on_ref_check_again()
    pump_until_idle()
    assert slow.started == N_ENTRIES, "one run of every entry, nothing more"
    assert len(pane.results) == N_ENTRIES


def test_nothing_about_the_manuscript_is_printed(viewer_no_sidecar, fake_live,
                                                 capsys):
    win = viewer_no_sidecar
    capsys.readouterr()
    _check(win)
    entry = win.ref_check_pane.results[0].entry
    win._jump_to_bib_entry(entry)
    win._citing_sentences_for(entry)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_the_bibliography_is_parsed_off_the_main_thread_and_once(
        viewer_no_sidecar, fake_live, monkeypatch):
    win = viewer_no_sidecar
    threads = []
    real = viewer.references_pdf.parse_bibliography

    def parse(path):
        threads.append(threading.current_thread())
        return real(path)

    monkeypatch.setattr(viewer.references_pdf, "parse_bibliography", parse)
    _check(win)
    _check_again(win)
    assert len(threads) == 1, "a second check reuses the parsed list"
    assert threads[0] is not threading.main_thread()
    assert len(win.ref_check_pane.results) == N_ENTRIES


def test_a_bibliography_parsed_for_the_popover_is_reused(
        viewer_no_sidecar, fake_live, monkeypatch):
    win = viewer_no_sidecar
    win._ensure_bibliography_parsed()   # as the first citation click does
    parsed = []
    monkeypatch.setattr(viewer.references_pdf, "parse_bibliography",
                        lambda path: parsed.append(path) or [])
    _check(win)
    assert parsed == []
    assert len(win.ref_check_pane.results) == N_ENTRIES


def test_retry_rechecks_only_the_unchecked_entries(viewer_no_sidecar,
                                                   monkeypatch):
    win = viewer_no_sidecar
    pane = win.ref_check_pane
    entries = viewer.references_pdf.parse_bibliography(win.pdf_path)
    records = {e["doi"]: {"doi": e["doi"], "title": "Unrelated words",
                          "authors": ["Q Zed"], "first_author": "Zed",
                          "year": 1990, "journal": "J"}
               for e in entries if e.get("doi")}
    # Every search fails and so does the retraction batch: the entries
    # with no printed DOI come back unchecked, the run incomplete.
    _use_lookups(monkeypatch, ref_check_fakes.fake(
        records=records, fail=("find", "retracted")))
    _check(win)
    first = list(pane.results)
    unchecked = [r.entry for r in first if r.verdict == "unchecked"]
    assert unchecked and len(unchecked) < N_ENTRIES
    assert not pane._run.retraction_complete

    finished = _record_calls(monkeypatch, pane, "finish")
    retry = _use_lookups(monkeypatch, ref_check_fakes.fake())
    pane._retry_clicked(None)
    pump_until_idle()

    assert len(finished) == 1
    run = finished[0][0]
    assert [r.entry["n"] for r in run.results] == \
        [e["n"] for e in entries], "complete, in entry order"
    assert not any(r.verdict == "unchecked" for r in run.results)
    for old, new in zip(first, run.results):
        if old.verdict != "unchecked":
            assert new is old, "only the unchecked entries are redone"
    assert {a.get("text") for name, a in retry.calls if name == "find"} \
        <= {e["text"] for e in unchecked}
    assert run.retraction_complete is False, \
        "the original run's partial retraction check still stands"
    assert not any(r.verdict == "unchecked" for r in pane.results)


def test_a_failure_is_logged_by_its_type_only(viewer_no_sidecar, fake_live,
                                               monkeypatch, capsys):
    def unreadable(path):
        raise RuntimeError("cannot read " + path)

    def broken(*_a, **_kw):
        raise ValueError("entry text: secret complex " + NAME)

    monkeypatch.setattr(viewer.references_pdf, "parse_bibliography", unreadable)
    win = viewer_no_sidecar
    capsys.readouterr()
    _check(win)
    out = capsys.readouterr()
    assert "RuntimeError" in out.out
    win._ref_check_entries = None
    monkeypatch.setattr(viewer.references_pdf, "parse_bibliography",
                        lambda path: [{"n": 1, "text": "x", "doi": None}])
    monkeypatch.setattr(ref_check, "check_entries", broken)
    _check_again(win)
    out2 = capsys.readouterr()
    assert "ValueError" in out2.out
    stem = os.path.splitext(NAME)[0]
    for text in (out.out, out.err, out2.out, out2.err):
        assert stem not in text and "secret" not in text
        assert "cannot read" not in text


def test_a_run_that_breaks_still_finishes(viewer_no_sidecar, fake_live,
                                          monkeypatch):
    def broken(*_a, **_kw):
        raise RuntimeError("the pool fell over")

    monkeypatch.setattr(ref_check, "check_entries", broken)
    win = viewer_no_sidecar
    _check(win)
    results = win.ref_check_pane.results
    assert len(results) == N_ENTRIES
    assert all(r.verdict == "unchecked" for r in results)
    assert win.ref_check_btn.get_sensitive()


# ---- from the pane back to the page ----------------------------------

def _links_for_ref_1(win):
    """Three citations of reference 1 on page 1, two of them the same
    sentence, and one of reference 2. The test manuscript's citations
    print as "[?]", so the link map is built here."""
    page = win.doc.get_page(0)
    rects = [(r.x1, r.y1, r.x2, r.y2) for r in page.find_text("[?]")]
    return {0: [(rects[0], 1, 600.0, 1), (rects[0], 1, 600.0, 1),
                (rects[1], 1, 600.0, 1), (rects[2], 1, 550.0, 2)]}


def test_citing_sentences_come_from_the_link_map(viewer_no_sidecar):
    win = viewer_no_sidecar
    win.citation_links = _links_for_ref_1(win)
    sentences = win._citing_sentences_for({"n": 1})
    assert len(sentences) == 2, "the same sentence twice is listed once"
    assert sentences[0][0] != sentences[1][0]
    assert all(s and callable(jump) for s, jump in sentences)
    assert len(win._citing_sentences_for({"n": 2})) == 1
    assert win._citing_sentences_for({"n": 3}) == []


def test_no_citing_sentences_before_the_link_map_is_ready(viewer_no_sidecar):
    win = viewer_no_sidecar
    win.citation_links = _links_for_ref_1(win)
    win._citation_links_ready = False
    assert win._citing_sentences_for({"n": 1}) == []


def test_a_citing_sentence_jumps_to_its_citation(viewer_no_sidecar,
                                                 monkeypatch):
    win = viewer_no_sidecar
    links = _links_for_ref_1(win)
    win.citation_links = links
    jumps = _record_calls(monkeypatch, win, "_jump_to")
    _sentence, jump = win._citing_sentences_for({"n": 1})[1]
    jump()
    rect = links[0][2][0]
    _, ph = win.doc.get_page(0).get_size()
    assert len(win._jump_stack) == 1, "Back returns to where the user was"
    (page, top), = jumps
    assert page == 0 and max(rect[1], rect[3]) <= top <= ph


def test_jumping_to_an_entry_can_be_undone(viewer_no_sidecar, monkeypatch):
    win = viewer_no_sidecar
    entry = viewer.references_pdf.parse_bibliography(win.pdf_path)[0]
    jumps = _record_calls(monkeypatch, win, "_jump_to")
    win._jump_to_bib_entry(entry)
    _, ph = win.doc.get_page(entry["page"]).get_size()
    assert jumps == [(entry["page"], ph - entry["y_top_poppler"])]
    assert len(win._jump_stack) == 1 and win.back_btn.get_visible()


# ---- the log ---------------------------------------------------------

def _failing_link_build(monkeypatch):
    def build(pdf_path):
        raise RuntimeError("cannot read " + pdf_path)
    monkeypatch.setattr(viewer, "build_citation_links", build)


def test_a_failed_link_build_does_not_name_the_manuscript(
        manuscript, monkeypatch, capfd):
    _failing_link_build(monkeypatch)
    win = _open(manuscript)
    try:
        out, err = capfd.readouterr()
        assert "citation links failed" in out
        stem = os.path.splitext(NAME)[0]
        assert stem not in out and stem not in err
    finally:
        win.close()
        pump_until_idle()


def test_a_failed_link_build_still_names_a_library_pdf(
        manuscript, monkeypatch, capfd):
    sc = sidecar.sidecar_path_for(manuscript)
    sidecar.write(sc, sidecar.new_record(manuscript))
    _failing_link_build(monkeypatch)
    win = _open(manuscript, sc)
    try:
        out, _err = capfd.readouterr()
        assert manuscript in out
    finally:
        win.close()
        pump_until_idle()
