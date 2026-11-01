"""Clicking a collaborator marks the papers they share, and never hides.

The works list is ordered — newest first, or most cited first — and
that order is the information. "Which papers did these two write
together" is usually really "when did they work together, and are
those the well-cited ones", so filtering to the shared rows would
answer the first question by destroying the second. Same reasoning as
the find bar (see find_text), and the two marks have to stay
distinguishable because both can be live at once.

Matching is on the OpenAlex author ID, never the printed name: the
same person arrives as "P. Emsley" on one paper and "Paul Emsley" on
the next.
"""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from alexandria.author_works import shared_work_count, work_has_author


def _work(*author_ids, title="t"):
    return {"title": title,
            "authorships": [{"openalex_id": a, "name": a} for a in author_ids]}


# ---- matching, with no GTK in sight -----------------------------------

def test_an_author_on_the_paper_is_found():
    assert work_has_author(_work("A1", "A2"), "A2") is True


def test_an_author_not_on_the_paper_is_not():
    assert work_has_author(_work("A1", "A2"), "A3") is False


def test_a_work_with_no_authorships_matches_nothing():
    assert work_has_author({"title": "t"}, "A1") is False
    assert work_has_author({"authorships": []}, "A1") is False


def test_nothing_matches_without_an_id():
    """A collaborator OpenAlex never gave an ID for must not quietly
    match every paper that is also missing one."""
    assert work_has_author(_work("A1"), None) is False
    assert work_has_author({"authorships": [{"name": "No ID"}]}, None) is False
    assert shared_work_count([_work("A1")], None) == 0


def test_a_missing_work_matches_nothing():
    assert work_has_author(None, "A1") is False


def test_the_shared_count_is_over_the_list_given():
    works = [_work("A1", "A2"), _work("A1"), _work("A1", "A2", "A3")]
    assert shared_work_count(works, "A2") == 2
    assert shared_work_count(works, "A3") == 1
    assert shared_work_count(works, "A9") == 0
    assert shared_work_count([], "A2") == 0


def test_the_name_is_not_what_is_matched():
    """Two spellings, one ID — and one ID spelled two ways is still
    two people."""
    w = {"authorships": [{"openalex_id": "A2", "name": "P. Emsley"}]}
    assert work_has_author(w, "A2") is True
    other = {"authorships": [{"openalex_id": "A7", "name": "P. Emsley"}]}
    assert work_has_author(other, "A2") is False


# ---- the marking itself, on a real page object ------------------------

_display_ok = True
try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk, Adw
    if not Gtk.init_check():
        _display_ok = False
    else:
        Adw.init()
except Exception:
    _display_ok = False

gtk_only = pytest.mark.skipif(
    not _display_ok, reason="no display for GTK tests")


@pytest.fixture
def page():
    from alexandria import author_works
    p = author_works.AuthorPage.__new__(author_works.AuthorPage)
    p._collab_mark = None
    p._collab_chips = {}
    p._find_rows = []
    p._collab_label = Gtk.Label()
    p._collab_row = Gtk.Box()
    for w in (_work("A1", "A2"), _work("A1"), _work("A1", "A2")):
        frame = Gtk.Frame()
        frame._work = w
        p._find_rows.append({"row": frame, "fields": []})
    return p


def _marked(page):
    from alexandria.author_works import _COLLAB_CSS_CLASS
    return [i for i, rec in enumerate(page._find_rows)
            if rec["row"].has_css_class(_COLLAB_CSS_CLASS)]


@gtk_only
def test_marking_lights_up_the_shared_rows_only(page):
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A2", "name": "Cowtan"}

    n = author_works.AuthorPage._apply_collab_mark(page)

    assert n == 2
    assert _marked(page) == [0, 2]


@gtk_only
def test_clearing_the_mark_takes_it_off_every_row(page):
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A2", "name": "Cowtan"}
    author_works.AuthorPage._apply_collab_mark(page)

    page._collab_mark = None
    n = author_works.AuthorPage._apply_collab_mark(page)

    assert n == 0
    assert _marked(page) == []


@gtk_only
def test_a_second_collaborator_replaces_the_first(page):
    """One mark at a time — two in the same channel could not be told
    apart, and the bar can only name one."""
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A2", "name": "Cowtan"}
    author_works.AuthorPage._apply_collab_mark(page)

    page._collab_mark = {"openalex_id": "A3", "name": "Nobody"}
    n = author_works.AuthorPage._apply_collab_mark(page)

    assert n == 0
    assert _marked(page) == []


@gtk_only
def test_the_summary_says_what_was_marked_out_of_what(page):
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A2", "name": "Cowtan", "count": 2}

    author_works.AuthorPage._update_collab_summary(page, 2)

    text = page._collab_label.get_text()
    assert "2 of 3 shown" in text
    assert "Cowtan" in text


@gtk_only
def test_a_career_count_beyond_the_list_is_explained(page):
    """The chip's number is the whole career; the list is only the
    works fetched. Shown side by side with no explanation the pair
    reads as a bug."""
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A2", "name": "Cowtan", "count": 23}

    author_works.AuthorPage._update_collab_summary(page, 2)

    text = page._collab_label.get_text()
    assert "2 of 3 shown" in text
    assert "23 in all" in text


@gtk_only
def test_one_marked_row_reads_as_singular(page):
    from alexandria import author_works
    page._collab_mark = {"openalex_id": "A3", "name": "Solo", "count": 1}
    page._find_rows = page._find_rows[:1]
    page._find_rows[0]["row"]._work = _work("A1", "A3")

    author_works.AuthorPage._update_collab_summary(page, 1)

    assert "1 of 1 shown is with Solo" in page._collab_label.get_text()


# ---- the chip wiring, end to end -------------------------------------

@gtk_only
def test_pressing_a_chip_marks_and_releasing_it_clears(page):
    """Drive the real `toggled` handler, so the wiring between chip,
    mark, summary and bar is covered rather than assumed."""
    from alexandria import author_works
    page.list_box = Gtk.Box()
    chip = Gtk.ToggleButton()
    page._collab_chips = {"A2": chip}
    c = {"openalex_id": "A2", "name": "Cowtan", "count": 2}
    chip.connect(
        "toggled",
        lambda b: author_works.AuthorPage._on_collab_chip_toggled(page, b, c))

    chip.set_active(True)

    assert page._collab_mark["openalex_id"] == "A2"
    assert _marked(page) == [0, 2]
    assert page._collab_row.get_visible() is True

    chip.set_active(False)

    assert page._collab_mark is None
    assert _marked(page) == []
    assert page._collab_row.get_visible() is False


@gtk_only
def test_pressing_a_second_chip_releases_the_first(page):
    from alexandria import author_works
    page.list_box = Gtk.Box()
    first, second = Gtk.ToggleButton(), Gtk.ToggleButton()
    page._collab_chips = {"A2": first, "A3": second}
    for btn, c in ((first, {"openalex_id": "A2", "name": "Cowtan"}),
                   (second, {"openalex_id": "A3", "name": "Third"})):
        btn.connect(
            "toggled",
            lambda b, c=c: author_works.AuthorPage._on_collab_chip_toggled(
                page, b, c))

    first.set_active(True)
    second.set_active(True)

    assert first.get_active() is False, "both chips are pressed"
    assert page._collab_mark["openalex_id"] == "A3"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
