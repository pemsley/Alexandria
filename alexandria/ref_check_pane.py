"""The reference check's results pane: a bottom pane listing one row per
reference of a manuscript, each with a verdict chip, a line of evidence
and, dim, the reference as printed. The viewer owns the check itself;
this widget only shows what it is told (start / set_result / finish /
set_busy) and calls back for the rest.

Nothing here prints or logs entry text.
"""

import threading

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import GLib, GObject, Gdk, Gtk, Pango  # noqa: E402

from alexandria import ref_check  # noqa: E402

FILTERS = ("problems", "problems+loose", "all")
_FILTER_LABELS = ("Problems", "Problems and loose matches", "All")

# Summary order, with the wording of each group. An expression of
# concern is a retracted result, counted apart.
_CONCERN = "concern"
_SUMMARY_ORDER = (
    ("ok-exact", "exact"), ("ok-loose", "loose"),
    ("doi-elsewhere", "DOI elsewhere"), ("doi-not-found", "DOI not found"),
    ("not-found", "not found"), ("details-differ", "details differ"),
    ("retracted", "retracted"), (_CONCERN, "concern"),
    ("unchecked", "could not check"), ("not-checked", "not checked"),
)


def _plural(n):
    return "{} reference{}".format(n, "" if n == 1 else "s")


def summary_text(results, total, done, retraction_complete=True):
    if total == 0:
        return "No reference list could be read from this PDF."
    if done < total:
        if done == 0:
            return "Checking {}...".format(_plural(total))
        return "Checking {} ({} done)...".format(_plural(total), done)
    c = ref_check.counts(results)
    c[_CONCERN] = sum(1 for r in results if ref_check.is_concern(r))
    c["retracted"] -= c[_CONCERN]
    groups = ["{} {}".format(c[v], word) for v, word in _SUMMARY_ORDER if c[v]]
    text = "{}: {}".format(_plural(total), ", ".join(groups))
    if not retraction_complete:
        text += " (retraction status from Crossref only)"
    return text


def row_visible(result, mode):
    if mode == "all":
        return True
    if ref_check.is_problem(result) or result.verdict == "unchecked":
        return True
    return mode == "problems+loose" and result.verdict == "ok-loose"


def verdict_label(verdict):
    return ref_check.verdict_label(verdict).upper()


def chip_label(result):
    """The chip's text: the verdict's label, or for a retracted result
    what happened to the paper (RETRACTED, WITHDRAWN, CONCERN, ...)."""
    return ref_check.result_label(result).upper()


def _chip_class(verdict):
    if verdict == "ok-exact":
        return "ref-exact"
    if verdict == "ok-loose":
        return "ref-loose"
    if verdict in ref_check.PROBLEMS:
        return "ref-problem"
    return None


_CSS = """
.ref-chip { padding: 1px 8px; border-radius: 999px; font-size: smaller;
            font-weight: bold; border: 1px solid alpha(currentColor, .3); }
.ref-chip.ref-exact { color: @success_color;
    background: alpha(@success_color, .15); border-color: transparent; }
.ref-chip.ref-loose { color: @warning_color;
    background: alpha(@warning_color, .15); border-color: transparent; }
.ref-chip.ref-problem { color: @error_color;
    background: alpha(@error_color, .15); border-color: transparent; }
"""
_css_installed = False


def _ensure_css():
    """The app has no shared stylesheet; install the chip classes once
    per process. Named colours adapt to light and dark."""
    global _css_installed
    if _css_installed:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(_CSS)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _css_installed = True


def _text_label(text, selectable=False, wrap=True, dim=False, markup=False):
    label = Gtk.Label(xalign=0, wrap=wrap, selectable=selectable)
    if markup:
        label.set_markup(text)
    else:
        label.set_text(text)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if dim:
        label.add_css_class("dim-label")
    return label


def _record_lines(record):
    """Display lines for a record dict (title, authors, year, journal)."""
    lines = []
    if record.get("title"):
        lines.append(record["title"])
    meta = [", ".join(record.get("authors") or []) or None,
            str(record["year"]) if record.get("year") else None,
            record.get("journal")]
    meta = [m for m in meta if m]
    if meta:
        lines.append(" - ".join(meta))
    return lines


def _short_record(record):
    """'Surname, year, title' for the DOI-is line."""
    bits = [record.get("first_author"),
            str(record["year"]) if record.get("year") else None,
            record.get("title")]
    return ", ".join(b for b in bits if b)


def _first_author_year(record):
    """'Ann Jones 2019' for a closest-record line."""
    authors = record.get("authors") or []
    bits = [record.get("first_author") or (authors[0] if authors else None),
            str(record["year"]) if record.get("year") else None]
    return " ".join(b for b in bits if b) or "an unnamed record"


def _printed(entry):
    return " ".join((entry.get("text") or "").split())


# Whose retraction a doi-elsewhere row reports.
_RETRACTION_OF = {"record": "The paper the DOI resolves to",
                  "intended": "The paper probably meant"}


def _retraction_line(r):
    """The retraction sentence for result `r`, naming which paper it is
    of when that is not the paper cited."""
    who = (_RETRACTION_OF.get(r.retraction.get("of"), "The cited paper")
           if r.verdict == "doi-elsewhere" else "The cited paper")
    return ref_check.retraction_sentence(r.retraction, who)


def _with_basis(sentence, differences):
    """'<sentence> (matched to the printed reference on <differences>).',
    as the copied report words a retraction found by a loose match."""
    if not differences:
        return sentence
    return "{} (matched to the printed reference on {}).".format(
        sentence.rstrip("."), "; ".join(differences))


class _Row(Gtk.ListBoxRow):
    def __init__(self, pane, entry):
        super().__init__()
        self.pane = pane
        self.entry = entry
        self.result = None
        self._details = None
        self._expanded = False
        self.set_activatable(True)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                        margin_top=4, margin_bottom=4,
                        margin_start=8, margin_end=8)
        self._head = Gtk.Box(spacing=8)
        outer.append(self._head)
        self._revealer = Gtk.Revealer()
        outer.append(self._revealer)
        self.set_child(outer)
        self._show_checking()

    def _clear_head(self):
        child = self._head.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._head.remove(child)
            child = nxt

    def _number(self):
        n = Gtk.Label(label="[{}]".format(self.entry.get("n")), xalign=1,
                      valign=Gtk.Align.START)
        n.add_css_class("dim-label")
        n.add_css_class("numeric")
        n.set_width_chars(5)
        return n

    def _show_checking(self):
        self._clear_head()
        self._head.append(self._number())
        spinner = Gtk.Spinner(spinning=True)
        self._head.append(spinner)
        self._head.append(_text_label(
            "checking...", wrap=False, dim=True))

    def set_result(self, result):
        self.result = result
        self._details = None
        self._revealer.set_child(None)
        self._revealer.set_reveal_child(False)
        self._expanded = False
        self._clear_head()
        self._head.append(self._number())
        chip = Gtk.Label(label=chip_label(result), valign=Gtk.Align.START)
        chip.add_css_class("ref-chip")
        cls = _chip_class(result.verdict)
        if cls:
            chip.add_css_class(cls)
        else:
            chip.add_css_class("dim-label")
        self._chip = chip
        self._head.append(chip)
        evidence = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        self._line_labels = []
        for line, dim in self._row_lines(result):
            label = _text_label(line, wrap=False, dim=dim)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_max_width_chars(80)
            evidence.append(label)
            self._line_labels.append(label)
        self._head.append(evidence)
        toggle = Gtk.Button(icon_name="pan-down-symbolic",
                            valign=Gtk.Align.START,
                            tooltip_text="Show details")
        toggle.add_css_class("flat")
        toggle.connect("clicked", lambda _b: self.toggle())
        self._toggle = toggle
        self._head.append(toggle)

    @staticmethod
    def _row_lines(r):
        """[(text, dim), ...] for the collapsed row. A doi-elsewhere row:
        what is printed, what the DOI is, what differs, and whose
        retraction. Any other: one line of evidence (what differs when
        anything does, else the reason), then, dim, the reference as
        printed, so that every row says which reference it is."""
        printed = _printed(r.entry)
        differences = "; ".join(r.differences)
        if r.verdict == "doi-elsewhere":
            lines = [("printed: " + printed, False),
                     ("DOI is: " + _short_record(r.record or {}), False)]
            if differences:
                lines.append((differences, False))
            if r.retraction:
                lines.append((_retraction_line(r), False))
            return lines
        if r.verdict == "retracted" and r.retraction:
            first = _with_basis(_retraction_line(r), r.differences)
        elif r.verdict == "not-found" and r.closest and differences:
            first = "closest record: {} — {}".format(
                _first_author_year(r.closest), differences)
        else:
            first = differences or r.reason or ""
        return [(first, False), (printed, True)]

    @staticmethod
    def _evidence_lines(r):
        """The collapsed row's lines, as text."""
        return [text for text, _dim in _Row._row_lines(r)]

    def toggle(self):
        if self.result is None:
            return
        self._expanded = not self._expanded
        if self._expanded and self._details is None:
            self._details = self._build_details()
            self._revealer.set_child(self._details)
        self._revealer.set_reveal_child(self._expanded)
        self._toggle.set_icon_name(
            "pan-up-symbolic" if self._expanded else "pan-down-symbolic")
        if self._expanded:
            self._fetch_abstract()

    def _build_details(self):
        r = self.result
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_start=48, margin_top=4)
        if r.reason and r.reason not in self._evidence_lines(r):
            box.append(_text_label(r.reason, selectable=True))
        box.append(_text_label("As printed", dim=True))
        box.append(_text_label(_printed(r.entry), selectable=True))
        if r.differences:
            box.append(_text_label(
                "What differs from the closest record"
                if r.verdict == "not-found" else "What differs", dim=True))
            for difference in r.differences:
                box.append(_text_label(difference, selectable=True))
        for heading, rec in (("Record", r.record),
                             ("Probably meant", r.intended),
                             ("Closest record", r.closest)):
            if rec:
                box.append(_text_label(heading, dim=True))
                for line in _record_lines(rec):
                    box.append(_text_label(line, selectable=True))
                if rec.get("doi"):
                    doi = GLib.markup_escape_text(rec["doi"])
                    box.append(_text_label(
                        '<a href="https://doi.org/{0}">{0}</a>'.format(doi),
                        selectable=True, markup=True))
        if r.retraction and r.verdict != "retracted":
            box.append(_text_label(_retraction_line(r), selectable=True))
        if r.published_doi:
            box.append(_text_label(
                "Published version: " + r.published_doi, selectable=True,
                dim=True))
        try:
            sentences = self.pane.citing_sentences_for(self.entry) or []
        except Exception:
            sentences = []
        if sentences:
            box.append(_text_label("Cited in the text", dim=True))
            for sentence, jump in sentences:
                button = Gtk.Button(halign=Gtk.Align.START)
                button.add_css_class("flat")
                label = _text_label(sentence, wrap=True)
                button.set_child(label)
                button.connect("clicked", lambda _b, j=jump: j())
                box.append(button)
        self._abstract_heading = _text_label(
            "Abstract of the paper the DOI resolves to"
            if r.verdict == "doi-elsewhere" else "Abstract", dim=True)
        self._abstract_heading.set_visible(False)
        box.append(self._abstract_heading)
        self._abstract = _text_label("", selectable=True)
        self._abstract.set_visible(False)
        box.append(self._abstract)
        self._abstract_fetched = False
        return box

    def _fetch_abstract(self):
        # The record's DOI only: the DOI printed in the entry may be one
        # that could not be read, and is never sent anywhere.
        doi = (self.result.record or {}).get("doi")
        if self._abstract_fetched or not doi:
            return
        self._abstract_fetched = True
        labels = (self._abstract_heading, self._abstract)
        abstract_for = self.pane.abstract_for

        def work():
            try:
                text = abstract_for(doi)
            except Exception:
                text = None
            if text:
                GLib.idle_add(_show_abstract, labels, text)

        threading.Thread(target=work, daemon=True).start()


def _show_abstract(labels, text):
    heading, label = labels
    label.set_text(text)
    label.set_visible(True)
    heading.set_visible(True)
    return GLib.SOURCE_REMOVE


class RefCheckPane(Gtk.Box):
    def __init__(self, on_jump_to_entry, citing_sentences_for, abstract_for,
                 on_retry, on_close, on_check_again=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        _ensure_css()
        self.on_jump_to_entry = on_jump_to_entry
        self.citing_sentences_for = citing_sentences_for
        self.abstract_for = abstract_for
        self.on_retry = on_retry
        self.on_close = on_close
        self.on_check_again = on_check_again
        self.results = []
        self._rows = []
        self._slots = []
        self._run = None
        self._mode = "all"

        self._summary = Gtk.Label(xalign=0, margin_start=8, margin_end=8,
                                  margin_top=6)
        self._summary.add_css_class("heading")
        self.append(self._summary)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._list.add_css_class("boxed-list-separate")
        self._list.set_filter_func(self._filter)
        self._list.connect("row-activated", self._activated)
        scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        scroller.set_child(self._list)
        self.append(scroller)

        footer = Gtk.Box(spacing=6, margin_start=8, margin_end=8,
                         margin_bottom=6)
        self._filter_box = Gtk.DropDown.new_from_strings(
            list(_FILTER_LABELS))
        self._filter_box.set_selected(FILTERS.index("all"))
        self._filter_box.connect("notify::selected", self._filter_changed)
        footer.append(self._filter_box)
        spacer = Gtk.Box(hexpand=True)
        footer.append(spacer)
        self._retry = Gtk.Button(label="Retry", visible=False)
        self._retry.connect("clicked", self._retry_clicked)
        footer.append(self._retry)
        self._again = Gtk.Button(label="Check again", sensitive=False,
                                 tooltip_text="Look every reference up again")
        self._again.connect("clicked", self._again_clicked)
        footer.append(self._again)
        self._copy = Gtk.Button(label="Copy report", sensitive=False)
        self._copy.connect("clicked", self._copy_clicked)
        footer.append(self._copy)
        close = Gtk.Button(icon_name="window-close-symbolic",
                           tooltip_text="Close")
        close.add_css_class("flat")
        close.connect("clicked", lambda _b: self.on_close())
        footer.append(close)
        self.append(footer)
        self._update_summary()

    # -- public ------------------------------------------------------

    def start(self, entries):
        for row in self._rows:
            self._list.remove(row)
        self._rows = []
        self._slots = [None] * len(entries)
        self.results = []
        self._run = None
        self._copy.set_sensitive(False)
        self._retry.set_visible(False)
        self.set_busy(True)
        self._set_mode("all")
        for entry in entries:
            row = _Row(self, entry)
            self._rows.append(row)
            self._list.append(row)
        self._update_summary()

    def set_result(self, result):
        i = self._index_of(result.entry)
        if i is None:
            self._rows.append(_Row(self, result.entry))
            self._slots.append(None)
            self._list.append(self._rows[-1])
            i = len(self._rows) - 1
        self._slots[i] = result
        self._rows[i].set_result(result)
        self._rows[i].changed()
        self.results = [r for r in self._slots if r is not None]
        self._update_summary()

    def finish(self, run):
        self._run = run
        for r in run.results:
            i = self._index_of(r.entry)
            if i is not None and self._slots[i] is not r:
                self._slots[i] = r
                self._rows[i].set_result(r)
        self.results = [r for r in self._slots if r is not None]
        self._copy.set_sensitive(True)
        self._retry.set_visible(
            any(r.verdict == "unchecked" for r in self.results))
        self.set_busy(False)
        self._set_mode("problems+loose")
        self._update_summary()

    def set_busy(self, busy):
        """While a check or a retry runs, neither can be started again."""
        self._again.set_sensitive(not busy)
        self._retry.set_sensitive(not busy)

    # -- internals ---------------------------------------------------

    def _index_of(self, entry):
        for i, row in enumerate(self._rows):
            if row.entry is entry:
                return i
        for i, row in enumerate(self._rows):
            if row.entry.get("n") == entry.get("n"):
                return i
        return None

    def _update_summary(self):
        total = len(self._rows)
        done = len(self.results)
        complete = self._run.retraction_complete if self._run else True
        self._summary.set_text(
            summary_text(self.results, total, done, complete))

    def _filter(self, row):
        return row.result is None or row_visible(row.result, self._mode)

    def _set_mode(self, mode):
        self._mode = mode
        self._filter_box.set_selected(FILTERS.index(mode))
        self._list.invalidate_filter()

    def _filter_changed(self, box, _pspec):
        self._mode = FILTERS[box.get_selected()]
        self._list.invalidate_filter()

    def _activated(self, _list, row):
        self.on_jump_to_entry(row.entry)

    def _again_clicked(self, _button):
        if self.on_check_again is not None:
            self.on_check_again()

    def _retry_clicked(self, _button):
        self.on_retry([r.entry for r in self.results
                       if r.verdict == "unchecked"])

    def _copy_clicked(self, button):
        if self._run is None:
            return
        button.get_clipboard().set(ref_check.format_report(self._run))
