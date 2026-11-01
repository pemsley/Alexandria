"""Getting to the *author* from a search result.

Asked for 2026-10-20: in Discover's "By topic" and "By title" tabs
Paul is often looking for a person, and the only route to the Author
page ran through importing a paper he did not want, opening it, and
clicking an author on the card.

The identifiers were already in the bytes we fetch — `search_works`
asks OpenAlex for `authorships` and then kept only the display
names — so both halves of the fix cost no extra request:

  * each result row's author line becomes the click target for the
    same authors popover the library card uses, every name a button
    to that author's page;
  * a strip above the list names who recurs across the whole result
    set, which answers "who works on this?" without reading all
    twenty-five rows.

Measured 2026-10-20 over three 25-result topic searches: 90-107
distinct authors per search, of whom only 7-24 appear on two results
or more. Hence the `>= 2` threshold — appearing once is not evidence
— and hence a cap, because a broad topic would otherwise spend the
whole strip.
"""

import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from alexandria import metrics

try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Gtk
    _display_ok = bool(Gtk.init_check())
except Exception:
    _display_ok = False

gtk_only = pytest.mark.skipif(not _display_ok,
                              reason="no display for GTK tests")


def _work(*author_ids, orcids=None):
    """A raw OpenAlex work record with these author ids."""
    orcids = orcids or {}
    return {
        "id": "https://openalex.org/W1",
        "authorships": [
            {
                "author_position": ("first" if i == 0 else "middle"),
                "author": {
                    "id": "https://openalex.org/" + a,
                    "display_name": "Author " + a,
                    "orcid": orcids.get(a),
                },
                "institutions": [{"display_name": "Somewhere"}],
            }
            for i, a in enumerate(author_ids)
        ],
    }


def _row(*author_ids, **kw):
    """A `search_works`-shaped row with these author ids."""
    ashes = [{"name": kw.get("names", {}).get(a, "Author " + a),
              "openalex_id": a,
              "orcid": kw.get("orcids", {}).get(a),
              "position": "middle"}
             for a in author_ids]
    return {"title": "t", "authorships": ashes}


# ---- the identifiers survive the trip --------------------------------

def test_an_authorship_keeps_the_identifiers_not_just_the_name():
    """A person is an `openalex_id`. Keeping only `display_name`, as
    `search_works` used to, throws away the one thing the Authors
    window needs to open on."""
    ashes, names = metrics._openalex_authorships(
        _work("A1", "A2", orcids={"A1": "https://orcid.org/0000-1"}))

    assert names == ["Author A1", "Author A2"]
    assert ashes[0]["openalex_id"] == "A1"
    assert ashes[0]["orcid"] == "0000-1"
    assert ashes[0]["position"] == "first"
    assert ashes[0]["institution"] == "Somewhere"


def test_an_authorship_with_no_author_block_does_not_explode():
    ashes, names = metrics._openalex_authorships(
        {"authorships": [{}, {"author": {}}]})

    assert names == []
    assert [a["openalex_id"] for a in ashes] == [None, None]


def test_a_search_row_carries_its_authorships(monkeypatch):
    """The end of the wire: what `search_works` hands the UI."""
    monkeypatch.setattr(
        metrics, "_http_get_json",
        lambda *a, **k: {"results": [dict(
            _work("A1", "A2"),
            doi="https://doi.org/10.1/x",
            title="A Paper",
            publication_year=2024,
            cited_by_count=7)]})

    rows = metrics.search_works("anything")

    assert len(rows) == 1
    assert rows[0]["authors"] == ["Author A1", "Author A2"], \
        "the flat names stay, for everything that only prints them"
    assert [a["openalex_id"] for a in rows[0]["authorships"]] == ["A1", "A2"]


# ---- who recurs across the results -----------------------------------

def test_a_person_on_three_results_outranks_one_on_two():
    people = metrics.top_people_in_works([
        _row("A1", "A2"), _row("A1", "A3"), _row("A1", "A2"),
    ])

    assert [(p["openalex_id"], p["count"]) for p in people] == [
        ("A1", 3), ("A2", 2)]


def test_appearing_once_is_not_evidence():
    """90-107 distinct authors come back from a 25-result search. The
    threshold is what makes the strip readable at all."""
    people = metrics.top_people_in_works([_row("A1"), _row("A2")])

    assert people == []


def test_one_paper_is_one_vote_however_often_a_name_is_listed():
    """Counted per result, not per authorship — a person listed twice
    on the same paper has not shown up twice in the field."""
    rows = [_row("A1", "A1", "A1"), _row("A2")]

    assert metrics.top_people_in_works(rows) == []


def test_ties_break_on_name_so_the_order_is_stable():
    """Two searches that find the same people must not shuffle
    them."""
    rows = [_row("A1", "A2"), _row("A1", "A2")]

    names = [p["name"] for p in metrics.top_people_in_works(rows)]

    assert names == sorted(names, key=str.casefold)


def test_the_strip_is_capped():
    """A broad topic would otherwise spend the whole strip. Built as
    three pairs of twenty-author papers, so 60 people reach the
    threshold without any one paper tripping the consortium cap."""
    rows = []
    for chunk in range(3):
        ids = ["A%d" % (chunk * 20 + i) for i in range(20)]
        rows += [_row(*ids), _row(*ids)]

    people = metrics.top_people_in_works(rows, limit=12)

    assert len(people) == 12
    assert all(p["count"] == 2 for p in people)


def test_a_consortium_paper_is_left_out_of_the_ranking():
    """A name on a 200-author collaboration paper is not evidence
    that the person works on the search topic in the sense being
    asked, and two such papers would put a hundred names on the strip
    at once."""
    crowd = ["A%d" % i for i in range(
        metrics.PEOPLE_MAX_AUTHORS_PER_WORK + 1)]
    rows = [_row(*crowd), _row(*crowd), _row("B1", "B2"), _row("B1", "B2")]

    people = metrics.top_people_in_works(rows)

    assert [p["openalex_id"] for p in people] == ["B1", "B2"]


def test_an_orcid_from_a_later_record_is_kept():
    """OpenAlex fills the ORCID on some authorship records and not
    others; the one that has it is the one worth keeping."""
    rows = [_row("A1"), _row("A1", orcids={"A1": "0000-9"})]

    assert metrics.top_people_in_works(rows)[0]["orcid"] == "0000-9"


def test_an_author_with_no_identifier_is_not_offered():
    """A chip that cannot open a page should not be drawn."""
    rows = [{"authorships": [{"name": "Nameless", "openalex_id": None}]}] * 3

    assert metrics.top_people_in_works(rows) == []


# ---- the sort dropdown -----------------------------------------------

@gtk_only
def test_the_sort_dropdown_reader_covers_its_range():
    from alexandria import discover
    sl = Gtk.StringList()
    for label in ("Relevance", "Most cited", "Most recent"):
        sl.append(label)
    dd = Gtk.DropDown(model=sl)

    got = []
    for i in range(3):
        dd.set_selected(i)
        got.append(discover._sort_of(dd))

    assert got == ["relevance", "cited", "recent"]


# ---- the row's author line -------------------------------------------

class _Rows:
    """`_build_related_row` on a stand-in, so a row is built without a
    library window, a parent or a database."""

    def __init__(self):
        from alexandria import browse
        self._build_related_row = types.MethodType(
            browse.BrowserWindow._build_related_row, self)
        self.popped = []

    def _open_authors_popover_for(self, _anchor, authorships):
        self.popped.append(authorships)

    def _navigate_to_doi(self, _doi):
        pass

    def _open_uri_external(self, _uri):
        pass


def _walk(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        for g in _walk(child):
            yield g
        child = child.get_next_sibling()


def _author_button(frame, needle):
    for w in _walk(frame):
        if isinstance(w, Gtk.Button) and isinstance(w.get_child(), Gtk.Label):
            if needle in w.get_child().get_text():
                return w
    return None


@gtk_only
def test_the_author_line_is_a_button_when_there_are_identifiers():
    rows = _Rows()

    frame = rows._build_related_row(
        {"title": "A Paper", "year": 2024, "journal": "Nature",
         "first_author": "Bo Qin", "last_author": "J Smith",
         "authorships": [{"name": "Bo Qin", "openalex_id": "A1"},
                         {"name": "Mid One", "openalex_id": "A2"},
                         {"name": "J Smith", "openalex_id": "A3"}]},
        set())

    btn = _author_button(frame, "Bo Qin")
    assert btn is not None, "the author line should be clickable"
    text = btn.get_child().get_text()
    assert "Bo Qin → J Smith" in text
    assert "(3 authors)" in text, "say how many are behind the caret"
    assert "Nature" in text, "the meta line is not split into two rows"


@gtk_only
def test_clicking_it_hands_over_the_authorships():
    rows = _Rows()
    ashes = [{"name": "Bo Qin", "openalex_id": "A1"},
             {"name": "J Smith", "orcid": "0000-2"}]

    frame = rows._build_related_row(
        {"title": "A Paper", "first_author": "Bo Qin",
         "last_author": "J Smith", "authorships": ashes},
        set())
    _author_button(frame, "Bo Qin").emit("clicked")

    assert rows.popped == [ashes]


@gtk_only
def test_a_name_with_no_identifier_behind_it_is_printed_plainly():
    """Underlining a name and then refusing to open it is worse than
    not offering."""
    rows = _Rows()

    frame = rows._build_related_row(
        {"title": "A Paper", "year": 1953, "journal": "Nature",
         "first_author": "J D Watson", "last_author": "F H C Crick"},
        set())

    assert _author_button(frame, "J D Watson") is None
    assert any(isinstance(w, Gtk.Label)
               and "J D Watson → F H C Crick" in w.get_text()
               for w in _walk(frame))


# ---- the strip on the page -------------------------------------------

class _TopicPage:
    """The topic page's methods on a stand-in."""

    from alexandria import discover as _d
    _build_topic_page = _d.DiscoverWindow._build_topic_page
    _on_topic_search = _d.DiscoverWindow._on_topic_search
    _people_strip = _d.DiscoverWindow._people_strip
    _render_people = _d.DiscoverWindow._render_people
    _clear_box = _d.DiscoverWindow._clear_box
    _after_topic_search = _d.DiscoverWindow._after_topic_search
    del _d

    def __init__(self):
        self.opened = []
        self.parent_window = types.SimpleNamespace(
            _existing_dois_set=lambda: set())
        self.page = self._build_topic_page()

    def _build_work_row(self, r, _existing):
        return Gtk.Label(label=r.get("title") or "")

    def _open_author_works(self, authorship):
        self.opened.append(authorship)

    @property
    def chips(self):
        """The chip buttons, unwrapped from the FlowBoxChild each one
        gets put in when it is appended."""
        out = []
        child = self._t_people_chips.get_first_child()
        while child is not None:
            out.append(child.get_child())
            child = child.get_next_sibling()
        return out

    @property
    def chip_labels(self):
        return [c.get_child().get_text() for c in self.chips]


@gtk_only
def test_the_strip_says_nothing_before_a_search():
    assert _TopicPage()._t_people.get_visible() is False


@gtk_only
def test_a_search_with_recurring_authors_fills_the_strip():
    p = _TopicPage()
    p._t_sort.set_selected(0)

    p._after_topic_search([_row("A1", "A2"), _row("A1", "A3")], None)

    assert p._t_people.get_visible() is True
    assert p.chip_labels == ["Author A1  (2)"]
    assert "2 or more of 2" in p._t_people_header.get_text()


@gtk_only
def test_the_most_cited_sort_with_nobody_recurring_says_so():
    """Measured 2026-10-20: under "Most cited" — this tab's default
    — two of three sample topics had no author on two results, where
    the same queries by relevance gave 8 and 7. Landmark papers are
    landmarks from different groups. Hiding the strip there would read
    as a feature that does not work, so it says what to do."""
    p = _TopicPage()
    p._t_sort.set_selected(1)                 # Most cited

    p._after_topic_search([_row("A1"), _row("A2")], None)

    assert p._t_people.get_visible() is True
    assert p.chips == []
    assert "try sorting by Relevance" in p._t_people_header.get_text()


@gtk_only
def test_under_relevance_an_empty_strip_just_goes_away():
    """There the advice would be noise: relevance is already the
    ranking that clusters on people, and a title search finding
    twenty unrelated papers has no answer to give."""
    p = _TopicPage()
    p._t_sort.set_selected(0)                 # Relevance

    p._after_topic_search([_row("A1"), _row("A2")], None)

    assert p._t_people.get_visible() is False


@gtk_only
def test_the_previous_search_s_people_do_not_linger():
    p = _TopicPage()
    p._t_sort.set_selected(0)
    p._after_topic_search([_row("A1", "A2"), _row("A1", "A3")], None)

    p._after_topic_search([_row("B1", "B2"), _row("B1", "B3")], None)

    assert p.chip_labels == ["Author B1  (2)"]


@gtk_only
def test_a_chip_opens_that_author_s_page_by_identifier():
    p = _TopicPage()
    p._after_topic_search(
        [_row("A1", orcids={"A1": "0000-9"}), _row("A1", "A2")], None)

    p.chips[0].emit("clicked")

    assert p.opened == [{"display_name": "Author A1",
                         "orcid": "0000-9",
                         "openalex_id": "A1"}]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
