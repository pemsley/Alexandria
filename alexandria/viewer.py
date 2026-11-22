"""Built-in PDF viewer using Poppler + GTK4.

v2: continuous scroll, find-in-page, drag-to-select with highlight +
comment annotations. Annotations live in the sidecar JSON (see
sidecar.new_record's `highlights` field); the PDF file itself is
never modified.
"""

import datetime
import os
import re
import threading
import uuid

import cairo
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Poppler", "0.18")
from gi.repository import Adw, Gtk, Gdk, Gio, GLib, Pango, Poppler

from . import (sidecar as sidecar_mod, identity, jats, pdf_links,
               references_pdf, metrics, ref_check)
from .ref_check_pane import RefCheckPane


_ZOOM_STEP = 1.25
_ZOOM_MIN = 0.25
_ZOOM_MAX = 8.0
_PAGE_SPACING = 8     # pixels between pages in continuous scroll

# How far beyond the viewport a page is still worth rendering, so that
# a small scroll lands on paper rather than on blank.
_RENDER_MARGIN_PX = 900

# Rendered pages kept in memory. An A4 page at 100% is about 2 MB of
# ARGB32 and more at higher zoom, so this cannot be unbounded on a
# long paper.
_PAGE_CACHE_MAX = 8

# Sidebar thumbnails. These do not change with the viewer's zoom, so
# once rendered they are never invalidated — but a thousand-page
# document still needs a ceiling.
_THUMB_WIDTH = 120
_THUMB_CACHE_MAX = 80

# A jump to a citation from the reference-check pane leaves this much of
# the page above the citation in view, so the start of its sentence is
# there to read rather than cut off by the top edge.
_CITATION_LEAD_PT = 36


def page_is_near(page_top, page_height, view_top, view_height, margin):
    """Is this page close enough to the viewport to be worth drawing?

    All arguments are in document pixels at the current zoom. Pages
    that fail this are not rendered at all: on a forty-page paper
    that is the difference between a window in a second and a window
    in twenty."""
    lo = view_top - margin
    hi = view_top + view_height + margin
    return page_top < hi and page_top + page_height > lo


def _scroller(child):
    """A sidebar list in a vertically-scrolling frame."""
    sw = Gtk.ScrolledWindow()
    sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    sw.set_vexpand(True)
    sw.set_child(child)
    return sw


def initial_sidebar_mode(has_outline):
    """Which mode to open on. Contents says most about a paper in the
    least space and so wins — but 99 of the 192 PDFs in a real
    library have no outline at all, and greeting those with an empty
    list is a poor welcome. Every document has pages."""
    return "outline" if has_outline else "thumbnails"


_BUNDLED_ICONS_ADDED = False


def ensure_bundled_icons():
    """Put our own symbolic icons on the icon theme's search path.

    The glyphs a document sidebar wants — a table of contents, a
    highlighter — are not in the system theme; GNOME Papers ships its
    own for the same reason. Ours travel inside the package, so they
    work from a source tree as well as from an installed copy. Safe
    to call repeatedly."""
    global _BUNDLED_ICONS_ADDED
    if _BUNDLED_ICONS_ADDED:
        return
    try:
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        theme.add_search_path(
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "icons"))
        _BUNDLED_ICONS_ADDED = True
    except Exception:
        pass


def _theme_has_icon(name):
    """Whether the running icon theme actually has `name`. An icon it
    does not have renders as a broken-image square, so a mode button
    is better off falling back to its title."""
    try:
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        return bool(theme.has_icon(name))
    except Exception:
        return False


def _add_mode(stack, child, name, title, icon):
    """Add one sidebar mode. `add_titled_with_icon` only arrived in a
    later GTK than we target, so the icon goes on the page object —
    and only if the theme has it, otherwise the switcher shows the
    title instead of a broken square."""
    stack.add_titled(child, name, title)
    page = stack.get_page(child)
    if page is not None and _theme_has_icon(icon):
        page.set_property("icon-name", icon)


def _sidebar_placeholder(text):
    lbl = Gtk.Label(label=text)
    lbl.add_css_class("dim-label")
    lbl.set_wrap(True)
    lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    lbl.set_max_width_chars(22)
    lbl.set_justify(Gtk.Justification.CENTER)
    lbl.set_margin_top(18)
    lbl.set_margin_bottom(18)
    lbl.set_margin_start(12)
    lbl.set_margin_end(12)
    return lbl


def _highlight_order(h):
    """Reading order: down the page, then across. Highlights are
    stored in the order they were made, which is not how anyone wants
    to see them listed."""
    quads = h.get("quads") or []
    tops = [q[1] for q in quads if len(q) >= 4]
    return (h.get("page", 0), min(tops) if tops else 0.0)


def dest_page_index(page_num, n_pages):
    """Poppler destinations count pages from 1; page_widgets counts
    from 0. Returns None for anything outside the document, so a
    malformed outline cannot ask the viewer to scroll off the end."""
    if not page_num:
        return None
    page = page_num - 1
    return page if 0 <= page < n_pages else None


def _pypdf_outline_pages(pdf_path):
    """Zero-based page index per outline entry, in document order, or
    `[]` if pypdf cannot read the file.

    The fallback for named destinations Poppler hands back unusable.
    See `outline_entries`."""
    if not pdf_path:
        return []
    try:
        from pypdf import PdfReader
        reader = PdfReader(pdf_path)

        def walk(items, out):
            for item in items:
                if isinstance(item, list):
                    walk(item, out)
                else:
                    try:
                        out.append(reader.get_destination_page_number(item))
                    except Exception:
                        out.append(None)
            return out

        return walk(reader.outline, [])
    except Exception:
        return []


def outline_entries(doc, pdf_path=None):
    """The PDF's own table of contents, flattened into document order:
    `[{title, page, depth}, ...]`, where `page` is a zero-based page
    index or None for an entry that points nowhere.

    Publishers put this in the file and we were ignoring it. Poppler
    has one sharp edge here: for a document with no outline
    `IndexIter.new` raises rather than returning None.

    And a second, sharper one. A named destination is a byte string in
    the PDF, and Elsevier writes it as UTF-16 — `\xfe\xff…`. PyGObject
    can only hand `PopplerDest.named_dest` back as UTF-8, so reading it
    raises UnicodeDecodeError, `doc.find_dest` never runs, and every
    entry resolves to no page: a contents list that looks right and
    navigates nowhere. There is no way to reach those bytes through
    the introspected API, so when destinations come back unresolved
    `pdf_path` lets pypdf — already a dependency, and unbothered by
    UTF-16 — supply the page numbers instead."""
    if doc is None:
        return []
    try:
        it = Poppler.IndexIter.new(doc)
    except Exception:
        return []
    if it is None:
        return []
    n_pages = doc.get_n_pages()
    out = []

    def page_of(action):
        try:
            dest = action.goto_dest.dest
            if dest is None:
                return None
            if dest.type == Poppler.DestType.NAMED:
                dest = doc.find_dest(dest.named_dest)
                if dest is None:
                    return None
        except Exception:
            return None
        return dest_page_index(dest.page_num, n_pages)

    def walk(iter_, depth):
        while True:
            try:
                action = iter_.get_action()
            except Exception:
                action = None
            if action is not None:
                title = getattr(action.any, "title", None)
                page = (page_of(action)
                        if action.type == Poppler.ActionType.GOTO_DEST
                        else None)
                if title:
                    out.append({"title": title, "page": page,
                                "depth": depth})
            try:
                child = iter_.get_child()
            except Exception:
                child = None
            if child is not None:
                walk(child, depth + 1)
            if not iter_.next():
                break

    try:
        walk(it, 0)
    except Exception:
        pass
    if out and any(e["page"] is None for e in out):
        # Only pay for a second parse when Poppler actually failed to
        # resolve something — see the named-destination note above.
        pages = _pypdf_outline_pages(pdf_path)
        if len(pages) == len(out):
            for entry, page in zip(out, pages):
                if entry["page"] is None and page is not None:
                    entry["page"] = dest_page_index(page + 1, n_pages)
    return out


# Rendering jobs are ("page", idx) for a page in the viewer and
# ("thumb", idx) for its thumbnail in the sidebar. Both come off one
# worker, so both need one ordering.
_JOB_PRIORITY = {"page": 0, "thumb": 1}


def next_render_job(pending, current_page):
    """Of the renders waiting, the one to do next: nearest to the page
    being read, and for the same page the full page before its
    thumbnail — the page fills the window, the thumbnail is a 120px
    aside. Ties go to the earlier page. None if nothing is waiting."""
    if not pending:
        return None
    return min(pending,
               key=lambda job: (abs(job[1] - current_page),
                                _JOB_PRIORITY.get(job[0], 9), job[1]))


def thumbnail_zoom(page_width_pt, target_width):
    """Scale that renders a page `target_width` pixels wide, so that
    a landscape page and a portrait one line up in the sidebar."""
    if not page_width_pt or page_width_pt <= 0:
        return 0.2
    return target_width / float(page_width_pt)


def pages_to_keep(cached, current_page, limit):
    """Which of `cached` to hold on to — the `limit` pages nearest the
    one being read, so scrolling back a page or two is instant."""
    if len(cached) <= limit:
        return set(cached)
    ordered = sorted(cached, key=lambda i: (abs(i - current_page), i))
    return set(ordered[:limit])


def open_document(pdf_path):
    """A Poppler document handle, or None if the file cannot be read.

    Each caller gets its own: Poppler documents are not safe to use
    from two threads at once, so the render thread opens the file
    itself rather than borrowing the window's handle."""
    try:
        return Poppler.Document.new_from_gfile(
            Gio.File.new_for_path(pdf_path), None, None)
    except Exception:
        return None


def render_page_surface(doc, page_idx, zoom):
    """Render one page to an image surface at `zoom`, on white.

    GTK-free and slow, so it runs on the render thread. Returns None
    rather than raising, because a page that will not render should
    stay blank, not take the window down."""
    if doc is None:
        return None
    try:
        if page_idx < 0 or page_idx >= doc.get_n_pages():
            return None
        page = doc.get_page(page_idx)
        pw_pt, ph_pt = page.get_size()
        width = max(1, int(pw_pt * zoom))
        height = max(1, int(ph_pt * zoom))
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        cr = cairo.Context(surf)
        cr.set_source_rgb(1, 1, 1)
        cr.paint()
        cr.scale(zoom, zoom)
        page.render(cr)
        surf.flush()
        return surf
    except Exception:
        return None


_HIGHLIGHT_FILL = (1.0, 0.95, 0.0, 0.35)   # yellow, translucent
_HIGHLIGHT_FILL_HOVER = (1.0, 0.80, 0.0, 0.45)
# Margin comment-note marker: same RGB as the highlight, but solid
# so it reads clearly against the white page margin (no text under
# it that needs to show through).
_COMMENT_MARKER_FILL = _HIGHLIGHT_FILL[:3] + (0.95,)


def _now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


# Bibliography-entry parsing and the DOI-finding chain live in ref_check
# (headless); re-exported here for the citation popover and for other
# importers of these names.
from .ref_check import (_looks_personal, _split_entry_text,  # noqa: E402,F401
                        _author_surnames, find_entry_doi)


def _build_br(entry, resolved):
    """Build a BibTeX-shaped dict for `bibtex_import.import_record`.
    Prefers the OpenAlex-resolved metadata when available; falls back
    to whatever `parse_bibliography` extracted."""
    if resolved:
        first = resolved.get("first_author") or "ref"
        surname = re.sub(r"[^a-z]", "",
                         (first.split()[-1] if first.split() else "ref")
                         .lower()) or "ref"
        title = resolved.get("title") or ""
        first_word = ""
        for w in title.split():
            cleaned = re.sub(r"[^a-zA-Z]", "", w).lower()
            if cleaned:
                first_word = cleaned
                break
        year = resolved.get("year") or "nodate"
        key = "{}{}{}".format(surname, year, first_word)[:48]
        if not key:
            key = "ref" + uuid.uuid4().hex[:8]
        return {
            "bibtex_key": key,
            "bibtex_type": "article",
            "title": resolved.get("title"),
            "authors": resolved.get("authors") or [],
            "year": str(resolved["year"]) if resolved.get("year") else None,
            "journal": resolved.get("journal"),
            "doi": resolved.get("doi"),
            "bibtex_extra": {},
        }
    # Unresolved: synthesise from the parsed entry.
    authors_str, year, title, journal = _split_entry_text(
        entry.get("text") or "")
    return {
        "bibtex_key": "ref" + uuid.uuid4().hex[:8],
        "bibtex_type": "article",
        "title": title or (entry.get("text") or "")[:120] or "Untitled",
        "authors": [a.strip() for a in (authors_str or "").split(",")
                    if a.strip()],
        "year": str(year) if year else None,
        "journal": journal or None,
        "doi": entry.get("doi"),
        "bibtex_extra": {},
    }


def _truncate(s, n):
    s = s or ""
    if len(s) <= n:
        return s
    return s[:n - 1] + "…"


def build_citation_links(pdf_path):
    """Citation-link map for `pdf_path`:
    `{page_idx: [(rect, target_page, target_top, ref_n), …]}`.

    Pure, GTK-free and slow (it parses the bibliography and walks
    page text layouts), so the viewer runs it on a worker thread.
    Never raises: a PDF it can't read yields no links, which is the
    same outcome the caller gets from a PDF with no citations.

    Path A: publisher `/Link` annotations, with ref_n recovered from
    `CR<N>`-style destination names (Springer / Nature).
    Path B: for opaque destination names (Taylor & Francis's
    `Anchor N`, unnamed array destinations), match each link's
    destination y-coordinate against the parsed bibliography.
    Path C: author-year bibliographies (Acta Cryst, IUCr, older
    crystallography) carry no link annotations at all — walk the
    body text for `(Surname, YYYY)` / `Surname (YYYY)`.
    Path D: numbered bibliographies in PDFs whose annotations are
    all `/URI` links out to the web (AAAS/Science via iText), where
    A and B have nothing to chew on. Only when nothing above
    produced a resolvable link, so PDFs that already work via
    publisher links are left exactly as they were.
    Path E: where we hold the JATS, the publisher's own markup says
    where every citation is and what it points at. Last, because it
    is only needed when the page gives nothing to recognise —
    citations printed as bare superscript numerals, which D cannot
    see because it requires brackets.
    """
    try:
        links = pdf_links.read_citation_links(pdf_path)
    except Exception:
        return {}
    try:
        bib_positions = references_pdf.bibliography_positions(pdf_path)
    except Exception:
        bib_positions = []
    if bib_positions:
        try:
            links = pdf_links.assign_ref_n_by_position(
                links, bib_positions)
        except Exception:
            pass
    try:
        ay_bib = references_pdf.parse_bibliography(pdf_path)
    except Exception:
        ay_bib = []
    if ay_bib and any(e.get("key") for e in ay_bib):
        try:
            ay_links = references_pdf.find_author_year_citations(
                pdf_path, ay_bib)
        except Exception:
            ay_links = {}
        for pi, plinks in ay_links.items():
            links.setdefault(pi, []).extend(plinks)
    elif not any(e[3] is not None
                 for plinks in links.values()
                 for e in plinks):
        try:
            num_links = references_pdf.find_numeric_citations(
                pdf_path, ay_bib)
        except Exception:
            num_links = {}
        if not num_links:
            num_links = _jats_citation_links(pdf_path, ay_bib)
        for pi, plinks in num_links.items():
            links.setdefault(pi, []).extend(plinks)
    return _drop_shadowed_links(links)


def _drop_shadowed_links(links):
    """Remove a publisher link that a numbered link sits on top of.

    Paths C–E *append* their links to what Path A read, and they run
    precisely when Path A's links carry no reference number. So a
    paper can end up with every citation listed twice at the same
    spot: the publisher's annotation first — no number, pointing only
    at the bibliography's page — and the recovered link after it,
    numbered and positioned. `_citation_at` returns the first match,
    so every click took the useless one: a jump to the top of the
    bibliography page and no popover. Measured on a 2026 paper with
    stored JATS: ten links on page 1, five pairs, rects within 0.3 pt
    of each other.

    Conservative on purpose. An unnumbered link survives unless a
    numbered one overlaps most of it, because for a citation the
    recovery missed, the publisher's annotation is the only link
    there is."""
    out = {}
    for page, plinks in (links or {}).items():
        numbered = [e[0] for e in plinks if e[3] is not None]
        if not numbered:
            out[page] = plinks
            continue
        out[page] = [e for e in plinks
                     if e[3] is not None
                     or not any(_mostly_covered(e[0], r)
                                for r in numbered)]
    return out


def _mostly_covered(rect, by):
    """True when `by` covers at least half of `rect`. Rects are PDF
    `(x1, y1, x2, y2)` in either corner order."""
    ax1, ax2 = sorted((rect[0], rect[2]))
    ay1, ay2 = sorted((rect[1], rect[3]))
    bx1, bx2 = sorted((by[0], by[2]))
    by1, by2 = sorted((by[1], by[3]))
    w = min(ax2, bx2) - max(ax1, bx1)
    h = min(ay2, by2) - max(ay1, by1)
    if w <= 0 or h <= 0:
        return False
    area = (ax2 - ax1) * (ay2 - ay1)
    return area > 0 and (w * h) / area >= 0.5


def _jats_citation_links(pdf_path, bib_entries):
    """Path E — see `build_citation_links`. Nothing to do, and no
    cost beyond a stat, for a paper with no stored JATS."""
    try:
        xml = jats.jats_path(pdf_path)
        if not os.path.exists(xml):
            return {}
        xrefs = jats.parse_xrefs(xml)
        if not xrefs:
            return {}
        return references_pdf.find_jats_citations(
            pdf_path, bib_entries, xrefs)
    except Exception:
        return {}


def _merge_retry(base, retry):
    """The finished reference check `base` with the results of `retry`,
    a re-check of some of its entries, put in place of theirs: every
    entry once, in entry order. The retraction check is complete only
    when both runs completed theirs."""
    redone = {id(r.entry): r for r in retry.results}
    return ref_check.CheckRun(
        [redone.get(id(r.entry), r) for r in base.results],
        base.retraction_complete and retry.retraction_complete)


def open_viewer(parent, pdf_path, sidecar_path=None):
    """Public entry point: open `pdf_path` in a new viewer window.

    `sidecar_path` enables the highlight / comment annotation layer
    (saves go to the sidecar). Omit to open in read-only mode."""
    win = PdfViewerWindow(parent, pdf_path, sidecar_path)
    win.present()
    return win


class PdfViewerWindow(Gtk.Window):
    def __init__(self, parent, pdf_path, sidecar_path=None):
        super().__init__(transient_for=parent)
        self.parent_window = parent  # for callbacks (refresh, get-pdf)
        self.pdf_path = pdf_path
        self.sidecar_path = sidecar_path
        self.set_title(os.path.basename(pdf_path))
        # Wide enough that the sidebar, which is open on startup,
        # does not eat into the page: a portrait page is 595pt, and
        # the sidebar takes 30% (capped at 360).
        self.set_default_size(1100, 1000)

        try:
            uri = Gio.File.new_for_path(pdf_path).get_uri()
            self.doc = Poppler.Document.new_from_file(uri, None)
        except Exception as e:
            self._show_error("Could not open PDF: {}".format(e))
            return

        self.n_pages = self.doc.get_n_pages()
        self.current_page = 0
        self.zoom = 1.0
        # Cumulative y-offset of each page's top edge in the stacked layout.
        self.page_y = [0] * self.n_pages
        self.page_h = [0] * self.n_pages

        # Rendered pages, and the thread that renders them. Drawing a
        # page inline used to render every page in the document before
        # the window could appear — 20 s for a forty-page paper of
        # micrographs, against a flat 0.5 s for GNOME Papers on the
        # same file (measured 2026-08-31). Now a page renders off the
        # main thread and only when it is near the viewport; until it
        # arrives the page shows blank, and once rendered it is kept.
        self._page_cache = {}          # page_idx -> (zoom, surface)
        self._thumb_cache = {}         # page_idx -> surface
        self._pending = {}             # (kind, page_idx) -> zoom
        self._pending_ev = threading.Event()
        self._render_lock = threading.Lock()
        self._render_stop = threading.Event()
        threading.Thread(target=self._render_worker, args=(pdf_path,),
                         daemon=True).start()
        self.connect("close-request", self._stop_rendering)
        # Find-in-page state: list of (page_idx, Poppler.Rectangle); index into it.
        self.find_results = []
        self.find_idx = -1
        self.find_query = ""

        # Annotation state. `highlights` is the live list mirrored to
        # the sidecar. Per-page in-progress drag rectangles are kept
        # for visual feedback only.
        self.highlights = []
        self._drag_state = {}      # page_idx -> dict(start_x, start_y, cur_x, cur_y)
        self._load_highlights()

        # Citation/cross-reference links, so a click on `[1]` in the
        # body jumps to entry [1] in the references. Built on a
        # worker thread: the bibliography parsing it needs walks
        # every page's text layout, which is ~0.5 s alone but was
        # measured at 43 s (2026-08-30) when a concurrent import held
        # the GIL — all of it blocking the main loop, and the window
        # doesn't need links to open. Until it lands, clicks on
        # citations simply do nothing.
        self.citation_links = {}
        self._citation_links_ready = False
        threading.Thread(
            target=self._load_citation_links, args=(pdf_path,),
            daemon=True).start()
        # Per-page "is the cursor currently over a link?" cache, used
        # to avoid re-setting the cursor on every motion event.
        self._cursor_over_link = {}
        # Parsed bibliography keyed by ref_n; populated lazily on the
        # first citation click (parsing is non-trivial and we don't
        # need it unless the user actually exercises a link).
        self._bibliography_by_n = None
        self._bibliography_source = None
        # The currently-open reference popover, if any. Tracked so
        # repeated clicks on different citations close the previous
        # popover instead of stacking.
        self._reference_popover = None
        # Where the user was before each citation jump, so they can
        # get back to the sentence they were reading. Entries are
        # `(page_idx, y_pdf_up)` — the same coordinates `_jump_to`
        # takes — rather than raw scroll offsets, so the return still
        # lands correctly if the zoom changed while the reference was
        # being read. A stack, not a single slot: following a citation
        # out of a reference (or clicking several in a row) then
        # unwinds one step at a time.
        self._jump_stack = []

        # The reference check ("Check references"): one run at a time,
        # on a worker thread. The stop flag is set when the window
        # closes; the run stops starting entries, and anything it hands
        # the main loop from then on is dropped unshown. The parsed
        # list is kept for the next check; the finished run, for Retry.
        # All of it lives in memory only.
        self._ref_check_stop = threading.Event()
        self._ref_check_running = False
        self._ref_check_entries = None
        self._ref_check_run = None

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # --- Toolbar ---
        tb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tb.set_margin_start(6)
        tb.set_margin_end(6)
        tb.set_margin_top(4)
        tb.set_margin_bottom(4)

        first_btn = Gtk.Button.new_from_icon_name("go-first-symbolic")
        first_btn.set_tooltip_text("First page")
        prev_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        prev_btn.set_tooltip_text("Previous page")
        next_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        next_btn.set_tooltip_text("Next page")
        last_btn = Gtk.Button.new_from_icon_name("go-last-symbolic")
        last_btn.set_tooltip_text("Last page")

        self.page_entry = Gtk.Entry()
        self.page_entry.set_max_length(6)
        self.page_entry.set_max_width_chars(5)
        self.page_entry.set_alignment(0.5)
        self.page_entry.connect("activate", self._on_page_entered)

        self.page_total_lbl = Gtk.Label()

        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)

        zoom_out_btn = Gtk.Button.new_from_icon_name("zoom-out-symbolic")
        zoom_out_btn.set_tooltip_text("Zoom out")
        zoom_reset_btn = Gtk.Button.new_from_icon_name("zoom-original-symbolic")
        zoom_reset_btn.set_tooltip_text("Reset zoom (100%)")
        zoom_in_btn = Gtk.Button.new_from_icon_name("zoom-in-symbolic")
        zoom_in_btn.set_tooltip_text("Zoom in")
        zoom_fit_btn = Gtk.Button.new_from_icon_name("zoom-fit-best-symbolic")
        zoom_fit_btn.set_tooltip_text("Fit page width")

        self.zoom_lbl = Gtk.Label()

        sep2 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        self.find_entry = Gtk.SearchEntry()
        self.find_entry.set_placeholder_text("Find in PDF")
        self.find_entry.set_hexpand(True)
        self.find_entry.connect("activate", self._on_find_activate)
        self.find_entry.connect("search-changed", self._on_find_changed)
        find_prev_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
        find_prev_btn.set_tooltip_text("Previous match (Shift-F3)")
        find_prev_btn.connect("clicked", lambda _b: self._find_step(-1))
        find_next_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
        find_next_btn.set_tooltip_text("Next match (F3)")
        find_next_btn.connect("clicked", lambda _b: self._find_step(+1))
        self.find_count_lbl = Gtk.Label()

        sep3 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        # Sidebar toggle: contents and highlights, both being "places
        # in this document".
        self.sidebar_toggle = Gtk.ToggleButton()
        self.sidebar_toggle.set_icon_name("sidebar-show-symbolic")
        self.sidebar_toggle.set_tooltip_text("Toggle sidebar (F9)")
        self.sidebar_toggle.connect("toggled", self._on_sidebar_toggled)

        # Reference popover button. Hidden until the user clicks an
        # in-text citation; from then on it shows "Reference [N]" and
        # toggles a popover with the resolved metadata + actions.
        # Anchoring the popover to a stable toolbar button (instead
        # of the scrollable page widget) sidesteps a focus / parent-
        # reallocation race that was dismissing the popover ~1s after
        # opening, and matches how browse.py's References / Cited-by
        # popovers are built.
        self.ref_btn = Gtk.MenuButton()
        self.ref_btn.set_label("Reference")
        self.ref_btn.set_tooltip_text(
            "Reference details for the citation you last clicked. "
            "Click to toggle.")
        self.ref_btn.set_visible(False)

        # "Back to where I was" after a citation jump. Deliberately
        # not `go-previous-symbolic` — that icon is already Previous
        # page two buttons along, and the two would be impossible to
        # tell apart. Hidden until there's somewhere to go back to,
        # like ref_btn.
        self.back_btn = Gtk.Button.new_from_icon_name("edit-undo-symbolic")
        self.back_btn.set_tooltip_text(
            "Back to the text you jumped from (Alt-Left)")
        self.back_btn.set_visible(False)
        self.back_btn.connect("clicked", lambda _b: self._jump_back())

        # For every PDF, imported or not: the referee's case is a
        # manuscript opened without importing it.
        self.ref_check_btn = Gtk.Button(label="Check references")
        self.ref_check_btn.set_tooltip_text(
            "Check each reference in this PDF against Crossref, "
            "OpenAlex and doi.org")
        self.ref_check_btn.connect("clicked", self._on_check_references)

        for w in (first_btn, prev_btn, self.page_entry, self.page_total_lbl,
                  next_btn, last_btn, sep,
                  zoom_out_btn, zoom_reset_btn, zoom_in_btn, zoom_fit_btn,
                  self.zoom_lbl, sep2,
                  self.find_entry, find_prev_btn, find_next_btn,
                  self.find_count_lbl, sep3, self.sidebar_toggle,
                  self.back_btn, self.ref_btn, self.ref_check_btn):
            tb.append(w)

        outer.append(tb)

        # --- Stacked pages inside a scrolled window ---
        self.pages_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=_PAGE_SPACING)
        self.pages_box.set_halign(Gtk.Align.CENTER)

        self.page_widgets = []
        for i in range(self.n_pages):
            da = Gtk.DrawingArea()
            da.set_draw_func(self._draw_one_page, i)
            self.page_widgets.append(da)
            self.pages_box.append(da)
            # Click is always wired: citation-link jumps don't need a
            # sidecar, only the highlight-creation drag does.
            self._attach_click_controller(da, i)
            self._attach_link_motion_controller(da, i)
            if self.sidecar_path:
                self._attach_annotation_controllers(da, i)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_policy(Gtk.PolicyType.AUTOMATIC,
                                 Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_child(self.pages_box)

        # Open on startup: the sidebar is how you navigate a paper —
        # its contents, its pages, your own highlights — not
        # occasional furniture, and a panel nobody knows is there
        # gets used by nobody. GNOME Papers shows its side pane the
        # same way. Closing it still gives the full width back.
        self.split = Adw.OverlaySplitView()
        self.split.set_sidebar(self._build_sidebar())
        self.split.set_content(self.scrolled)
        self.split.set_show_sidebar(True)
        self.split.set_sidebar_width_fraction(0.30)
        self.split.set_max_sidebar_width(360)
        self.split.set_vexpand(True)
        # Keep the toolbar button showing the state it starts in.
        self.sidebar_toggle.set_active(True)

        # The reference check's results, in a pane below the pages:
        # full-width rows of horizontal text, not a narrow column.
        # Hidden until the first check and after its close button.
        # The divider can be dragged, but not so far that the pages
        # shrink below their minimum.
        self.ref_check_pane = RefCheckPane(
            on_jump_to_entry=self._jump_to_bib_entry,
            citing_sentences_for=self._citing_sentences_for,
            abstract_for=self._ref_check_abstract,
            on_retry=self._on_ref_check_retry,
            on_close=self._close_ref_check_pane,
            on_check_again=self._on_ref_check_again)
        self.ref_check_pane.set_visible(False)
        self._ref_check_paned = Gtk.Paned(
            orientation=Gtk.Orientation.VERTICAL)
        self._ref_check_paned.set_start_child(self.split)
        self._ref_check_paned.set_end_child(self.ref_check_pane)
        self._ref_check_paned.set_resize_start_child(True)
        self._ref_check_paned.set_shrink_start_child(False)
        self._ref_check_paned.set_resize_end_child(False)
        self._ref_check_paned.set_shrink_end_child(False)
        self._ref_check_paned.set_vexpand(True)
        outer.append(self._ref_check_paned)
        self.set_child(outer)

        # --- Wire up actions ---
        first_btn.connect("clicked", lambda _b: self._goto(0))
        prev_btn.connect("clicked", lambda _b: self._goto(self.current_page - 1))
        next_btn.connect("clicked", lambda _b: self._goto(self.current_page + 1))
        last_btn.connect("clicked", lambda _b: self._goto(self.n_pages - 1))
        zoom_out_btn.connect("clicked", lambda _b: self._set_zoom(self.zoom / _ZOOM_STEP))
        zoom_reset_btn.connect("clicked", lambda _b: self._set_zoom(1.0))
        zoom_in_btn.connect("clicked", lambda _b: self._set_zoom(self.zoom * _ZOOM_STEP))
        zoom_fit_btn.connect("clicked", lambda _b: self._fit_width())

        # Update current-page indicator as the user scrolls.
        self.scrolled.get_vadjustment().connect(
            "value-changed", self._on_scroll)

        # Ctrl+scroll → zoom; uncondition scroll falls through to the
        # ScrolledWindow's own handler.
        wheel = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self._on_wheel)
        self.scrolled.add_controller(wheel)

        # Keyboard shortcuts.
        sc = Gtk.ShortcutController()
        for trigger, fn in [
            ("Page_Up",        lambda *_: self._goto(self.current_page - 1)),
            ("Page_Down",      lambda *_: self._goto(self.current_page + 1)),
            ("<Control>Home",  lambda *_: self._goto(0)),
            ("<Control>End",   lambda *_: self._goto(self.n_pages - 1)),
            ("plus",           lambda *_: self._set_zoom(self.zoom * _ZOOM_STEP)),
            ("<Control>plus",  lambda *_: self._set_zoom(self.zoom * _ZOOM_STEP)),
            ("minus",          lambda *_: self._set_zoom(self.zoom / _ZOOM_STEP)),
            ("<Control>minus", lambda *_: self._set_zoom(self.zoom / _ZOOM_STEP)),
            ("<Control>0",     lambda *_: self._set_zoom(1.0)),
            ("<Control>f",     lambda *_: self._focus_find()),
            ("F9",             lambda *_: self._toggle_sidebar()),
            ("F3",             lambda *_: self._find_step(+1)),
            ("<Shift>F3",      lambda *_: self._find_step(-1)),
            ("Escape",         lambda *_: self._clear_find()),
            # Alt-Left is the conventional "back" binding; Cmd-[ is
            # its macOS counterpart and this is a macOS-first app.
            ("<Alt>Left",           lambda *_: self._jump_back()),
            ("<Meta>bracketleft",   lambda *_: self._jump_back()),
            # Most of the app's shortcuts are this window's, so it
            # needs the way to see them more than the library does.
            ("<Control>question",   lambda *_: self._show_shortcuts()),
        ]:
            sc.add_shortcut(Gtk.Shortcut.new(
                trigger=Gtk.ShortcutTrigger.parse_string(trigger),
                action=Gtk.CallbackAction.new(
                    lambda *a, _fn=fn: (_fn(), True)[1])))
        self.add_controller(sc)

        self._refresh_sizes()
        self._update_page_indicator()

    # --- Layout / sizing ----------------------------------------------

    def _refresh_sizes(self):
        """Recompute every page's pixel size for the current zoom level
        and cache the cumulative y-offsets used for goto / scroll-to-page."""
        y = 0
        for i, da in enumerate(self.page_widgets):
            page = self.doc.get_page(i)
            pw_pt, ph_pt = page.get_size()
            pw = int(pw_pt * self.zoom)
            ph = int(ph_pt * self.zoom)
            da.set_content_width(pw)
            da.set_content_height(ph)
            da.queue_draw()
            self.page_y[i] = y
            self.page_h[i] = ph
            y += ph + _PAGE_SPACING
        self.page_total_lbl.set_text(" / {}".format(self.n_pages))
        self.zoom_lbl.set_text(" {:.0f}%".format(self.zoom * 100))

    # --- Page rendering -----------------------------------------------

    def _render_worker(self, pdf_path):
        """Render requested pages, one at a time, off the main thread.

        One thread, not one per page: a fleet of render threads would
        contend for the interpreter and for poppler exactly as the
        PDB indexer's did. It opens its own document handle, because
        two threads must not use one Poppler document."""
        doc = open_document(pdf_path)
        while not self._render_stop.is_set():
            if not self._pending_ev.wait(0.5):
                continue
            with self._render_lock:
                job = next_render_job(self._pending, self.current_page)
                if job is None:
                    self._pending_ev.clear()
                    continue
                zoom = self._pending.pop(job)
                if not self._pending:
                    self._pending_ev.clear()
            kind, page_idx = job
            if kind == "thumb":
                surf = render_page_surface(doc, page_idx, zoom)
                GLib.idle_add(self._thumb_rendered, page_idx, surf)
                continue
            if abs(zoom - self.zoom) > 1e-6:
                # The reader zoomed while this waited. Redraw rather
                # than drop it: the draw is what asks for a render, so
                # a silently discarded job leaves the page blank for
                # good.
                GLib.idle_add(self._redraw_page, page_idx)
                continue
            surf = render_page_surface(doc, page_idx, zoom)
            GLib.idle_add(self._page_rendered, page_idx, zoom, surf)

    def _stop_rendering(self, *_a):
        self._render_stop.set()
        self._pending_ev.set()
        # The window's close-request: a reference check stops too.
        self._ref_check_stop.set()
        return False

    def _redraw_page(self, page_idx):
        if 0 <= page_idx < len(self.page_widgets):
            self.page_widgets[page_idx].queue_draw()
        return False

    def _page_rendered(self, page_idx, zoom, surf):
        if surf is None or abs(zoom - self.zoom) > 1e-6:
            return self._redraw_page(page_idx)
        self._page_cache[page_idx] = (zoom, surf)
        keep = pages_to_keep(set(self._page_cache), self.current_page,
                             _PAGE_CACHE_MAX)
        for stale in set(self._page_cache) - keep:
            del self._page_cache[stale]
        return self._redraw_page(page_idx)

    def _request_render(self, page_idx, kind="page", zoom=None):
        if zoom is None:
            zoom = self.zoom
        job = (kind, page_idx)
        with self._render_lock:
            if abs(self._pending.get(job, -1) - zoom) < 1e-6:
                return                      # already waiting, same zoom
            self._pending[job] = zoom
        self._pending_ev.set()

    def _thumb_rendered(self, page_idx, surf):
        if surf is None:
            return False
        self._thumb_cache[page_idx] = surf
        keep = pages_to_keep(set(self._thumb_cache), self.current_page,
                             _THUMB_CACHE_MAX)
        for stale in set(self._thumb_cache) - keep:
            del self._thumb_cache[stale]
        area = self.thumb_widgets.get(page_idx)
        if area is not None:
            area.queue_draw()
        return False

    def _cached_surface(self, page_idx):
        got = self._page_cache.get(page_idx)
        if got is None:
            return None
        zoom, surf = got
        return surf if abs(zoom - self.zoom) < 1e-6 else None

    def _page_near_viewport(self, page_idx):
        adj = self.scrolled.get_vadjustment()
        return page_is_near(self.page_y[page_idx], self.page_h[page_idx],
                            adj.get_value(), adj.get_page_size(),
                            _RENDER_MARGIN_PX)

    def _draw_one_page(self, _area, cr, _w, _h, page_idx):
        page = self.doc.get_page(page_idx)
        pw, ph = page.get_size()

        # The sheet of paper, always — a page whose render has not
        # arrived shows blank rather than showing through.
        cr.save()
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(0, 0, pw * self.zoom, ph * self.zoom)
        cr.fill()
        surf = self._cached_surface(page_idx)
        if surf is not None:
            cr.set_source_surface(surf, 0, 0)
            cr.paint()
        elif self._page_near_viewport(page_idx):
            self._request_render(page_idx)
        cr.restore()

        cr.scale(self.zoom, self.zoom)

        # Saved highlights (annotation layer). Stored quads are in PDF
        # points with y-down-from-top, so they render directly under
        # cr.scale(zoom, zoom).
        for h in self.highlights:
            if h.get("page") != page_idx:
                continue
            cr.set_source_rgba(*_HIGHLIGHT_FILL)
            for q in h.get("quads") or []:
                if len(q) == 4:
                    cr.rectangle(q[0], q[1], q[2], q[3])
                    cr.fill()
            # Margin sticky-note marker for highlights with a comment.
            if (h.get("comment") or "").strip():
                # Pick the topmost quad to anchor the icon.
                top_quad = min(h["quads"], key=lambda q: q[1]) if h.get("quads") else None
                if top_quad:
                    self._draw_comment_marker(cr, top_quad, ph, pw)

        # In-progress drag rectangle (visual feedback only).
        ds = self._drag_state.get(page_idx)
        if ds:
            x = min(ds["start_x"], ds["cur_x"])
            y = min(ds["start_y"], ds["cur_y"])
            w = abs(ds["cur_x"] - ds["start_x"])
            h = abs(ds["cur_y"] - ds["start_y"])
            cr.set_source_rgba(0.2, 0.5, 0.9, 0.18)
            cr.rectangle(x, y, w, h)
            cr.fill()
            cr.set_source_rgba(0.2, 0.5, 0.9, 0.55)
            cr.set_line_width(1.0 / self.zoom)
            cr.rectangle(x, y, w, h)
            cr.stroke()

        # Find-in-page highlights. Poppler.find_text returns rectangles
        # in PDF coordinates with y growing upward from the page bottom;
        # convert by reflecting y about the page height.
        for i, (pi, rect) in enumerate(self.find_results):
            if pi != page_idx:
                continue
            x = rect.x1
            y = ph - rect.y2
            w = rect.x2 - rect.x1
            h = rect.y2 - rect.y1
            if i == self.find_idx:
                cr.set_source_rgba(1.0, 0.55, 0.0, 0.55)   # current → orange
            else:
                cr.set_source_rgba(1.0, 0.95, 0.0, 0.40)   # others  → yellow
            cr.rectangle(x, y, w, h)
            cr.fill()

    def _draw_comment_marker(self, cr, quad, ph, pw):
        """Tiny note marker pinned to the right edge of the page,
        next to the highlight. Filled with the same yellow as the
        highlight (via _COMMENT_MARKER_FILL) so the highlight, the
        marker, and the card-level chip all read as one signal."""
        x = pw - 14
        y = max(2, quad[1] - 2)
        cr.set_source_rgba(*_COMMENT_MARKER_FILL)
        cr.rectangle(x, y, 12, 10)
        cr.fill()
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.6)
        cr.set_line_width(0.8)
        cr.rectangle(x, y, 12, 10)
        cr.stroke()

    # --- Navigation ----------------------------------------------------

    def _goto(self, n):
        if n < 0:
            n = 0
        if n >= self.n_pages:
            n = self.n_pages - 1
        self.current_page = n
        # Scroll so this page's top edge is at the viewport's top.
        # GLib.idle_add lets layout settle first if the box hasn't
        # been allocated yet.
        def _do_scroll():
            adj = self.scrolled.get_vadjustment()
            adj.set_value(self.page_y[n])
            return False
        GLib.idle_add(_do_scroll)
        self._update_page_indicator()

    def _on_page_entered(self, entry):
        try:
            n = int(entry.get_text()) - 1
        except ValueError:
            n = self.current_page
        self._goto(n)

    def _on_scroll(self, adj):
        """Update the page indicator based on which page occupies the
        viewport's vertical centre."""
        target = adj.get_value() + adj.get_page_size() / 2
        new_page = self._page_for_y(target)
        if new_page != self.current_page:
            self.current_page = new_page
            self._update_page_indicator()
        self._draw_pages_coming_into_view()

    def _draw_pages_coming_into_view(self):
        """Ask GTK to redraw pages that have scrolled close enough to
        be worth rendering. Scrolling only translates render nodes it
        already has, so without this a page that was culled when it
        was off-screen would stay blank for ever."""
        for i in range(self.n_pages):
            if (self._cached_surface(i) is None
                    and self._page_near_viewport(i)):
                self.page_widgets[i].queue_draw()

    def _page_for_y(self, y):
        # Linear scan; n_pages is typically tens, so this is fine.
        for i in range(self.n_pages):
            page_top = self.page_y[i]
            page_bottom = page_top + self.page_h[i]
            if y < page_bottom:
                return i
        return self.n_pages - 1

    def _update_page_indicator(self):
        # Avoid feedback loop with `activate`: only set if different.
        target = str(self.current_page + 1)
        if self.page_entry.get_text() != target:
            self.page_entry.set_text(target)

    # --- Zoom ----------------------------------------------------------

    def _set_zoom(self, z):
        z = max(_ZOOM_MIN, min(z, _ZOOM_MAX))
        if abs(z - self.zoom) < 1e-6:
            return
        # Preserve the document position under the viewport centre across
        # the zoom change.
        adj = self.scrolled.get_vadjustment()
        anchor_y_doc = (adj.get_value() + adj.get_page_size() / 2)
        anchor_page = self._page_for_y(anchor_y_doc)
        # Fraction of the page the anchor sits at.
        frac = ((anchor_y_doc - self.page_y[anchor_page])
                / max(1.0, self.page_h[anchor_page]))

        self.zoom = z
        # Every cached surface was rendered for the old zoom.
        self._page_cache.clear()
        self._refresh_sizes()

        new_y = (self.page_y[anchor_page]
                 + frac * self.page_h[anchor_page]
                 - adj.get_page_size() / 2)
        GLib.idle_add(lambda: (adj.set_value(max(0, new_y)), False)[1])

    def _fit_width(self):
        page = self.doc.get_page(self.current_page)
        w_pt, _ = page.get_size()
        avail = self.scrolled.get_allocated_width() - 24
        if avail > 0 and w_pt > 0:
            self._set_zoom(avail / w_pt)

    def _on_wheel(self, controller, _dx, dy):
        state = controller.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK:
            if dy < 0:
                self._set_zoom(self.zoom * _ZOOM_STEP)
            elif dy > 0:
                self._set_zoom(self.zoom / _ZOOM_STEP)
            return True   # consumed
        return False      # ScrolledWindow does the actual scrolling

    # --- Highlights index ----------------------------------------------

    # --- Sidebar ------------------------------------------------------

    def _build_sidebar(self):
        """Contents and highlights, in one sidebar with a mode
        switcher along the bottom — both answer "where is that bit of
        this paper?", so they belong in one place rather than in a
        sidebar and a popover that cannot be open at once."""
        ensure_bundled_icons()
        self.sidebar_stack = Gtk.Stack()
        self.sidebar_stack.set_vexpand(True)
        self.sidebar_stack.set_transition_type(
            Gtk.StackTransitionType.CROSSFADE)

        self.thumb_widgets = {}
        self.thumb_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                 spacing=10)
        self.thumb_box.set_margin_top(10)
        self.thumb_box.set_margin_bottom(10)
        self.thumb_scroller = _scroller(self.thumb_box)
        self.thumb_scroller.get_vadjustment().connect(
            "value-changed", lambda _a: self._draw_thumbs_coming_into_view())
        _add_mode(self.sidebar_stack, self.thumb_scroller, "thumbnails",
                  "Pages", "view-grid-symbolic")

        self.outline_list = Gtk.ListBox()
        self.outline_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.outline_list.add_css_class("navigation-sidebar")
        _add_mode(self.sidebar_stack, _scroller(self.outline_list),
                  "outline", "Contents", "alexandria-outline-symbolic")

        self.highlight_list = Gtk.ListBox()
        self.highlight_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.highlight_list.add_css_class("navigation-sidebar")
        _add_mode(self.sidebar_stack, _scroller(self.highlight_list),
                  "highlights", "Highlights",
                  "alexandria-highlighter-symbolic")

        switcher = Gtk.StackSwitcher()
        switcher.set_stack(self.sidebar_stack)
        switcher.set_halign(Gtk.Align.CENTER)
        switcher.set_margin_top(6)
        switcher.set_margin_bottom(6)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.sidebar_stack)
        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        box.append(switcher)

        self._fill_thumbnails()
        n_outline = self._fill_outline()
        self.refresh_sidebar_highlights()
        self.sidebar_stack.set_visible_child_name(
            initial_sidebar_mode(bool(n_outline)))
        self.sidebar_stack.connect(
            "notify::visible-child",
            lambda *_a: self._draw_thumbs_coming_into_view())
        return box

    def _fill_thumbnails(self):
        """One small page image each, for the half of a library whose
        PDFs carry no table of contents — and for finding a figure you
        remember the look of rather than the name of."""
        for i in range(self.n_pages):
            pw_pt, ph_pt = self.doc.get_page(i).get_size()
            zoom = thumbnail_zoom(pw_pt, _THUMB_WIDTH)
            area = Gtk.DrawingArea()
            area.set_content_width(_THUMB_WIDTH)
            area.set_content_height(max(1, int(ph_pt * zoom)))
            area.set_draw_func(self._draw_thumb, i)
            area.set_halign(Gtk.Align.CENTER)
            area.add_css_class("card")
            self.thumb_widgets[i] = area

            num = Gtk.Label(label=str(i + 1))
            num.add_css_class("dim-label")
            num.add_css_class("numeric")

            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            cell.append(area)
            cell.append(num)
            click = Gtk.GestureClick()
            # `_goto` counts from zero, and `i` already is a page
            # index — the `+ 1` belongs to the label above, which is
            # what the reader reads, not to the jump. Clicking the
            # cell labelled "2" used to arrive at page 3.
            click.connect("released", lambda *_a, p=i: self._goto(p))
            cell.add_controller(click)
            cell.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
            self.thumb_box.append(cell)

    def _draw_thumb(self, _area, cr, w, h, page_idx):
        cr.set_source_rgb(1, 1, 1)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        surf = self._thumb_cache.get(page_idx)
        if surf is not None:
            cr.set_source_surface(surf, 0, 0)
            cr.paint()
        elif self._thumb_near_viewport(page_idx):
            pw_pt, _ph = self.doc.get_page(page_idx).get_size()
            self._request_render(page_idx, kind="thumb",
                                 zoom=thumbnail_zoom(pw_pt, _THUMB_WIDTH))

    def _thumb_near_viewport(self, page_idx):
        """Only ask for thumbnails the reader can nearly see, and only
        while the thumbnails mode is showing — otherwise opening a
        56-page paper would quietly render 56 images nobody asked
        for."""
        if self.sidebar_stack.get_visible_child_name() != "thumbnails":
            return False
        area = self.thumb_widgets.get(page_idx)
        if area is None:
            return False
        ok, rect = area.compute_bounds(self.thumb_box)
        if not ok:
            return False
        adj = self.thumb_scroller.get_vadjustment()
        return page_is_near(rect.origin.y, rect.size.height,
                            adj.get_value(), adj.get_page_size(),
                            _RENDER_MARGIN_PX)

    def _draw_thumbs_coming_into_view(self):
        for i, area in self.thumb_widgets.items():
            if i not in self._thumb_cache and self._thumb_near_viewport(i):
                area.queue_draw()

    def _fill_outline(self):
        entries = outline_entries(self.doc, self.pdf_path)
        if not entries:
            self.outline_list.append(_sidebar_placeholder(
                "This PDF has no table of contents"))
            return 0
        for e in entries:
            self.outline_list.append(self._build_outline_row(e))
        return len(entries)

    def _build_outline_row(self, entry):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_top(6)
        row.set_margin_bottom(6)
        row.set_margin_end(6)
        # Nesting shown by indent. Capped so a deeply nested outline
        # does not squeeze its own titles into a column of one word.
        row.set_margin_start(6 + 12 * min(entry["depth"], 4))

        title = Gtk.Label(label=entry["title"])
        title.set_xalign(0.0)
        title.set_wrap(True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        # A wrapping label reports whatever width its longest line
        # wants, which in a fixed-width sidebar overflows the
        # allocation arithmetic outright — GTK complained about
        # allocating a negative width. Capping it is the fix.
        title.set_max_width_chars(24)
        title.set_hexpand(True)
        if entry["depth"] == 0:
            title.add_css_class("heading")
        row.append(title)

        page = entry["page"]
        if page is not None:
            num = Gtk.Label(label=str(page + 1))
            num.add_css_class("dim-label")
            num.add_css_class("numeric")
            num.set_valign(Gtk.Align.START)
            row.append(num)

            click = Gtk.GestureClick()
            # Also an index, not a page number: `dest_page_index`
            # already turned Poppler's 1-based destination into one.
            click.connect("released",
                          lambda *_a, p=page: self._goto(p))
            row.add_controller(click)
            row.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
        return row

    def refresh_sidebar_highlights(self):
        """Rebuild the highlights mode. Called whenever a highlight is
        added, edited or deleted, so the list cannot go stale behind
        an open sidebar."""
        if getattr(self, "highlight_list", None) is None:
            return
        while True:
            child = self.highlight_list.get_first_child()
            if child is None:
                break
            self.highlight_list.remove(child)
        if not self.highlights:
            self.highlight_list.append(_sidebar_placeholder(
                "No highlights yet"
                if self.sidecar_path else
                "Highlights need a sidecar for this paper"))
            return
        for h in sorted(self.highlights, key=_highlight_order):
            self.highlight_list.append(self._build_highlight_row(h))

    def _on_sidebar_toggled(self, btn):
        self.split.set_show_sidebar(btn.get_active())

    def _show_shortcuts(self):
        try:
            from . import shortcuts as shortcuts_help
            shortcuts_help.present(self)
        except Exception as e:
            print("shortcuts window failed:", e)

    def _toggle_sidebar(self):
        self.sidebar_toggle.set_active(
            not self.sidebar_toggle.get_active())

    def _build_highlight_row(self, h):
        page = h.get("page", 0)
        text = h.get("text") or ""
        comment = h.get("comment") or ""

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_start(4)
        row.set_margin_end(4)
        row.set_margin_top(4)
        row.set_margin_bottom(4)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)

        snippet = _truncate(text, 120) if text else "(no text captured)"
        head = Gtk.Label()
        head.set_markup(
            "<small><b>p.{}</b></small>  {}".format(
                page + 1, GLib.markup_escape_text(snippet)))
        head.set_xalign(0.0)
        head.set_wrap(True)
        head.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        head.set_max_width_chars(26)
        info.append(head)
        if comment:
            cmt = Gtk.Label()
            cmt.set_markup("<small><i>{}</i></small>".format(
                GLib.markup_escape_text(_truncate(comment, 200))))
            cmt.set_xalign(0.0)
            cmt.set_wrap(True)
            cmt.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            cmt.set_max_width_chars(26)
            info.append(cmt)
        row.append(info)

        goto_btn = Gtk.Button.new_from_icon_name("go-next-symbolic")
        goto_btn.set_tooltip_text("Jump to highlight")
        goto_btn.add_css_class("flat")
        goto_btn.connect(
            "clicked",
            lambda _b, hh=h: self._scroll_to_highlight(hh))
        row.append(goto_btn)

        # The whole row navigates, not only the arrow. Contents and
        # Pages both go where you click, and the highlight's own text
        # is the obvious thing to aim at — reported as "navigation by
        # highlighted text is not working", which is exactly what
        # hitting a 16 px button instead looks like. The arrow stays
        # as the affordance that says the row goes somewhere.
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a, hh=h:
                      self._scroll_to_highlight(hh))
        row.add_controller(click)
        row.set_cursor(Gdk.Cursor.new_from_name("pointer", None))
        return row

    def _scroll_to_highlight(self, h):
        page = h.get("page", 0)
        if page < 0 or page >= self.n_pages:
            return
        quads = h.get("quads") or []
        # Use the topmost (smallest y) quad for the scroll target.
        if quads:
            y_pdf = min(q[1] for q in quads if len(q) >= 4)
        else:
            y_pdf = 0
        target_doc_y = self.page_y[page] + y_pdf * self.zoom
        adj = self.scrolled.get_vadjustment()
        new_y = max(0, target_doc_y - adj.get_page_size() / 3)
        GLib.idle_add(lambda: (adj.set_value(new_y), False)[1])
        self.current_page = page
        self._update_page_indicator()

    # --- Find in PDF ---------------------------------------------------

    def _focus_find(self):
        self.find_entry.grab_focus()
        self.find_entry.select_region(0, -1)

    def _on_find_changed(self, entry):
        # Don't trigger a fresh search on every keystroke — wait for
        # Enter via _on_find_activate. Just clear stale results so the
        # highlights disappear while the user is typing a new query.
        if entry.get_text() != self.find_query:
            self._reset_results()

    def _on_find_activate(self, entry):
        query = entry.get_text().strip()
        if not query:
            self._clear_find()
            return
        if query == self.find_query and self.find_results:
            # Same query → step to next.
            self._find_step(+1)
            return
        self._do_search(query)

    def _do_search(self, query):
        self.find_query = query
        results = []
        for i in range(self.n_pages):
            try:
                rects = self.doc.get_page(i).find_text(query) or []
            except Exception:
                rects = []
            for r in rects:
                results.append((i, r))
        self.find_results = results
        self.find_idx = 0 if results else -1
        self._update_find_count()
        if self.find_idx >= 0:
            self._scroll_to_current_match()
        self._redraw_all()

    def _find_step(self, delta):
        if not self.find_results:
            # No active search; treat F3 as "search whatever's in the entry"
            text = self.find_entry.get_text().strip()
            if text:
                self._do_search(text)
            return
        n = len(self.find_results)
        self.find_idx = (self.find_idx + delta) % n
        self._update_find_count()
        self._scroll_to_current_match()
        self._redraw_all()

    def _scroll_to_current_match(self):
        if self.find_idx < 0 or self.find_idx >= len(self.find_results):
            return
        page_idx, rect = self.find_results[self.find_idx]
        page = self.doc.get_page(page_idx)
        _, ph = page.get_size()
        # Top of result in widget pixels (y_pdf measured from page bottom).
        y_in_page = (ph - rect.y2) * self.zoom
        target = self.page_y[page_idx] + y_in_page
        adj = self.scrolled.get_vadjustment()
        # Centre-ish: aim for one third from the top so context is visible.
        new_y = target - adj.get_page_size() / 3
        GLib.idle_add(lambda: (adj.set_value(max(0, new_y)), False)[1])
        self.current_page = page_idx
        self._update_page_indicator()

    def _update_find_count(self):
        if not self.find_results:
            if self.find_query:
                self.find_count_lbl.set_text("0 matches")
            else:
                self.find_count_lbl.set_text("")
            return
        self.find_count_lbl.set_text("{} of {}".format(
            self.find_idx + 1, len(self.find_results)))

    def _reset_results(self):
        self.find_results = []
        self.find_idx = -1
        self.find_query = ""
        self._update_find_count()
        self._redraw_all()

    def _clear_find(self):
        self.find_entry.set_text("")
        self._reset_results()

    def _redraw_all(self):
        for w in self.page_widgets:
            w.queue_draw()

    # --- Annotation layer ---------------------------------------------

    def _load_citation_links(self, pdf_path):
        """Worker thread: build the citation-link map and hand it to
        the main loop. Failures leave the map empty — the PDF still
        reads, its citations just aren't clickable."""
        try:
            links = build_citation_links(pdf_path)
        except Exception as e:
            if self.sidecar_path:
                print("[viewer] citation links failed for {}: {}".format(
                    pdf_path, e))
            else:
                # Not in the library: perhaps a manuscript under
                # review, which the log (attached to bug reports) must
                # not name. The exception's text can hold the path.
                print("[viewer] citation links failed: {}".format(
                    type(e).__name__))
            links = {}
        GLib.idle_add(self._apply_citation_links, links)

    def _apply_citation_links(self, links):
        self.citation_links = links or {}
        self._citation_links_ready = True
        # Hover cursors are cached per page against the old (empty)
        # map; drop the cache so links become clickable immediately.
        self._cursor_over_link = {}
        # The page widgets were built before this map existed, and
        # _attach_link_motion_controller skips pages with no links —
        # so at build time every page was skipped. Attach them now
        # that we know which pages have any.
        for page_idx in self.citation_links:
            if 0 <= page_idx < len(self.page_widgets):
                self._attach_link_motion_controller(
                    self.page_widgets[page_idx], page_idx)
        return False

    def _load_highlights(self):
        if not self.sidecar_path:
            return
        try:
            rec = sidecar_mod.read(self.sidecar_path)
        except Exception:
            return
        self.highlights = list(rec.get("highlights") or [])

    def _save_highlights(self):
        self.refresh_sidebar_highlights()
        if not self.sidecar_path:
            return
        try:
            rec = sidecar_mod.read(self.sidecar_path)
        except Exception:
            # No sidecar yet — bail rather than constructing a half-record.
            return
        rec["highlights"] = self.highlights
        try:
            sidecar_mod.write(self.sidecar_path, rec)
        except Exception as e:
            print("viewer: sidecar write failed:", e)
            return
        # Tell the library window to refresh — the watcher
        # suppresses our own sidecar writes, so the comment-count
        # chip wouldn't update otherwise. Debounced on the browser
        # side, so save-spamming is fine.
        pw = self.parent_window
        if pw is not None and hasattr(pw, "notify_sidecar_changed"):
            try:
                pw.notify_sidecar_changed("annotation saved")
            except Exception:
                pass

    def _attach_click_controller(self, da, page_idx):
        """Per-page primary-button click. Handles citation-link jumps
        (always available) and existing-highlight popovers (when a
        sidecar is loaded)."""
        click = Gtk.GestureClick.new()
        click.set_button(Gdk.BUTTON_PRIMARY)
        click.connect(
            "released",
            lambda g, n, x, y, _i=page_idx: self._on_page_click(g, n, x, y, _i))
        da.add_controller(click)

    def _attach_annotation_controllers(self, da, page_idx):
        """Per-page drag — selection → highlight popover. Click is
        wired separately by `_attach_click_controller` because
        citation links should work even when no sidecar is loaded."""
        drag = Gtk.GestureDrag.new()
        drag.set_button(Gdk.BUTTON_PRIMARY)
        drag.connect("drag-begin",
                     lambda g, sx, sy, _i=page_idx: self._on_drag_begin(g, sx, sy, _i))
        drag.connect("drag-update",
                     lambda g, dx, dy, _i=page_idx: self._on_drag_update(g, dx, dy, _i))
        drag.connect("drag-end",
                     lambda g, dx, dy, _i=page_idx: self._on_drag_end(g, dx, dy, _i))
        da.add_controller(drag)

    # Coord helpers: widget pixels → PDF points (y-down-from-top).
    def _to_pdf(self, x_widget, y_widget):
        if self.zoom <= 0:
            return x_widget, y_widget
        return x_widget / self.zoom, y_widget / self.zoom

    # --- Drag selection -----------------------------------------------

    def _on_drag_begin(self, gesture, sx, sy, page_idx):
        x, y = self._to_pdf(sx, sy)
        self._drag_state[page_idx] = {
            "start_x": x, "start_y": y, "cur_x": x, "cur_y": y,
            "start_widget": (sx, sy),
        }

    def _on_drag_update(self, gesture, dx, dy, page_idx):
        ds = self._drag_state.get(page_idx)
        if not ds:
            return
        sx, sy = ds["start_widget"]
        cx, cy = self._to_pdf(sx + dx, sy + dy)
        ds["cur_x"], ds["cur_y"] = cx, cy
        self.page_widgets[page_idx].queue_draw()

    def _on_drag_end(self, gesture, dx, dy, page_idx):
        ds = self._drag_state.pop(page_idx, None)
        if not ds:
            return
        self.page_widgets[page_idx].queue_draw()
        # Tiny drags = treat as a click; the click controller already
        # handled hit-testing, so just bail.
        if abs(dx) + abs(dy) < 4:
            return

        # Pass the actual drag start and end (in document order). Flowing
        # selection needs direction; rectangular bbox would just grab
        # everything between two corners regardless of column layout.
        sel_text, quads = self._extract_selection(
            page_idx,
            ds["start_x"], ds["start_y"],
            ds["cur_x"], ds["cur_y"])
        if not quads:
            return
        # Anchor the popover at the drag-end position in widget coords.
        sx, sy = ds["start_widget"]
        end_widget = (sx + dx, sy + dy)
        self._show_create_popover(page_idx, end_widget, sel_text, quads)

    def _extract_selection(self, page_idx, sx, sy, ex, ey):
        """Return (text, quads) for a flowing text selection between
        the drag start (sx, sy) and end (ex, ey), in widget-Y-down
        PDF points.

        Delegates to Poppler's own selection engine — the same code
        path Evince / GNOME Papers use — instead of re-deriving
        column flow from `get_text_layout()`. Poppler interprets the
        rectangle as "select from the start point to the stop point
        following reading order", not as a bounding box, so the
        multi-column / left-margin-metadata layouts that defeated
        the old heuristic now work.

        `quads` keeps its existing contract: a list of
        `[x, y_top, w, h]` in PDF points, origin top-left, Y-down —
        exactly what `get_selected_region(scale=1.0, …)` yields, so
        hit-testing (`_on_page_click`), the highlight renderer, and
        the sidecar format are all unchanged."""
        try:
            if not (0 <= page_idx < self.doc.get_n_pages()):
                return "", []
            page = self.doc.get_page(page_idx)
        except Exception:
            page = None
        if page is None:
            return "", []

        # Poppler-glib selection uses a top-left origin, Y down, in
        # PDF points at scale 1.0 — the same convention the drag
        # coords are already in. x1,y1 = drag start; x2,y2 = drag
        # end. Poppler orders them by reading flow internally, so we
        # don't pre-sort the corners.
        rect = Poppler.Rectangle()
        rect.x1, rect.y1 = sx, sy
        rect.x2, rect.y2 = ex, ey

        style = Poppler.SelectionStyle.GLYPH
        try:
            sel_text = page.get_selected_text(style, rect) or ""
        except Exception:
            sel_text = ""
        sel_text = sel_text.strip()

        quads = []
        try:
            region = page.get_selected_region(1.0, style, rect)
        except Exception:
            region = None
        if region is not None:
            for i in range(region.num_rectangles()):
                rr = region.get_rectangle(i)
                if rr.width <= 0 or rr.height <= 0:
                    continue
                quads.append([float(rr.x), float(rr.y),
                              float(rr.width), float(rr.height)])

        if not quads:
            return "", []
        return sel_text, quads

    # --- Click on existing highlight ----------------------------------

    def _on_page_click(self, gesture, n_press, x_widget, y_widget, page_idx):
        if n_press != 1:
            return
        x, y = self._to_pdf(x_widget, y_widget)
        # Citation links first — they don't depend on the sidecar and
        # take precedence over highlight hit-testing because publishers
        # place citation rects on tiny [N] glyphs that rarely overlap a
        # highlight anyway.
        if self._handle_citation_click(page_idx, x, y):
            return
        for h in self.highlights:
            if h.get("page") != page_idx:
                continue
            for q in h.get("quads") or []:
                if (q[0] <= x <= q[0] + q[2]
                        and q[1] <= y <= q[1] + q[3]):
                    self._show_edit_popover(h, page_idx,
                                            (x_widget, y_widget))
                    return

    def _citation_at(self, page_idx, x_pdf, y_pdf_down):
        """Return the citation-link entry covering `(x, y)` on this
        page, or None. Link rects from `pdf_links.read_citation_links`
        are in PDF user space (origin bottom-left, y up); incoming
        coords are in the viewer's PDF-points-y-down convention."""
        links = self.citation_links.get(page_idx)
        if not links:
            return None
        _, ph = self.doc.get_page(page_idx).get_size()
        for entry in links:
            rect = entry[0]
            x1, y1_up, x2, y2_up = rect
            x_lo, x_hi = (x1, x2) if x1 <= x2 else (x2, x1)
            y_top_down = ph - max(y1_up, y2_up)
            y_bot_down = ph - min(y1_up, y2_up)
            if (x_lo <= x_pdf <= x_hi
                    and y_top_down <= y_pdf_down <= y_bot_down):
                return entry
        return None

    def _handle_citation_click(self, page_idx, x_pdf, y_pdf_down):
        """Returns True when a citation link was hit and handled.

        **The reference comes to the reader, not the reader to the
        reference.** The popover has always shown the full entry text,
        so moving the reader to the bibliography *and* showing them
        the entry they had been moved to was doing the job twice — and
        the move is the half with a cost, because it has to be undone
        to get back to the sentence. So when the entry's text is known
        the page stays where it is and only the popover opens; "Go to
        reference" in it still makes the trip on request.

        **The jump is the fallback, for when there is nothing to
        show:** an entry the bibliography parser could not recover, or
        a link with no reference number. Then moving to where the link
        points is all there is, and today's behaviour — save the spot,
        jump, open the popover — is kept."""
        entry = self._citation_at(page_idx, x_pdf, y_pdf_down)
        if entry is None:
            return False
        _rect, target_page, target_top, ref_n = entry
        context = None
        if ref_n is not None:
            # "How did *this* paper characterise the work it's citing?"
            # — the sentence around the marker just clicked. Computed
            # here, while we still know which rect was hit; the
            # popover only knows the reference number, and a shared
            # citation like "(6, 7)" would otherwise be ambiguous.
            context = references_pdf.citation_context(
                self.doc.get_page(page_idx), _rect)
            if self._has_reference_text(ref_n):
                # Idle-add rather than popping up from inside the click
                # gesture: a popup mapped while the gesture still holds
                # its implicit grab fails with "Tried to map a grabbing
                # popup with a non-top most parent".
                GLib.idle_add(
                    self._show_reference_popover, ref_n, target_page,
                    target_top, context, False)
                return True
        # Save the spot before moving, so the reader can get back to
        # the sentence they were in the middle of.
        self._push_jump_origin()
        self._jump_to(target_page, target_top)
        if ref_n is not None:
            # Idle-add so layout has scrolled before the popover opens.
            GLib.idle_add(
                self._show_reference_popover, ref_n, target_page,
                target_top, context, True)
        return True

    def _has_reference_text(self, ref_n):
        """True when the bibliography gave us this entry's text — the
        test for whether the popover can stand in for the jump.

        Parsing is lazy and cached (`_ensure_bibliography_parsed`), so
        the first citation clicked pays for it here rather than a
        moment later inside the popover; later clicks are a dict
        lookup."""
        self._ensure_bibliography_parsed()
        entry = (self._bibliography_by_n or {}).get(ref_n)
        return bool(entry and (entry.get("text") or "").strip())

    def _attach_link_motion_controller(self, da, page_idx):
        """Toggle the pointer cursor over citation links so the user
        knows they're clickable, like Preview's hand cursor. Skip
        pages with no links — no point paying for motion events
        we'd just ignore."""
        if page_idx not in self.citation_links:
            return
        motion = Gtk.EventControllerMotion.new()
        motion.connect(
            "motion",
            lambda c, x, y, _i=page_idx: self._on_link_motion(x, y, _i))
        motion.connect(
            "leave",
            lambda c, _i=page_idx: self._set_link_cursor(_i, False))
        da.add_controller(motion)

    def _on_link_motion(self, x_widget, y_widget, page_idx):
        x, y = self._to_pdf(x_widget, y_widget)
        self._set_link_cursor(
            page_idx, self._citation_at(page_idx, x, y) is not None)

    def _set_link_cursor(self, page_idx, over_link):
        # Only touch the cursor on transitions; motion events fire
        # at pointer-poll rate and most of them stay on the same side
        # of the link boundary.
        if self._cursor_over_link.get(page_idx) == over_link:
            return
        self._cursor_over_link[page_idx] = over_link
        self.page_widgets[page_idx].set_cursor_from_name(
            "pointer" if over_link else None)

    # --- Reference popover (after a citation jump) --------------------

    def _ensure_bibliography_parsed(self):
        """Bibliography entries keyed by ref number, cached on first
        access (parsing scans the whole PDF, so it waits until the
        user actually clicks a citation).

        Prefers the stored JATS when this paper has it: the entries
        are delimited by the publisher rather than recovered from
        the page, and 86% of them carry a DOI outright (measured
        over this library), so resolving a reference needs no search
        at all. Falls back to parsing the PDF when there is no JATS,
        or when it holds no reference list."""
        if self._bibliography_by_n is not None:
            return
        entries = []
        try:
            entries = jats.parse_ref_list(jats.jats_path(self.pdf_path))
        except Exception:
            entries = []
        self._bibliography_source = "jats" if entries else "pdf"
        if not entries:
            try:
                entries = references_pdf.parse_bibliography(self.pdf_path)
            except Exception:
                entries = []
        self._bibliography_by_n = {e["n"]: e for e in entries}

    def _show_reference_popover(self, ref_n, target_page, target_top,
                                context=None, jumped=True):
        """Toolbar-anchored popover for the citation the user just
        clicked. Shows the parsed entry text immediately, kicks off
        OpenAlex resolution in a background thread, and once resolved
        offers Add-to-library / Add+try-PDF actions.

        `jumped` says whether the click already moved the reader to the
        bibliography. Usually it did not — the popover *is* the
        reference — and then "Go to reference" offers the trip for the
        cases where seeing the entry in place is worth something:
        confirming the resolution landed on the right entry, or looking
        at what else that paper cites nearby. `target_page` /
        `target_top` are where that trip goes. The popover itself
        anchors to `self.ref_btn` in the toolbar either way.

        `context` is the sentence the citation appeared in, or None
        when it couldn't be recovered — see
        `references_pdf.citation_context`."""
        self._ensure_bibliography_parsed()
        entry = self._bibliography_by_n.get(ref_n) or {
            "n": ref_n,
            "text": "(this entry wasn't parsed from the bibliography)",
            "doi": None,
        }

        # Tear down any prior popover so it doesn't linger as an
        # orphan child of `ref_btn`.
        if self._reference_popover is not None:
            try:
                self._reference_popover.popdown()
            except Exception:
                pass
            self._reference_popover = None

        pop = Gtk.Popover()
        pop.set_has_arrow(True)
        pop.set_size_request(460, -1)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        # Author-year bibliographies get a "(Sheldrick, 2008)" label
        # — what the user sees in the body text. Numbered keep the
        # "[N]" label.
        if entry.get("surname") and entry.get("year"):
            ref_label = "({}, {}{})".format(
                entry["surname"], entry["year"],
                entry.get("suffix") or "")
        else:
            ref_label = "[{}]".format(ref_n)
        header = Gtk.Label(xalign=0.0)
        header.set_markup(
            "<b>Reference {}</b>".format(
                GLib.markup_escape_text(ref_label)))
        outer.append(header)

        entry_lbl = Gtk.Label(xalign=0.0)
        entry_lbl.set_wrap(True)
        entry_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        entry_lbl.set_max_width_chars(58)
        entry_lbl.set_selectable(True)
        entry_lbl.set_text(entry["text"])
        outer.append(entry_lbl)

        # The citing sentence, above the network-dependent part: it
        # comes from the page we're already looking at, so it should
        # be readable immediately rather than after a lookup.
        if context:
            cited_as = Gtk.Label(xalign=0.0)
            cited_as.set_wrap(True)
            cited_as.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            cited_as.set_max_width_chars(58)
            cited_as.set_selectable(True)
            cited_as.set_markup(
                "<small>Cited here as:</small>\n<i>“{}”</i>".format(
                    GLib.markup_escape_text(context)))
            outer.append(cited_as)

        status = Gtk.Label(xalign=0.0)
        status.set_wrap(True)
        status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        status.set_max_width_chars(58)
        status.set_markup(
            "<small><i>Looking up on OpenAlex…</i></small>")
        outer.append(status)

        # Filled in once resolution settles: title/meta + action buttons.
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.append(content)

        # "Done with this reference" — the popover is where the
        # reader's attention is once they've finished, so offer the
        # return trip here as well as on the toolbar. Appended to
        # `outer` rather than `content` so it's usable immediately,
        # without waiting for OpenAlex resolution to settle.
        back_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        # Label only, like the other popover actions — in GTK4
        # `set_icon_name` would replace the label rather than sit
        # beside it, and Adw isn't imported here for ButtonContent.
        back_btn = Gtk.Button(label="Back to text")
        back_btn.set_tooltip_text(
            "Return to the citation you jumped from (Alt-Left)")
        back_btn.connect("clicked", self._on_popover_back)

        def _refresh_back(*_args):
            # The popover outlives the return trip — ref_btn keeps it
            # around so the reference can be consulted again — so this
            # runs each time it is shown, not only when it is built.
            # After a fallback jump the button is always there and
            # greys out once the reader has gone back: a live-looking
            # button that does nothing is worse than a greyed one.
            # When the click did not jump, there is nothing to go back
            # *to* until "Go to reference" has been used, so until
            # then the button is not shown at all.
            live = bool(self._jump_stack)
            back_btn.set_sensitive(live)
            if not jumped:
                back_btn.set_visible(live)

        # The jump, now on request rather than by default. Only offered
        # when the click did not already make it: after a fallback jump
        # the reader is standing on the entry, and a second press would
        # stack a redundant "back" step.
        if not jumped:
            goto_btn = Gtk.Button(label="Go to reference")
            goto_btn.set_tooltip_text(
                "Show this entry in the paper's bibliography — "
                "Back to text (Alt-Left) returns here")

            def _go(_b, _page=target_page, _top=target_top):
                self._push_jump_origin()
                self._jump_to(_page, _top)
                _refresh_back()
            goto_btn.connect("clicked", _go)
            back_row.append(goto_btn)

        _refresh_back()
        pop.connect("show", _refresh_back)
        back_row.append(back_btn)
        outer.append(back_row)

        pop.set_child(outer)
        self._reference_popover = pop
        # Anchor to the toolbar button. Setting the popover on a
        # MenuButton makes the button toggle it for free, and the
        # button stays visible so the user can re-open the popover
        # after dismissing it.
        self.ref_btn.set_label("Reference {}".format(ref_label))
        self.ref_btn.set_visible(True)
        self.ref_btn.set_popover(pop)
        self.ref_btn.popup()
        # Selectable GtkLabels auto-select-all on focus, so the entry
        # text arrives pre-selected; clear it once after popup so the
        # user starts with no selection but the label stays selectable
        # for on-demand copy-paste.
        GLib.idle_add(lambda: (entry_lbl.select_region(0, 0), False)[1])

        threading.Thread(
            target=self._resolve_reference_and_render,
            args=(entry, pop, status, content),
            daemon=True).start()
        return False  # so this can also be used as a GLib.idle_add target

    def _resolve_reference_and_render(self, entry, popover, status, content):
        resolved = self._resolve_reference_blocking(entry)
        GLib.idle_add(self._render_resolved_reference,
                      popover, status, content, entry, resolved)

    def _resolve_reference_blocking(self, entry):
        """Background-thread resolution. The entry's printed DOI if it
        has one, else a DOI found by `ref_check.find_entry_doi`'s chain
        (author-year search, Crossref's bibliographic matcher, then
        title search), then its metadata.

        Returns the normalised metadata dict from
        `metrics.resolve_doi`, or None if nothing matched."""
        doi, _strategy = find_entry_doi(entry)
        if not doi:
            return None
        # OpenAlex first, Crossref fallback: when OpenAlex is rate-limited
        # (easy to hit — it powers the rest of the app too) a bare
        # fetch_work_by_doi returns None and the popover would wrongly say
        # "couldn't find this paper". resolve_doi still returns the
        # Crossref metadata so the reference resolves regardless.
        return metrics.resolve_doi(doi)

    def _render_resolved_reference(self, popover, status, content,
                                   entry, resolved):
        # Popover may have been replaced or closed in the meantime.
        if popover is not self._reference_popover:
            return False
        if resolved is None:
            status.set_markup(
                "<small><i>Couldn't find this paper on OpenAlex or "
                "Crossref.</i></small>")
            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                              spacing=6)
            actions.set_halign(Gtk.Align.END)
            add_btn = Gtk.Button(label="Add as ghost")
            add_btn.set_tooltip_text(
                "Save what we parsed from the PDF as a metadata-only "
                "library entry.")
            add_btn.connect(
                "clicked",
                lambda _b: self._on_add_to_library(popover, entry, None, False))
            actions.append(add_btn)
            content.append(actions)
            return False
        # Check whether the resolved DOI already lives in the library
        # — in which case offering "Add to library" / "Add + try PDF"
        # is misleading. Replace those with a "Show in library" jump
        # button and switch the status line to make it clear.
        existing = None
        resolved_doi = resolved.get("doi")
        if (resolved_doi
                and self.parent_window is not None
                and hasattr(self.parent_window, "find_existing_by_doi")):
            try:
                existing = self.parent_window.find_existing_by_doi(
                    resolved_doi)
            except Exception:
                existing = None

        # When OpenAlex is rate-limited its own metadata is unavailable
        # and resolve_doi fell back to Crossref (openalex_id is None).
        # That's a good moment to (gently) let the user know they've spent
        # today's free OpenAlex allowance and can get their own free key —
        # rather than silently showing Crossref data or, worse, implying
        # the paper couldn't be found.
        from_crossref = resolved.get("openalex_id") is None
        if existing:
            status.set_markup(
                "<small><span foreground='#2a7a2a'>"
                "✓ Already in your library</span></small>")
            status.set_use_markup(True)
        elif from_crossref and metrics.openalex_rate_limited():
            status.set_markup(
                "<small><span alpha='75%'>Today's free OpenAlex allowance "
                "is used up — showing Crossref data. OpenAlex gives everyone "
                "a free daily budget; get your own key at "
                "<a href='https://openalex.org/settings/api'>openalex.org</a> "
                "to keep going.</span></small>")
            status.set_use_markup(True)
        else:
            status.set_markup(
                "<small><span alpha='75%'>Found:</span></small>")
        title_lbl = Gtk.Label(xalign=0.0)
        title_lbl.set_wrap(True)
        title_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title_lbl.set_max_width_chars(58)
        title_lbl.set_markup("<b>{}</b>".format(
            GLib.markup_escape_text(resolved.get("title") or "(untitled)")))
        content.append(title_lbl)
        bits = []
        fa, la = resolved.get("first_author"), resolved.get("last_author")
        if fa and la and fa != la:
            bits.append("{} → {}".format(fa, la))
        elif fa:
            bits.append(fa)
        if resolved.get("year"):
            bits.append(str(resolved["year"]))
        if resolved.get("journal"):
            bits.append(resolved["journal"])
        if resolved.get("citations"):
            bits.append("cited {}×".format(resolved["citations"]))
        if bits:
            meta = Gtk.Label(xalign=0.0)
            meta.set_wrap(True)
            meta.set_max_width_chars(58)
            meta.set_markup(
                "<small><span alpha='75%'>{}</span></small>".format(
                    GLib.markup_escape_text("  ·  ".join(bits))))
            content.append(meta)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions.set_halign(Gtk.Align.END)
        if resolved.get("doi"):
            doi_btn = Gtk.Button(label="Open DOI")
            doi_btn.connect(
                "clicked",
                lambda _b, d=resolved["doi"]:
                    Gio.AppInfo.launch_default_for_uri(
                        "https://doi.org/" + d, None))
            actions.append(doi_btn)
        if existing:
            show_btn = Gtk.Button(label="Show in library")
            show_btn.add_css_class("suggested-action")
            show_btn.connect(
                "clicked",
                lambda _b, p=existing.get("pdf_path"):
                    self._on_show_in_library(popover, p))
            actions.append(show_btn)
        else:
            add_btn = Gtk.Button(label="Add to library")
            add_btn.connect(
                "clicked",
                lambda _b: self._on_add_to_library(
                    popover, entry, resolved, False))
            actions.append(add_btn)
            if resolved.get("is_oa") or resolved.get("oa_url"):
                add_pdf_btn = Gtk.Button(label="Add + try PDF")
                add_pdf_btn.add_css_class("suggested-action")
                add_pdf_btn.set_tooltip_text(
                    "Add to library and try to download the "
                    "open-access PDF via OpenAlex.")
                add_pdf_btn.connect(
                    "clicked",
                    lambda _b: self._on_add_to_library(
                        popover, entry, resolved, True))
                actions.append(add_pdf_btn)
        content.append(actions)
        return False

    def _on_show_in_library(self, popover, pdf_path):
        """"Show in library" button on the citation popover when the
        resolved reference already exists in the library: ask the
        parent BrowserWindow to scroll its cards to the matching
        entry, then dismiss the popover."""
        if (self.parent_window is not None
                and hasattr(self.parent_window, "show_paper_in_library")):
            try:
                self.parent_window.show_paper_in_library(pdf_path)
            except Exception as e:
                print("viewer: show_paper_in_library failed:", e)
        try:
            popover.popdown()
        except Exception:
            pass

    def _on_add_to_library(self, popover, entry, resolved, also_get_pdf):
        if (self.parent_window is None
                or not hasattr(self.parent_window,
                               "add_reference_from_viewer")):
            print("viewer: parent doesn't expose add_reference_from_viewer")
            return
        br = _build_br(entry, resolved)

        def _on_done(success, message, label=None):
            try:
                popover.popdown()
            except Exception:
                pass
            # The browse window's status bar carries the user-visible
            # outcome; this print is just a developer crumb.
            print("viewer: add-reference:", message)
            return False
        self.parent_window.add_reference_from_viewer(
            br, also_get_pdf, _on_done)

    def _jump_to(self, page_idx, top_pdf_up=None):
        """Scroll so that y=`top_pdf_up` (PDF user-space, origin
        bottom-left) on `page_idx` lands at the top of the viewport.
        Falls back to the page's top edge when `top_pdf_up` is None
        or out of range — same effect as `_goto`."""
        if page_idx < 0 or page_idx >= self.n_pages:
            return
        self.current_page = page_idx
        _, ph_pt = self.doc.get_page(page_idx).get_size()
        offset_in_page = 0
        if top_pdf_up is not None and 0 <= top_pdf_up <= ph_pt:
            offset_in_page = (ph_pt - top_pdf_up) * self.zoom
        target_y = self.page_y[page_idx] + offset_in_page

        def _do_scroll():
            adj = self.scrolled.get_vadjustment()
            adj.set_value(target_y)
            return False
        GLib.idle_add(_do_scroll)
        self._update_page_indicator()

    # --- Jump history ("back to where I was") --------------------------

    def _on_popover_back(self, _btn):
        """"Back to text" inside the reference popover: dismiss the
        popover, then return. Popping down first keeps the popover
        from sitting over the text the user just came back to; the
        toolbar's Reference button stays visible so it can be
        re-opened."""
        if self._reference_popover is not None:
            try:
                self._reference_popover.popdown()
            except Exception:
                pass
        self._jump_back()

    def _current_position(self):
        """Where the viewport's top edge currently sits, as
        `(page_idx, y_pdf_up)` — the argument shape `_jump_to` takes.

        Recorded in PDF user space rather than as a raw scroll value
        so that zooming while reading a reference doesn't move the
        spot we come back to."""
        adj = self.scrolled.get_vadjustment()
        y = adj.get_value()
        page_idx = 0
        for i in range(self.n_pages):
            if y >= self.page_y[i]:
                page_idx = i
            else:
                break
        _, ph_pt = self.doc.get_page(page_idx).get_size()
        offset_in_page = (y - self.page_y[page_idx]) / (self.zoom or 1.0)
        # Clamp: the viewport top can sit in the gap between two pages,
        # which would otherwise give a y just outside the page box and
        # make `_jump_to` discard it.
        offset_in_page = max(0.0, min(offset_in_page, ph_pt))
        return page_idx, ph_pt - offset_in_page

    def _push_jump_origin(self):
        """Remember the current position so `_jump_back` can return
        to it. Called just before a citation jump."""
        self._jump_stack.append(self._current_position())
        self._update_back_btn()

    def _jump_back(self):
        """Return to the position saved by the most recent citation
        jump. No-op (and no visible complaint) when the stack is
        empty, so the keyboard shortcut is harmless at any time."""
        if not self._jump_stack:
            return
        page_idx, y_pdf_up = self._jump_stack.pop()
        self._jump_to(page_idx, y_pdf_up)
        self._update_back_btn()

    def _update_back_btn(self):
        self.back_btn.set_visible(bool(self._jump_stack))

    # --- Reference check -----------------------------------------------
    #
    # Every entry of the PDF's reference list looked up (`ref_check`),
    # one verdict per entry in the pane below the pages. Nothing here
    # prints: the log is attached to bug reports, and a manuscript
    # under review must leave no trace in it.

    def _on_check_references(self, _button):
        """Check the whole reference list. Results live for the life of
        the window: while a check runs, or once one has finished, a press
        shows the pane again with its rows (closing the pane only hides
        it). A new check starts from here only when none has run; after
        that, from the pane's Check again. Parsing and lookups run on a
        worker thread."""
        if self._ref_check_running or self._ref_check_run is not None:
            self._show_ref_check_pane()
            return
        self._start_ref_check(self._parsed_bibliography(), None)

    def _on_ref_check_again(self):
        """The pane's Check again: every reference looked up afresh.
        Nothing while a check is running."""
        if self._ref_check_running:
            return
        self._start_ref_check(self._parsed_bibliography(), None)

    def _on_ref_check_retry(self, entries):
        """The pane's Retry: check `entries` (those that could not be
        checked) again, and finish with the whole list, theirs
        replaced. Nothing while a check is running."""
        if self._ref_check_running:
            return
        if self._ref_check_run is None or not entries:
            return
        self._start_ref_check(list(entries), self._ref_check_run)

    def _start_ref_check(self, entries, base):
        self._ref_check_running = True
        self.ref_check_pane.set_busy(True)
        threading.Thread(target=self._ref_check_worker,
                         args=(entries, base), name="ref-check",
                         daemon=True).start()

    def _parsed_bibliography(self):
        """The reference list as this window already parsed it from the
        PDF, or None. The citation popover's JATS list is not reused:
        its entries have no position on the page to jump to."""
        if self._ref_check_entries is not None:
            return self._ref_check_entries
        if (self._bibliography_by_n is not None
                and self._bibliography_source == "pdf"):
            return list(self._bibliography_by_n.values())
        return None

    def _ref_check_worker(self, entries, base=None):
        """Worker thread. Parses the reference list when `entries` is
        None, checks every entry, handing each result to the main loop
        as it lands, then the finished run. With `base`, the finished
        run some of whose `entries` are being retried, the run handed
        back is `base` with their new results in place."""
        if entries is None:
            try:
                entries = references_pdf.parse_bibliography(self.pdf_path)
            except Exception as e:
                # The type only: a message can carry the path or text.
                print("[viewer] reference check: reading the reference "
                      "list failed ({})".format(type(e).__name__))
                entries = []
        if base is None:
            GLib.idle_add(self._ref_check_begin, entries)
        if not entries:
            run = ref_check.CheckRun([], True)
        else:
            try:
                run = ref_check.check_entries(
                    entries, ref_check.Lookups.live(),
                    on_result=self._ref_check_deliver,
                    should_stop=self._ref_check_stop.is_set)
            except Exception as e:
                # One entry failing never gets here; this is the run
                # itself failing. Every row still gets a verdict, and
                # the pane can check again. The type only is logged.
                print("[viewer] reference check failed ({})".format(
                    type(e).__name__))
                run = ref_check.CheckRun(
                    [ref_check.RefResult(
                        e, "unchecked",
                        reason=ref_check.INTERNAL_ERROR_REASON)
                     for e in entries], False)
        if base is not None:
            run = _merge_retry(base, run)
        GLib.idle_add(self._ref_check_end, run)

    def _ref_check_deliver(self, result):
        """Worker threads: one result for the pane. The retraction pass
        can send a second for the same entry."""
        GLib.idle_add(self._ref_check_show_result, result)

    def _ref_check_begin(self, entries):
        if self._ref_check_stop.is_set():
            return False
        self._ref_check_entries = entries
        self.ref_check_pane.start(entries)
        self._show_ref_check_pane()
        return False

    def _ref_check_show_result(self, result):
        if self._ref_check_stop.is_set():
            return False
        self.ref_check_pane.set_result(result)
        return False

    def _ref_check_end(self, run):
        if self._ref_check_stop.is_set():
            return False
        self._ref_check_run = run
        self._ref_check_running = False
        self.ref_check_pane.finish(run)
        return False

    def _ref_check_abstract(self, doi):
        """The pane's worker thread: the abstract for an expanded row.
        None once the window has closed, so nothing is shown in it."""
        text = ref_check.Lookups.live().abstract(doi)
        return None if self._ref_check_stop.is_set() else text

    def _show_ref_check_pane(self):
        """Show the pane. The first time, it takes about a third of the
        height; after that it keeps wherever the divider was left."""
        if self.ref_check_pane.get_visible():
            return
        paned = self._ref_check_paned
        if not paned.get_property("position-set"):
            height = paned.get_height() or self.get_default_size()[1]
            paned.set_position(height * 2 // 3)
        self.ref_check_pane.set_visible(True)

    def _close_ref_check_pane(self):
        self.ref_check_pane.set_visible(False)

    def _jump_to_bib_entry(self, entry):
        """Scroll to `entry` in the reference list; Back returns.
        `y_top_poppler` is converted as `references_pdf` converts it for
        citation links (page height minus it), so this lands where a
        click on a citation of the entry would."""
        page_idx = entry.get("page")
        if page_idx is None or not 0 <= page_idx < self.n_pages:
            return
        top = None
        if entry.get("y_top_poppler") is not None:
            _, ph = self.doc.get_page(page_idx).get_size()
            top = ph - entry["y_top_poppler"]
        self._push_jump_origin()
        self._jump_to(page_idx, top)

    def _citing_sentences_for(self, entry):
        """`[(sentence, jump), ...]`: the sentences citing `entry`, from
        the citation-link map, each listed once per page; `jump` scrolls
        to the citation (Back returns). Empty until the map is built,
        and for an entry nothing in the text links to."""
        if not self._citation_links_ready:
            return []
        n = entry.get("n")
        out, seen = [], set()
        for page_idx, links in sorted(self.citation_links.items()):
            for rect, _target_page, _target_top, ref_n in links:
                if n is None or ref_n != n:
                    continue
                sentence = references_pdf.citation_context(
                    self.doc.get_page(page_idx), rect)
                if not sentence or (page_idx, sentence) in seen:
                    continue
                seen.add((page_idx, sentence))
                out.append((sentence,
                            lambda p=page_idx, r=rect:
                                self._jump_to_citation(p, r)))
        return out

    def _jump_to_citation(self, page_idx, rect):
        """Scroll to a citation link (`rect` in PDF user space), with a
        little of the text above it in view; Back returns."""
        _, ph = self.doc.get_page(page_idx).get_size()
        top = min(max(rect[1], rect[3]) + _CITATION_LEAD_PT, ph)
        self._push_jump_origin()
        self._jump_to(page_idx, top)

    # --- Popovers ------------------------------------------------------

    def _make_popover_at(self, da, widget_xy):
        pop = Gtk.Popover()
        pop.set_parent(da)
        rect = Gdk.Rectangle()
        rect.x = int(widget_xy[0])
        rect.y = int(widget_xy[1])
        rect.width = 1
        rect.height = 1
        pop.set_pointing_to(rect)
        pop.set_has_arrow(True)
        return pop

    def _show_create_popover(self, page_idx, widget_xy, sel_text, quads):
        da = self.page_widgets[page_idx]
        pop = self._make_popover_at(da, widget_xy)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(8)
        box.set_margin_bottom(8)

        preview = Gtk.Label(xalign=0.0)
        preview.set_wrap(True)
        preview.set_max_width_chars(60)
        preview.set_markup("<small><i>“{}”</i></small>".format(
            GLib.markup_escape_text(_truncate(sel_text, 220))))
        box.append(preview)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        copy_btn = Gtk.Button(label="Copy")
        copy_btn.set_tooltip_text(
            "Copy the selected text to the clipboard without creating "
            "a highlight.")
        hi_btn = Gtk.Button(label="Highlight")
        hi_btn.add_css_class("suggested-action")
        cm_btn = Gtk.Button(label="Highlight + Comment…")
        cancel_btn = Gtk.Button(label="Cancel")
        btn_row.append(copy_btn)
        btn_row.append(hi_btn)
        btn_row.append(cm_btn)
        btn_row.append(cancel_btn)
        box.append(btn_row)

        pop.set_child(box)

        def _commit(comment_text):
            h = {
                "id": str(uuid.uuid4()),
                "page": page_idx,
                "quads": quads,
                "text": sel_text,
                "color": "yellow",
                "comment": comment_text or "",
                "author": identity.comment_author() if comment_text else "",
                "created": _now_iso(),
                "modified": _now_iso(),
            }
            self.highlights.append(h)
            self._save_highlights()
            da.queue_draw()
            pop.popdown()

        def _copy(_b):
            # Put the extracted selection text on the system
            # clipboard and dismiss — no highlight gets saved.
            try:
                clip = da.get_clipboard()
                clip.set(sel_text or "")
            except Exception as e:
                print("[viewer] clipboard set failed:", e)
            pop.popdown()

        copy_btn.connect("clicked", _copy)
        hi_btn.connect("clicked", lambda _b: _commit(""))
        cm_btn.connect(
            "clicked",
            lambda _b: (pop.popdown(),
                        self._show_comment_editor(page_idx, widget_xy,
                                                  sel_text, quads, None)))
        cancel_btn.connect("clicked", lambda _b: pop.popdown())

        pop.popup()

    def _show_comment_editor(self, page_idx, widget_xy, sel_text, quads,
                             existing):
        """Comment editor popover. `existing` is None for new, else the
        highlight dict to edit in-place."""
        da = self.page_widgets[page_idx]
        pop = self._make_popover_at(da, widget_xy)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(8)
        box.set_margin_bottom(8)

        quote = Gtk.Label(xalign=0.0)
        quote.set_wrap(True)
        quote.set_max_width_chars(60)
        quote.set_markup("<small><i>“{}”</i></small>".format(
            GLib.markup_escape_text(_truncate(sel_text, 220))))
        box.append(quote)

        tv = Gtk.TextView()
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_top_margin(4)
        tv.set_left_margin(4)
        tv.set_right_margin(4)
        tv.set_bottom_margin(4)
        if existing:
            tv.get_buffer().set_text(existing.get("comment") or "")
        scr = Gtk.ScrolledWindow()
        scr.set_min_content_width(360)
        scr.set_min_content_height(140)
        scr.set_has_frame(True)
        scr.set_child(tv)
        box.append(scr)

        author_lbl = Gtk.Label(xalign=0.0)
        a = (existing.get("author") if existing else None) or identity.comment_author()
        author_lbl.set_markup(
            "<small>— {}</small>".format(GLib.markup_escape_text(a)))
        box.append(author_lbl)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_row.set_halign(Gtk.Align.END)
        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        cancel_btn = Gtk.Button(label="Cancel")
        btn_row.append(cancel_btn)
        btn_row.append(save_btn)
        box.append(btn_row)

        pop.set_child(box)

        def _save(_b):
            buf = tv.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            if existing is not None:
                existing["comment"] = text
                if text and not existing.get("author"):
                    existing["author"] = identity.comment_author()
                existing["modified"] = _now_iso()
            else:
                self.highlights.append({
                    "id": str(uuid.uuid4()),
                    "page": page_idx,
                    "quads": quads,
                    "text": sel_text,
                    "color": "yellow",
                    "comment": text,
                    "author": identity.comment_author() if text else "",
                    "created": _now_iso(),
                    "modified": _now_iso(),
                })
            self._save_highlights()
            da.queue_draw()
            pop.popdown()

        save_btn.connect("clicked", _save)
        cancel_btn.connect("clicked", lambda _b: pop.popdown())
        pop.popup()
        tv.grab_focus()

    def _show_edit_popover(self, h, page_idx, widget_xy):
        """Open an editor for an existing highlight: shows quoted text,
        comment (editable), author, and a Delete button."""
        da = self.page_widgets[page_idx]
        pop = self._make_popover_at(da, widget_xy)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(8)
        box.set_margin_bottom(8)

        quote = Gtk.Label(xalign=0.0)
        quote.set_wrap(True)
        quote.set_max_width_chars(60)
        quote.set_markup("<small><i>“{}”</i></small>".format(
            GLib.markup_escape_text(_truncate(h.get("text") or "", 220))))
        box.append(quote)

        tv = Gtk.TextView()
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.set_top_margin(4)
        tv.set_left_margin(4)
        tv.set_right_margin(4)
        tv.set_bottom_margin(4)
        tv.get_buffer().set_text(h.get("comment") or "")
        scr = Gtk.ScrolledWindow()
        scr.set_min_content_width(360)
        scr.set_min_content_height(120)
        scr.set_has_frame(True)
        scr.set_child(tv)
        box.append(scr)

        meta = []
        if h.get("author"):
            meta.append("— " + h["author"])
        if h.get("modified"):
            meta.append(h["modified"][:10])
        if meta:
            mlbl = Gtk.Label(xalign=0.0)
            mlbl.set_markup("<small>{}</small>".format(
                GLib.markup_escape_text("  ·  ".join(meta))))
            box.append(mlbl)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_row.set_halign(Gtk.Align.END)
        del_btn = Gtk.Button(label="Delete")
        del_btn.add_css_class("destructive-action")
        save_btn = Gtk.Button(label="Save")
        save_btn.add_css_class("suggested-action")
        close_btn = Gtk.Button(label="Close")
        btn_row.append(del_btn)
        btn_row.append(close_btn)
        btn_row.append(save_btn)
        box.append(btn_row)

        pop.set_child(box)

        def _save(_b):
            buf = tv.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            h["comment"] = text
            if text and not h.get("author"):
                h["author"] = identity.comment_author()
            h["modified"] = _now_iso()
            self._save_highlights()
            da.queue_draw()
            pop.popdown()

        def _delete(_b):
            try:
                self.highlights.remove(h)
            except ValueError:
                pass
            self._save_highlights()
            da.queue_draw()
            pop.popdown()

        save_btn.connect("clicked", _save)
        del_btn.connect("clicked", _delete)
        close_btn.connect("clicked", lambda _b: pop.popdown())
        pop.popup()

    # --- Errors --------------------------------------------------------

    def _show_error(self, msg):
        lbl = Gtk.Label(label=msg)
        lbl.set_margin_start(20)
        lbl.set_margin_end(20)
        lbl.set_margin_top(20)
        lbl.set_margin_bottom(20)
        self.set_child(lbl)
