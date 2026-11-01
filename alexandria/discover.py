"""Discover — search OpenAlex from a blank canvas.

Tabs, in the order they are offered:

* **By citation**: first author + year + journal, or a citation
  pasted whole and parsed into those three. What a person usually
  has in hand when they go looking for a paper, so it leads.

* **By author**: name + optional institution + optional ORCID. Returns
  candidate authors with affiliation and top-topic chips. Click an
  author → opens the Authors window (works list with
  per-paper "Add to library" buttons).

* **By topic**: free-text query, optional year-min filter, sort by
  relevance / citations / recency. Returns paper rows; per-row "Add
  to library" + DOI buttons.

* **By title**, **By PDB** accession code, and **Preprints**.

This is the v0 entry point for an empty library — the user can find
something to import without first having any papers in the index.
"""

import re
import threading

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk, Pango

from . import author_works, europepmc, metrics


def open_window(parent, conn):
    """Show a Discover window. `parent` is the BrowserWindow — we hand
    "Add to library" requests back to `parent.add_reference_from_viewer`,
    so that path stays the single ghost-import entry point."""
    win = DiscoverWindow(parent, conn)
    win.present()
    return win


class DiscoverWindow(Adw.Window):
    def __init__(self, parent_window, conn):
        super().__init__()
        self.set_transient_for(parent_window)
        self.parent_window = parent_window
        self.conn = conn
        self.set_title("Discover")
        self.set_default_size(820, 640)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        outer.append(header)

        # ── Mode tabs ─────────────────────────────────────────────
        self.stack = Adw.ViewStack()
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)

        # add_titled_with_icon: Adw.ViewSwitcher always renders a
        # per-page icon, so without one each tab shows the broken-image
        # placeholder. Icons are standard Adwaita symbolics.
        # "By citation" leads, and so is what Discover opens on: a
        # part-remembered citation is the most common thing a person
        # has in hand when they go looking for a paper.
        self.stack.add_titled_with_icon(
            self._build_citation_page(), "citation", "By citation",
            "view-list-symbolic")
        self.stack.add_titled_with_icon(
            self._build_author_page(), "author", "By author",
            "avatar-default-symbolic")
        self.stack.add_titled_with_icon(
            self._build_topic_page(), "topic", "By topic",
            "system-search-symbolic")
        self.stack.add_titled_with_icon(
            self._build_title_page(), "title", "By title",
            "text-x-generic-symbolic")
        self.stack.add_titled_with_icon(
            self._build_pdb_page(), "pdb", "By PDB",
            "applications-science-symbolic")
        self.stack.add_titled_with_icon(
            self._build_preprint_page(), "preprint", "Preprints",
            "document-open-recent-symbolic")

        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        outer.append(self.stack)
        self.set_content(outer)

    # =========================================================
    # By author
    # =========================================================

    def _build_author_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        # Search controls.
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._a_name = Gtk.Entry()
        self._a_inst = Gtk.Entry()
        self._a_orcid = Gtk.Entry()
        controls.append(_form_row("Name",        self._a_name))
        controls.append(_form_row("Institution", self._a_inst))
        controls.append(_form_row("ORCID",       self._a_orcid))
        self._a_name.set_placeholder_text("e.g. William B. Smith")
        self._a_inst.set_placeholder_text(
            "optional — e.g. Stanford  (resolved to top-matching institution)")
        self._a_orcid.set_placeholder_text(
            "optional fast-path — e.g. 0000-0002-1825-0097")

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._a_search_btn = Gtk.Button(label="Search OpenAlex")
        self._a_search_btn.add_css_class("suggested-action")
        self._a_search_btn.connect("clicked", self._on_author_search)
        self._a_show_stubs = Gtk.CheckButton(
            label="Show authors with 0 works")
        self._a_show_stubs.set_active(False)
        self._a_show_stubs.connect(
            "toggled", lambda _b: self._render_authors())
        btn_row.append(self._a_search_btn)
        btn_row.append(self._a_show_stubs)
        controls.append(btn_row)

        for entry in (self._a_name, self._a_inst, self._a_orcid):
            entry.connect("activate", self._on_author_search)

        box.append(controls)

        self._a_status = Gtk.Label(xalign=0.0)
        box.append(self._a_status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._a_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._a_results_box)
        box.append(scrolled)

        # Last raw result list (unfiltered) — re-rendered when the
        # "show stubs" toggle flips so we don't re-hit the network.
        self._a_last_results = []
        self._a_last_query = None
        return box

    def _on_author_search(self, _btn):
        name = (self._a_name.get_text() or "").strip()
        inst = (self._a_inst.get_text() or "").strip() or None
        orcid = (self._a_orcid.get_text() or "").strip() or None
        if not (name or orcid):
            self._a_status.set_text("Enter a name or an ORCID.")
            return
        self._a_status.set_text("Searching OpenAlex…")
        self._a_search_btn.set_sensitive(False)
        self._clear_box(self._a_results_box)
        self._a_last_query = (name, inst, orcid)

        def _do():
            try:
                rows = metrics.search_authors(
                    name=name, institution=inst, orcid=orcid, limit=20)
            except Exception as e:
                rows = []
                err = str(e)
            else:
                err = None
            GLib.idle_add(self._after_author_search, rows, err)

        threading.Thread(target=_do, daemon=True).start()

    def _after_author_search(self, rows, err):
        self._a_search_btn.set_sensitive(True)
        if err:
            self._a_status.set_markup(
                "<span foreground='#cc3333'>Search failed: {}</span>".format(
                    GLib.markup_escape_text(err)))
            return False
        self._a_last_results = rows
        self._render_authors()
        return False

    def _render_authors(self):
        self._clear_box(self._a_results_box)
        rows = self._a_last_results
        show_stubs = self._a_show_stubs.get_active()
        visible = [r for r in rows if show_stubs or (r.get("works_count") or 0) > 0]

        # Status line: matched-institution context + counts.
        bits = []
        if rows and rows[0].get("matched_institution"):
            mi = rows[0]["matched_institution"]
            bits.append("institution resolved to <b>{}</b>".format(
                GLib.markup_escape_text(mi.get("display_name") or "?")))
        if not rows:
            bits.append("no matches")
        else:
            hidden = len(rows) - len(visible)
            bits.append("{} match{}".format(
                len(visible), "" if len(visible) == 1 else "es"))
            if hidden and not show_stubs:
                bits.append(
                    "<span alpha='65%'>({} stub record{} hidden)</span>".format(
                        hidden, "" if hidden == 1 else "s"))
        self._a_status.set_markup("<small>" + " · ".join(bits) + "</small>")

        for r in visible:
            self._a_results_box.append(self._build_author_row(r))

    def _build_author_row(self, r):
        """Build one author result row. The whole row is a button —
        click anywhere on it to open the author-works window. A
        'go-next' chevron on the right makes the affordance obvious;
        the row hover-highlights so it doesn't look static."""
        outer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(8)
        outer.set_margin_bottom(8)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)

        # Name (bold) + ORCID chip.
        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        from .browse import _title_color
        nm = Gtk.Label(xalign=0.0)
        nm.set_markup("<span foreground='{}'><b>{}</b></span>".format(
            _title_color(self),
            GLib.markup_escape_text(r.get("display_name") or "(unnamed)")))
        name_row.append(nm)
        if r.get("orcid"):
            orcid_lbl = Gtk.Label()
            orcid_lbl.set_markup(
                "<small><span alpha='65%'>ORCID {}</span></small>".format(
                    GLib.markup_escape_text(r["orcid"])))
            name_row.append(orcid_lbl)
        info.append(name_row)

        # Institution line.
        inst = r.get("last_known_institution") or "(no recent affiliation)"
        meta = Gtk.Label(xalign=0.0)
        meta.set_wrap(True)
        meta.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        meta.set_max_width_chars(70)
        meta.set_markup(
            "<small><span alpha='75%'>{}</span></small>".format(
                GLib.markup_escape_text(inst)))
        info.append(meta)

        # Stats + topic chip.
        stats_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        stats = Gtk.Label(xalign=0.0)
        stats.set_markup(
            "<small>{} works · cited {}x</small>".format(
                r.get("works_count") or 0, r.get("cited_by_count") or 0))
        stats_row.append(stats)
        if r.get("top_topic"):
            chip = Gtk.Label()
            # Mid-purple — the original `#5a2a82` was rich on light
            # backgrounds but unreadable on Adwaita dark. A brighter
            # tone holds against both extremes.
            chip.set_markup(
                "<small><span foreground='#a06acc'>★ {}</span></small>".format(
                    GLib.markup_escape_text(r["top_topic"])))
            stats_row.append(chip)
        info.append(stats_row)

        outer.append(info)

        # Affordance: chevron + label so it's obvious the row is
        # clickable, not just informational.
        right = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        right.set_valign(Gtk.Align.CENTER)
        right.append(Gtk.Label(label="Show works"))
        right.append(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        outer.append(right)

        # Whole-row button: click anywhere to drill in.
        btn = Gtk.Button()
        btn.add_css_class("flat")
        btn.set_child(outer)
        btn.set_tooltip_text(
            "Open papers by " + (r.get("display_name") or "this author"))
        btn.connect(
            "clicked", lambda _b, rr=r: self._open_author_works(rr))
        return btn

    def _open_author_works(self, r):
        """Hand off to the Authors window via author_works.open_window. We
        synthesise the authorship dict shape that author_works.open_window
        expects."""
        authorship = {
            "name": r.get("display_name"),
            "orcid": r.get("orcid"),
            "openalex_id": r.get("openalex_id"),
        }
        author_works.open_window(self.parent_window, self.conn, authorship)

    # =========================================================
    # People in these results
    # =========================================================

    def _people_strip(self):
        """A row of names above a result list: who recurs across the
        whole set of hits.

        "By topic" and "By title" are often a way of finding a
        *person* rather than a paper, and that question is answered by
        the results taken together, not by any one of them — reading
        it off the rows means reading all twenty-five. So it is worth
        asking separately, and it costs no request: the authorships
        come back with the search. See `metrics.top_people_in_works`.

        Returns `(box, header_label, chip_flowbox)`; the box starts
        hidden, because before a search it has nothing to say."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        header = Gtk.Label(xalign=0.0)
        chips = Gtk.FlowBox()
        chips.set_selection_mode(Gtk.SelectionMode.NONE)
        chips.set_max_children_per_line(6)
        chips.set_row_spacing(2)
        chips.set_column_spacing(4)
        box.append(header)
        box.append(chips)
        box.set_visible(False)
        return box, header, chips

    def _render_people(self, strip, header, chips, rows, sort):
        """Fill a `_people_strip` from a set of search results.

        When nobody recurs there is nothing to rank, and that is a
        real outcome — a search can turn up twenty papers by twenty
        groups. Measured 2026-10-20, though, it is also what **sorting
        by citations reliably produces**: under `sort="cited"` the top
        25 for "protein structure prediction deep learning" and for
        "single molecule FRET kinetics" had *no* author on two
        results, where the same queries by relevance gave 8 and 7.
        Landmark papers are landmarks from different groups; it is the
        relevance ranking that clusters on the people currently
        working on the phrase.

        Since "Most cited" is this tab's default, silence there would
        read as a feature that does not work. So say it, and say what
        to do about it — but only when there is something to do:
        under relevance the advice would be noise."""
        self._clear_box(chips)
        people = metrics.top_people_in_works(rows)
        if not people:
            if rows and sort != "relevance":
                header.set_markup(
                    "<small><span alpha='70%'>No author appears on more "
                    "than one of these {} — try sorting by Relevance to "
                    "see who works on this.</span></small>".format(
                        len(rows)))
                strip.set_visible(True)
            else:
                strip.set_visible(False)
            return
        header.set_markup(
            "<small><span alpha='70%'>People in these results — "
            "on {} or more of {}</span></small>".format(
                metrics.PEOPLE_MIN_RESULTS, len(rows)))
        for p in people:
            btn = Gtk.Button()
            lbl = Gtk.Label()
            lbl.set_markup("<small>{}  ({})</small>".format(
                GLib.markup_escape_text(p["name"] or "(unnamed)"),
                p["count"]))
            btn.set_child(lbl)
            btn.add_css_class("flat")
            btn.set_tooltip_text(
                "Open the author page for {} — on {} of these {} "
                "results".format(p["name"] or "this author", p["count"],
                                 len(rows)))
            btn.connect(
                "clicked",
                lambda _b, pp=p: self._open_author_works({
                    "display_name": pp["name"],
                    "orcid": pp.get("orcid"),
                    "openalex_id": pp.get("openalex_id"),
                }))
            chips.append(btn)
        strip.set_visible(True)

    # =========================================================
    # By topic
    # =========================================================

    def _build_topic_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._t_query = Gtk.Entry()
        controls.append(_form_row("Query", self._t_query))
        self._t_query.set_placeholder_text(
            "e.g. antibiotic resistance, glycogen branching enzyme, …")

        opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        opts.append(Gtk.Label(label="Year ≥"))
        self._t_year = Gtk.Entry()
        self._t_year.set_max_length(4)
        self._t_year.set_width_chars(5)
        self._t_year.set_placeholder_text("(any)")
        opts.append(self._t_year)
        opts.append(Gtk.Label(label="  Sort"))
        sl = Gtk.StringList()
        for label in ("Relevance", "Most cited", "Most recent"):
            sl.append(label)
        self._t_sort = Gtk.DropDown(model=sl)
        self._t_sort.set_selected(1)   # Most cited — usually most useful default
        opts.append(self._t_sort)
        controls.append(opts)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._t_search_btn = Gtk.Button(label="Search OpenAlex")
        self._t_search_btn.add_css_class("suggested-action")
        self._t_search_btn.connect("clicked", self._on_topic_search)
        btn_row.append(self._t_search_btn)
        controls.append(btn_row)

        self._t_query.connect("activate", self._on_topic_search)

        box.append(controls)

        self._t_status = Gtk.Label(xalign=0.0)
        box.append(self._t_status)

        (self._t_people, self._t_people_header,
         self._t_people_chips) = self._people_strip()
        box.append(self._t_people)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._t_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._t_results_box)
        box.append(scrolled)
        return box

    def _on_topic_search(self, _btn):
        query = (self._t_query.get_text() or "").strip()
        if not query:
            self._t_status.set_text("Enter a query.")
            return
        year_text = (self._t_year.get_text() or "").strip()
        year_min = None
        if year_text:
            try:
                year_min = int(year_text)
            except ValueError:
                self._t_status.set_text("Year must be a number.")
                return
        sort = _sort_of(self._t_sort)

        self._t_status.set_text("Searching OpenAlex…")
        self._t_search_btn.set_sensitive(False)
        self._clear_box(self._t_results_box)
        self._t_people.set_visible(False)

        def _do():
            try:
                rows = metrics.search_works(
                    query=query, limit=25, sort=sort, year_min=year_min)
            except Exception as e:
                rows = []
                err = str(e)
            else:
                err = None
            GLib.idle_add(self._after_topic_search, rows, err)

        threading.Thread(target=_do, daemon=True).start()

    def _after_topic_search(self, rows, err):
        self._t_search_btn.set_sensitive(True)
        if err:
            self._t_status.set_markup(
                "<span foreground='#cc3333'>Search failed: {}</span>".format(
                    GLib.markup_escape_text(err)))
            return False
        if not rows:
            self._t_status.set_text("No results.")
            return False
        self._t_status.set_markup(
            "<small>{} result{}</small>".format(
                len(rows), "" if len(rows) == 1 else "s"))
        self._render_people(self._t_people, self._t_people_header,
                            self._t_people_chips, rows,
                            _sort_of(self._t_sort))
        existing = self.parent_window._existing_dois_set()
        for r in rows:
            self._t_results_box.append(self._build_work_row(r, existing))
        return False

    # =========================================================
    # By title
    # =========================================================

    def _build_title_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._ti_query = Gtk.Entry()
        controls.append(_form_row("Title", self._ti_query))
        self._ti_query.set_placeholder_text(
            "e.g. AUSPEX graphical tool for X-ray diffraction "
            "(full or partial title)")
        self._ti_author = Gtk.Entry()
        controls.append(_form_row("Author", self._ti_author))
        self._ti_author.set_placeholder_text(
            "optional — e.g. Thorn  (any author on the paper, "
            "not just the first)")

        opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        opts.append(Gtk.Label(label="Year ≥"))
        self._ti_year = Gtk.Entry()
        self._ti_year.set_max_length(4)
        self._ti_year.set_width_chars(5)
        self._ti_year.set_placeholder_text("(any)")
        opts.append(self._ti_year)
        opts.append(Gtk.Label(label="  Sort"))
        sl = Gtk.StringList()
        for label in ("Relevance", "Most cited", "Most recent"):
            sl.append(label)
        self._ti_sort = Gtk.DropDown(model=sl)
        # Title queries usually want the closest match by relevance,
        # not "most cited paper that mentions these words."
        self._ti_sort.set_selected(0)
        opts.append(self._ti_sort)
        controls.append(opts)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._ti_search_btn = Gtk.Button(label="Search OpenAlex")
        self._ti_search_btn.add_css_class("suggested-action")
        self._ti_search_btn.connect("clicked", self._on_title_search)
        btn_row.append(self._ti_search_btn)
        controls.append(btn_row)

        for entry in (self._ti_query, self._ti_author):
            entry.connect("activate", self._on_title_search)

        box.append(controls)

        self._ti_status = Gtk.Label(xalign=0.0)
        box.append(self._ti_status)

        (self._ti_people, self._ti_people_header,
         self._ti_people_chips) = self._people_strip()
        box.append(self._ti_people)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._ti_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._ti_results_box)
        box.append(scrolled)
        return box

    def _on_title_search(self, _btn):
        query = (self._ti_query.get_text() or "").strip()
        if not query:
            self._ti_status.set_text("Enter a title (or part of one).")
            return
        author = (self._ti_author.get_text() or "").strip() or None
        year_text = (self._ti_year.get_text() or "").strip()
        year_min = None
        if year_text:
            try:
                year_min = int(year_text)
            except ValueError:
                self._ti_status.set_text("Year must be a number.")
                return
        sort = _sort_of(self._ti_sort)

        self._ti_status.set_text("Searching OpenAlex…")
        self._ti_search_btn.set_sensitive(False)
        self._clear_box(self._ti_results_box)
        self._ti_people.set_visible(False)

        def _do():
            try:
                rows = metrics.search_works(
                    query=query, limit=20, sort=sort,
                    year_min=year_min, search_field="title",
                    author=author)
            except Exception as e:
                rows = []
                err = str(e)
            else:
                err = None
            GLib.idle_add(self._after_title_search, rows, err)

        threading.Thread(target=_do, daemon=True).start()

    def _after_title_search(self, rows, err):
        self._ti_search_btn.set_sensitive(True)
        if err:
            self._ti_status.set_markup(
                "<span foreground='#cc3333'>Search failed: {}</span>".format(
                    GLib.markup_escape_text(err)))
            return False
        if not rows:
            # The author box is the usual culprit for a title that
            # ought to match — OpenAlex matches the name as printed
            # on the paper, so an initial or a spelling variant can
            # exclude the very paper being looked for.
            if (self._ti_author.get_text() or "").strip():
                self._ti_status.set_text(
                    "No results — try clearing the Author box.")
            else:
                self._ti_status.set_text("No results.")
            return False
        self._ti_status.set_markup(
            "<small>{} result{}</small>".format(
                len(rows), "" if len(rows) == 1 else "s"))
        self._render_people(self._ti_people, self._ti_people_header,
                            self._ti_people_chips, rows,
                            _sort_of(self._ti_sort))
        existing = self.parent_window._existing_dois_set()
        for r in rows:
            self._ti_results_box.append(self._build_work_row(r, existing))
        return False

    # =========================================================
    # By citation — first author / year / journal, no title
    # =========================================================

    def _build_citation_page(self):
        """Look a paper up from what a citation actually gives you.

        The machinery has been here since September —
        `metrics.find_citation_candidates`, which does the journal-
        abbreviation expansion and the exact-year-then-±1-then-any
        ladder — but the only door to it was the Edit-metadata dialog
        of a paper already in the library. That is the wrong way
        round: the case for this is a reference you do *not* have.

        Two ways in, because a citation arrives in two forms. Pasted
        whole, from an email or a talk, it goes in the top box and is
        parsed. Read off a page, it goes straight into the three
        fields. The parse fills those same fields rather than
        searching behind them, so its interpretation is visible and
        correctable — a misread surname is otherwise indistinguishable
        from a paper that isn't there."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        self._ci_paste = Gtk.Entry()
        self._ci_paste.set_placeholder_text(
            "optional — paste a citation, e.g. Jones et al., "
            "J. Mol. Biol., 1995")
        controls.append(_form_row("Citation", self._ci_paste))

        fields = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._ci_surname = Gtk.Entry()
        self._ci_surname.set_placeholder_text("Jones")
        self._ci_surname.set_hexpand(True)
        fields.append(_form_row("First author", self._ci_surname))
        self._ci_year = Gtk.Entry()
        self._ci_year.set_max_length(4)
        self._ci_year.set_width_chars(5)
        self._ci_year.set_placeholder_text("(any)")
        year_lbl = Gtk.Label(label="Year")
        year_lbl.set_xalign(1.0)
        fields.append(year_lbl)
        fields.append(self._ci_year)
        controls.append(fields)

        self._ci_journal = Gtk.Entry()
        self._ci_journal.set_placeholder_text(
            "optional — JMB, J. Mol. Biol. and the full name all work")
        controls.append(_form_row("Journal", self._ci_journal))

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._ci_search_btn = Gtk.Button(label="Search OpenAlex")
        self._ci_search_btn.add_css_class("suggested-action")
        self._ci_search_btn.connect("clicked", self._on_citation_search)
        btn_row.append(self._ci_search_btn)
        controls.append(btn_row)

        # Enter in the paste box parses *and* searches: the fields it
        # fills are right in view, so a bad parse is seen at once.
        self._ci_paste.connect("activate", self._on_citation_paste)
        self._ci_paste.connect("changed", self._on_citation_paste_changed)
        for entry in (self._ci_surname, self._ci_year, self._ci_journal):
            entry.connect("activate", self._on_citation_search)

        box.append(controls)

        self._ci_status = Gtk.Label(xalign=0.0)
        self._ci_status.set_wrap(True)
        box.append(self._ci_status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._ci_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._ci_results_box)
        box.append(scrolled)
        return box

    def _on_citation_paste_changed(self, entry):
        """Parse as it is typed, so the three fields track the box.

        Only ever *fills* — a field the user has edited by hand is
        left alone, because correcting the parse is the point of
        showing it."""
        text = (entry.get_text() or "").strip()
        if not text:
            return
        hint = metrics.parse_citation_hint(text)
        for widget, value in ((self._ci_surname, hint.get("surname")),
                              (self._ci_year, hint.get("year")),
                              (self._ci_journal, hint.get("journal"))):
            if value and not _is_hand_edited(widget):
                _fill(widget, str(value))

    def _on_citation_paste(self, _entry):
        self._on_citation_paste_changed(self._ci_paste)
        self._on_citation_search(None)

    def _on_citation_search(self, _btn):
        surname = (self._ci_surname.get_text() or "").strip()
        if not surname:
            self._ci_status.set_text(
                "A first-author surname is the one thing this needs.")
            return
        journal = (self._ci_journal.get_text() or "").strip() or None
        year_text = (self._ci_year.get_text() or "").strip()
        year = None
        if year_text:
            try:
                year = int(year_text)
            except ValueError:
                self._ci_status.set_text("Year must be a number.")
                return

        self._ci_status.set_text("Searching OpenAlex: {} / {} / {}…".format(
            surname, journal or "any journal", year or "any year"))
        self._ci_search_btn.set_sensitive(False)
        self._clear_box(self._ci_results_box)

        def _do():
            try:
                mode, cands = metrics.find_citation_candidates(
                    surname, year, journal)
            except Exception as e:
                GLib.idle_add(self._after_citation_search,
                              None, [], str(e))
                return
            GLib.idle_add(self._after_citation_search, mode, cands, None)

        threading.Thread(target=_do, daemon=True).start()

    # What the year ladder settled on, in words. A result found only
    # after the year was relaxed is a weaker answer than one found on
    # the year as cited, and the user is the one who knows whether
    # that matters.
    _YEAR_MODE_NOTE = {
        "exact": "",
        "minus1": " — nothing in that exact year, so the year before "
                  "is included (online-first publication runs that way)",
        "none": " — nothing in that year, so the year was dropped",
    }

    def _after_citation_search(self, mode, cands, err):
        self._ci_search_btn.set_sensitive(True)
        if err:
            self._ci_status.set_markup(
                "<span foreground='#cc3333'>Search failed: {}</span>".format(
                    GLib.markup_escape_text(err)))
            return False
        if not cands:
            self._ci_status.set_text(
                "Nothing found. OpenAlex matches the author name as "
                "printed on the paper, so a spelling variant can hide "
                "it — try without the journal, or without the year.")
            return False
        note = self._YEAR_MODE_NOTE.get(mode or "none", "")
        self._ci_status.set_markup(
            "<small>{} candidate{}, best first{}</small>".format(
                len(cands), "" if len(cands) == 1 else "s",
                GLib.markup_escape_text(note)))
        existing = self.parent_window._existing_dois_set()
        for c in cands:
            self._ci_results_box.append(
                self._build_work_row(_as_work_row(c), existing))
        return False

    # =========================================================
    # By PDB accession code
    # =========================================================

    def _build_pdb_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._pdb_query = Gtk.Entry()
        self._pdb_query.set_placeholder_text("e.g. 4hhb")
        self._pdb_query.set_max_length(4)
        self._pdb_query.set_width_chars(6)
        controls.append(_form_row("PDB code", self._pdb_query))

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pdb_search_btn = Gtk.Button(label="Search PDBe")
        self._pdb_search_btn.add_css_class("suggested-action")
        self._pdb_search_btn.connect("clicked", self._on_pdb_search)
        btn_row.append(self._pdb_search_btn)
        controls.append(btn_row)

        self._pdb_query.connect("activate", self._on_pdb_search)

        box.append(controls)

        self._pdb_status = Gtk.Label(xalign=0.0)
        box.append(self._pdb_status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._pdb_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._pdb_results_box)
        box.append(scrolled)
        return box

    def _on_pdb_search(self, _btn):
        code = (self._pdb_query.get_text() or "").strip().lower()
        if not re.fullmatch(r"[0-9][a-z0-9]{3}", code):
            self._pdb_status.set_text(
                "Enter a 4-character PDB code (e.g. 4hhb).")
            return

        self._pdb_status.set_text("Looking up PDBe…")
        self._pdb_search_btn.set_sensitive(False)
        self._clear_box(self._pdb_results_box)

        def _do():
            err = None
            rows = []
            n_skipped = 0
            try:
                pubs = metrics.fetch_pdb_publications(code)
                for p in pubs:
                    if not p.get("doi"):
                        # Add path keys on DOI; show in the skip count.
                        n_skipped += 1
                        continue
                    # OpenAlex lookup gives citations/OA badge/auto-PDF
                    # on Add; fall back to the PDBe row if OpenAlex
                    # doesn't have this DOI.
                    oa = metrics.fetch_work_by_doi(p["doi"])
                    rows.append(oa or {
                        "doi": p["doi"],
                        "title": p["title"],
                        "year": p["year"],
                        "journal": p["journal"],
                        "first_author": p["first_author"],
                        "last_author": p["last_author"],
                        "authors": p["authors"],
                        "citations": 0,
                        "is_oa": False,
                        "oa_url": None,
                    })
            except Exception as e:
                err = str(e)
            GLib.idle_add(self._after_pdb_search, rows, n_skipped, err)

        threading.Thread(target=_do, daemon=True).start()

    def _after_pdb_search(self, rows, n_skipped, err):
        self._pdb_search_btn.set_sensitive(True)
        if err:
            self._pdb_status.set_markup(
                "<span foreground='#cc3333'>Lookup failed: {}</span>".format(
                    GLib.markup_escape_text(err)))
            return False
        if not rows and not n_skipped:
            self._pdb_status.set_text("No publications found for that code.")
            return False
        msg = "{} result{}".format(len(rows), "" if len(rows) == 1 else "s")
        if n_skipped:
            msg += " ({} skipped: no DOI)".format(n_skipped)
        self._pdb_status.set_markup("<small>{}</small>".format(msg))
        existing = self.parent_window._existing_dois_set()
        for r in rows:
            self._pdb_results_box.append(self._build_work_row(r, existing))
        return False

    # =========================================================
    # Shared work-row (topic + title results)
    # =========================================================

    # =========================================================
    # Preprints (Europe PMC)
    # =========================================================

    def _build_preprint_page(self):
        """Preprint search, which the other tabs cannot do: OpenAlex
        is late on preprints and sometimes never indexes them, while
        Europe PMC carries bioRxiv and medRxiv directly and needs no
        key."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._p_query = Gtk.Entry()
        self._p_query.set_placeholder_text(
            'e.g. cryo-EM "model building" — quotes keep a phrase whole')
        controls.append(_form_row("Abstract contains", self._p_query))

        opts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        opts.append(Gtk.Label(label="Server"))
        sl = Gtk.StringList()
        for label in ("Any", ) + europepmc.PUBLISHERS:
            sl.append(label)
        self._p_publisher = Gtk.DropDown(model=sl)
        self._p_publisher.set_selected(1)      # bioRxiv
        opts.append(self._p_publisher)
        opts.append(Gtk.Label(label="  Posted since"))
        self._p_since = Gtk.Entry()
        self._p_since.set_max_length(10)
        self._p_since.set_width_chars(11)
        self._p_since.set_placeholder_text("YYYY-MM-DD")
        opts.append(self._p_since)
        controls.append(opts)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._p_search_btn = Gtk.Button(label="Search Europe PMC")
        self._p_search_btn.add_css_class("suggested-action")
        self._p_search_btn.connect("clicked", self._on_preprint_search)
        btn_row.append(self._p_search_btn)
        controls.append(btn_row)
        self._p_query.connect("activate", self._on_preprint_search)
        box.append(controls)

        self._p_status = Gtk.Label(xalign=0.0)
        box.append(self._p_status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        self._p_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scrolled.set_child(self._p_results_box)
        box.append(scrolled)
        return box

    def _on_preprint_search(self, _btn):
        query = (self._p_query.get_text() or "").strip()
        if not query:
            self._p_status.set_text("Enter something to search for.")
            return
        idx = self._p_publisher.get_selected()
        publisher = (None if idx == 0
                     else europepmc.PUBLISHERS[idx - 1])
        since = (self._p_since.get_text() or "").strip() or None

        self._p_status.set_text("Searching Europe PMC…")
        self._p_search_btn.set_sensitive(False)
        self._clear_box(self._p_results_box)

        def _do():
            rows = europepmc.search_preprints(
                query, publisher=publisher, since=since, limit=25)
            GLib.idle_add(self._after_preprint_search, rows)

        threading.Thread(target=_do, daemon=True).start()

    def _after_preprint_search(self, rows):
        self._p_search_btn.set_sensitive(True)
        if not rows:
            self._p_status.set_text(
                "No preprints matched. Every term has to appear in the "
                "abstract.")
            return False
        self._p_status.set_markup(
            "<small>{} preprint{}, newest first</small>".format(
                len(rows), "" if len(rows) == 1 else "s"))
        existing = self.parent_window._existing_dois_set()
        for r in rows:
            self._p_results_box.append(self._build_work_row(r, existing))
        return False

    def _build_work_row(self, r, existing_dois):
        """Reuse the parent window's `_build_related_row` for shape
        consistency, then prepend an "Add to library" button."""
        # The base row already has DOI button + in-library chip.
        base = self.parent_window._build_related_row(
            r, existing_dois, prefer_date=False, show_citations=True)
        # Extract its inner Box and append our Add button on the right.
        inner = base.get_child()   # Gtk.Box (info | right)
        # Stick an "Add" button at the very right.
        if not (r.get("doi") and r["doi"].lower() in existing_dois):
            add_btn = Gtk.Button(label="Add")
            add_btn.add_css_class("flat")
            add_btn.set_tooltip_text(
                "Import as a ghost (metadata only) — try Open Access PDF "
                "fetch separately if available.")
            add_btn.connect(
                "clicked", lambda _b, rr=r, btn=None: self._on_add_work(rr, _b))
            # Append to the right column (last child of inner).
            right = inner.get_last_child()
            right.append(add_btn)
        return base

    def _on_add_work(self, r, btn):
        """Build a BibTeX-shape dict from the OpenAlex work and route
        through the parent window's existing ghost-import path."""
        first = r.get("first_author") or ""
        title = (r.get("title") or "untitled").strip()
        first_word = (title.split() or ["paper"])[0].lower()
        # Sanitise into a portable bibtex key.
        import re
        safe = re.sub(r"[^A-Za-z0-9]", "", first.split()[-1] if first else "")
        key_year = str(r.get("year") or "")
        bibtex_key = (safe.lower() + key_year + first_word) or "openalex"
        br = {
            "title":   r.get("title"),
            "authors": list(r.get("authors") or []),
            "year":    r.get("year"),
            "journal": r.get("journal"),
            "doi":     r.get("doi"),
            "bibtex_key":  bibtex_key,
            "bibtex_type": "article",
            "bibtex_extra": {},
            "file": None,
        }
        also_get_pdf = bool(r.get("is_oa") and r.get("oa_url"))
        btn.set_sensitive(False)
        btn.set_label("Adding…")

        def on_done(success, message, label=None):
            # Keep the button disabled while the PDF fetch is still in
            # flight ("Fetching PDF…"); re-enabling only on a terminal
            # state avoids a double-add.
            terminal = label != "Fetching PDF…"
            btn.set_sensitive(terminal)
            btn.set_label(label or ("Added" if success else "Failed"))
            self._t_status.set_text(message)
        self.parent_window.add_reference_from_viewer(
            br, also_get_pdf, on_done)

    # =========================================================
    # Helpers
    # =========================================================

    def _clear_box(self, box):
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt


_SORTS = ("relevance", "cited", "recent")


def _sort_of(dropdown):
    """Which sort a "Relevance / Most cited / Most recent" dropdown
    is on. Two tabs have one of these and both the search and the
    people strip need to know, so the index-to-key mapping lives
    here rather than being written out at each of the four sites."""
    return _SORTS[max(0, min(dropdown.get_selected(), len(_SORTS) - 1))]


def _fill(entry, text):
    """Set an entry's text as the parser, remembering what was put
    there — see `_is_hand_edited`."""
    entry.set_text(text)
    entry._parser_wrote = text


def _is_hand_edited(entry):
    """Has the user changed this field since the parser last filled
    it? Then the parser must leave it alone: correcting a misread is
    the reason the fields are shown at all.

    Compares the text rather than watching the `changed` signal,
    because `Gtk.Entry.set_text` deletes and then inserts — two
    emissions, the first with an empty box — so a signal-based flag
    cannot tell the parser's own write from a user clearing the
    field. An empty field is never "hand-edited": there is nothing
    there to protect."""
    current = entry.get_text()
    if not current:
        return False
    return current != getattr(entry, "_parser_wrote", None)


def _as_work_row(cand):
    """A `find_citation_candidates` candidate in the shape
    `_build_related_row` reads. The two differ in one key —
    `cited_by_count` against `citations` — which is enough to make
    every candidate look uncited."""
    row = dict(cand)
    row["citations"] = cand.get("cited_by_count") or 0
    return row


def _form_row(label, entry):
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    lbl = Gtk.Label(label=label)
    lbl.set_xalign(1.0)
    lbl.set_width_chars(11)
    row.append(lbl)
    entry.set_hexpand(True)
    row.append(entry)
    return row
