#!/usr/bin/env python3
"""Alexandria — browser for the PDF library and OpenAlex

Reads from the local SQLite index; sidecar JSON files (next to each PDF)
are the source of truth."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Adw", "1")
from gi.repository import (Gtk, Gdk, GdkPixbuf, GLib, Gio,
                           GObject, Pango, Adw)

# VTE is loaded lazily because it's only needed when the user toggles
# the terminal panel — keep startup paths import-free for environments
# where vte-2.91-gtk4 isn't installed.
_VTE_AVAILABLE = None  # tri-state: None=unchecked, True/False=cached


def _try_load_vte():
    """Return the Vte module if available, else None. Cached."""
    global _VTE_AVAILABLE
    if _VTE_AVAILABLE is False:
        return None
    try:
        gi.require_version("Vte", "3.91")
        from gi.repository import Vte
        _VTE_AVAILABLE = True
        return Vte
    except (ValueError, ImportError):
        _VTE_AVAILABLE = False
        return None

from . import (index, edit_dialog, importer, metrics, sidecar, extract,
               identity, author_image, pdf_fetch, status_ticker,
               funding, gtr, gestures,
               shortcuts as shortcuts_help,
               viewer, marks_config, prefs, watcher as watcher_mod,
               author_works, bibtex_import, bibtex_export, bibtex_live,
               ris_export,
               csl_export, opener, references_pdf, discover, csl_format,
               feed, feed_window, import_toast, pdb_mentions,
               funding_links, doi_import_dialog, jats, theme,
               reload_policy, sandbox, applog, log_window)

# `summary_view` pulls in markdown-it-py, ~19 ms of import on this
# machine, to render something nobody sees until they click a summary
# chip. So it is imported on first use instead of at startup. `False`
# records "tried, and absent", so a missing dependency costs one
# failed import rather than one per summary.
_summary_view = None


def _summary_renderer():
    """The `summary_view` module, imported on first use, or None when
    markdown-it-py is not installed.

    Only the summary popover needs it, and it has a plainer fallback,
    so a missing dependency costs that one rendering rather than the
    whole application failing to start."""
    global _summary_view
    if _summary_view is None:
        try:
            from . import summary_view
        except ImportError:
            _summary_view = False
        else:
            _summary_view = summary_view
    return _summary_view or None

LIBRARY_ROOT = prefs.get_library_root()

# Headroom we want to leave on the daily OpenAlex quota for
# foreground actions (your searches, popovers, the citation +
# feed refreshers). When `X-RateLimit-Remaining` drops below
# this, the heaviest background consumer (author-score
# refresher) bows out for the session.
_AUTHOR_SCORE_CREDIT_BUFFER = 1500


# Display flags. Future plan: surface these via a "Display Options"
# popover with Compact / Standard / Verbose presets. For now they are
# module-level constants and default to a quiet card.
display_auto_keywords = False


from .markup import (safe_pango_markup,  # noqa: E402,F401  (re-export)
                     markdown_to_pango, summary_attribution,
                     summary_chip_label)


def _wlog(tag, msg):
    """Timestamped line for worker threads. Many of these run
    concurrently (citations / author-score / PDB / CrossRef / feed
    / watcher reconcile), and untagged `print()` lines from each are
    indistinguishable in the terminal.

    The format lives in `applog` so the watcher's lines and these
    interleave in one shape rather than two."""
    applog.log(tag, msg)


def _sqlite_err_info(e):
    """Pull SQLite error name out of an OperationalError if the runtime
    exposes it (Python 3.11+). Returns "" for unrelated exceptions."""
    name = getattr(e, "sqlite_errorname", None)
    code = getattr(e, "sqlite_errorcode", None)
    if name:
        return " [{}={}]".format(name, code)
    return ""


_PREPRINT_DOI_PREFIXES = (
    "10.1101/",       # bioRxiv / medRxiv
    "10.48550/",      # arXiv (assigned DOIs)
    "10.26434/",      # chemRxiv
    "10.21203/rs",    # Research Square
    "10.22541/au",    # Authorea
    "10.2139/ssrn",   # SSRN
    "10.31234/",      # PsyArXiv
    "10.31219/",      # OSF Preprints
    "10.20944/",      # Preprints.org
    "10.36227/",      # TechRxiv
)
_PREPRINT_JOURNAL_NEEDLES = (
    "biorxiv", "medrxiv", "arxiv", "chemrxiv", "research square",
    "authorea", "ssrn", "preprints.org", "techrxiv", "psyarxiv",
)


def is_preprint(row):
    doi = (row.get("doi") or "").lower()
    if any(doi.startswith(p) for p in _PREPRINT_DOI_PREFIXES):
        return True
    journal = (row.get("journal") or "").lower()
    return any(needle in journal for needle in _PREPRINT_JOURNAL_NEEDLES)


def _is_dark_theme(ref_widget):
    """Whether the UI is *actually being rendered* dark.

    Adw.StyleManager.get_dark() alone can't be trusted: it reflects
    the requested libadwaita colour-scheme (portal preference / app
    setting) and is blind to a GTK_THEME=Adwaita:light env override
    (which forces the GTK theme but not the style manager — the
    observed `get_dark()==True` while rendering light). The reliable
    signal is the resolved foreground colour of a realized, styled
    widget: dark theme ⇒ light text (high luminance). `ref_widget`
    must be in the window so its colour is theme-resolved."""
    try:
        c = ref_widget.get_color()   # Gdk.RGBA, GTK >= 4.10
        lum = 0.2126 * c.red + 0.7152 * c.green + 0.0722 * c.blue
        return lum > 0.5             # light text ⇒ dark background
    except Exception:
        try:
            return Adw.StyleManager.get_default().get_dark()
        except Exception:
            return False


def _title_color(ref_widget):
    """Card-title colour, tinted blue-green and theme-aware. Light
    enough on a dark background, dark enough on a light one, tinted
    so the title is visibly not plain black/white."""
    return "#c6e8ef" if _is_dark_theme(ref_widget) else "#2c4750"


# An author line that is also a button. A `Gtk.Button` brings the
# things a label cannot have — keyboard focus, activation by Space,
# a button role for a screen reader — but the theme's padding costs
# 22px, measured: 12px for the bare label against 34px for a flat
# button around it. Paid 25 times down a Discover result list, or on
# every row of the Related-works popover, that is half a screen of
# nothing. The rule buys the button back at the label's own height.
_INLINE_LINK_CLASS = "alexandria-inline-link"
_inline_link_css_installed = False


def _install_inline_link_css():
    """Install the inline-author-link style once per display."""
    global _inline_link_css_installed
    if _inline_link_css_installed:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(
        "button.{0} {{"
        " padding: 0; min-height: 0; min-width: 0;"
        " background: none; border: none; box-shadow: none;"
        # Keep the focus ring inside the button's own box, so showing
        # it cannot nudge the row's height.
        " outline-offset: -1px;"
        " }}".format(_INLINE_LINK_CLASS))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _inline_link_css_installed = True


def make_keyword_chip(text):
    """A small auto-keyword (OpenAlex concept) shown beneath a card.
    Plain label with theme-aware dim styling — `alpha` follows the
    theme foreground so it reads in both light and dark modes."""
    lbl = Gtk.Label()
    lbl.set_markup(
        '<small><span alpha="60%">{}</span></small>'.format(
            GLib.markup_escape_text(text)))
    lbl.set_valign(Gtk.Align.CENTER)
    lbl.set_margin_start(2)
    lbl.set_margin_end(2)
    return lbl


def make_mark_dropdown(items):
    """items: list of (label, hex_color_or_None) tuples. Returns a
    Gtk.DropDown whose visible items show a coloured ● before the
    label when a color is given. The same factory is used for the
    collapsed (selected) item and the popup list."""
    sl = Gtk.StringList()
    for label, _ in items:
        sl.append(label)
    factory = Gtk.SignalListItemFactory()

    def _setup(_f, li):
        li.set_child(Gtk.Label(xalign=0.0))

    def _bind(_f, li):
        lbl = li.get_child()
        label, color = items[li.get_position()]
        if color:
            lbl.set_markup(
                '<span foreground="{}"><b>●</b></span>   {}'.format(
                    color, GLib.markup_escape_text(label)))
        else:
            lbl.set_markup(GLib.markup_escape_text(label))

    factory.connect("setup", _setup)
    factory.connect("bind", _bind)
    return Gtk.DropDown(model=sl, factory=factory)


_MARK_COLORS = {
    "red":    "#cc3333",
    "orange": "#ee8800",
    "green":  "#33aa33",
    "cyan":   "#33aaaa",
}


def make_mark_badge(mark, labels=None):
    """A small framed coloured-circle chip for the user 'Mark' field.
    Returns None when no mark is set. `labels` is the marks-config
    dict (color → user label); when set, the tooltip uses the label."""
    if not mark:
        return None
    color = _MARK_COLORS.get(mark)
    if not color:
        return None
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup('<span foreground="{}"><b>●</b></span>'.format(color))
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    user_label = marks_config.label_for(mark, labels) if labels else ""
    lbl.set_tooltip_text("Mark: " + (user_label or mark))
    frame.set_child(lbl)
    return frame


def make_crossmark_chip(label, severity, year=None, target_doi=None):
    """A small chip flagging publisher-deposited Crossmark updates
    (Retracted / Concern / Correction / etc.) on a paper. Severity-
    coloured: retractions / withdrawals burn red, concerns / removals
    burn red-orange, corrections amber, addenda / clarifications
    grey. Returns None when label is empty."""
    if not label:
        return None
    sev = severity if isinstance(severity, int) else 9
    if sev <= 0:
        fg = "#cc3333"   # retraction / withdrawal
    elif sev == 1:
        fg = "#cc3333"   # partial retraction
    elif sev == 2:
        fg = "#cc6633"   # concern / removal
    elif sev == 3:
        fg = "#ee8800"   # correction / corrigendum / erratum
    else:
        fg = "#888888"   # clarification / addendum / new edition
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    text = "⚠ " + label if sev <= 2 else label
    lbl.set_markup(
        '<span foreground="{}" weight="bold"><small>{}</small></span>'
        .format(fg, GLib.markup_escape_text(text)))
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    tt = label
    if year:
        tt = "{} ({})".format(label, year)
    if target_doi:
        tt = "{} — see {}".format(tt, target_doi)
    lbl.set_tooltip_text(tt)
    frame.set_child(lbl)
    return frame


# Grant references already resolved this session. The filler writes
# them to the database; this saves a query per card per reload.
_GTR_CHIP_MEMO = {}


def confirmed_ukri_grant(record, conn):
    """The GtR-confirmed UKRI grant for a paper, or None.

    Reads only what the background filler has already resolved — a
    card must never wait on a network. Returns the first confirmed
    award, since a paper naming two UKRI grants still only needs to
    say "this is UKRI-funded, here is one of them"; the rest are in
    the tooltip."""
    if conn is None:
        return None
    for grant in (record or {}).get("grants") or []:
        if not isinstance(grant, dict):
            continue
        ref = gtr.normalise_reference(grant.get("award_id"))
        if not ref or not gtr.looks_like_ukri_reference(ref):
            continue
        if ref in _GTR_CHIP_MEMO:
            project = _GTR_CHIP_MEMO[ref]
        else:
            try:
                cached = index.get_gtr_project(conn, ref)
            except Exception:
                cached = None
            project = (cached or {}).get("payload")
            _GTR_CHIP_MEMO[ref] = project
        if project:
            return project
    return None


def make_funding_chip(project):
    """A chip naming the grant that paid for the paper.

    Only ever built from a GtR record, never from the deposit: the
    award number in a sidecar is the publisher's, and on papers with
    several funders those get mis-paired. This says what the
    awarding body says."""
    if not project:
        return None
    ref = project.get("reference") or ""
    funder = project.get("funder") or "UKRI"
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="#6a5acd" weight="bold"><small>{}</small></span>'
        .format(GLib.markup_escape_text(
            "{} {}".format(funder, ref).strip())))
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    tip = [project.get("title") or "UKRI grant"]
    if project.get("pi_name"):
        tip.append("PI: " + project["pi_name"])
    money = []
    if project.get("amount_gbp"):
        money.append("£{:,}".format(project["amount_gbp"]))
    if project.get("start") and project.get("end"):
        money.append("{}–{}".format(project["start"], project["end"]))
    if money:
        tip.append(" · ".join(money))
    tip.append("This paper names this award; the grant's details "
               "come from UKRI Gateway to Research.")
    lbl.set_tooltip_text("\n".join(tip))
    frame.set_child(lbl)
    return frame


def make_oa_chip(is_oa, oa_status):
    """Open-access badge from OpenAlex's `open_access` block. Shown
    only when we *know* a paper is OA — `is_oa is None` (unknown)
    and `is_oa is False` (paywalled) both render no chip; the
    chip's absence is the "we don't know / not OA" signal.

    Hidden when a license chip will already render (caller's job)
    so we don't stack two redundant OA indicators on the title."""
    if not is_oa:
        return None
    label_map = {
        "gold":    "Gold OA",
        "hybrid":  "Hybrid OA",
        "green":   "Green OA",
        "bronze":  "Bronze OA",
        "diamond": "Diamond OA",
    }
    label = label_map.get((oa_status or "").lower(), "Open Access")
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="#338033" weight="bold"><small>{}</small></span>'
        .format(GLib.markup_escape_text(label)))
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    lbl.set_tooltip_text(
        "OpenAlex says this paper is open access ({}).".format(
            oa_status or "status unknown"))
    frame.set_child(lbl)
    return frame


def make_license_chip(label, url=None):
    """A small chip showing the paper's license — green for CC family,
    muted for publisher-copyright. Returns None when label is empty.
    Tooltip carries the canonical CrossRef license URL when known."""
    if not label:
        return None
    if label.startswith("CC-BY") or label in ("CC0", "Public Domain"):
        # Permissive licenses — green so the reader's eye is drawn to
        # "this one's freely reusable".
        fg = "#338033"
    else:
        # Publisher-copyright. Muted so it sits in the background;
        # the *absence* of a CC chip is the user-relevant signal.
        fg = "#888888"
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="{}" weight="bold"><small>{}</small></span>'
        .format(fg, GLib.markup_escape_text(label)))
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    lbl.set_tooltip_text(url or label)
    frame.set_child(lbl)
    return frame


def make_fulltext_chips(pdf_path):
    """Small chips for structured-full-text siblings stored beside
    the PDF (today JATS XML; the generated Markdown will join it).
    Returns a possibly-empty list of widgets."""
    chips = []
    for label, tip in jats.fulltext_siblings(pdf_path):
        frame = Gtk.Frame()
        frame.set_valign(Gtk.Align.CENTER)
        lbl = Gtk.Label()
        # Blue: distinct from the green licence family — this is
        # "what we have on disk", not "what you may do with it".
        lbl.set_markup(
            '<span foreground="#1c71d8" weight="bold"><small>{}'
            '</small></span>'.format(GLib.markup_escape_text(label)))
        lbl.set_margin_start(5)
        lbl.set_margin_end(5)
        lbl.set_margin_top(1)
        lbl.set_margin_bottom(1)
        lbl.set_tooltip_text(tip)
        frame.set_child(lbl)
        chips.append(frame)
    return chips


def make_preprint_badge():
    """A small 'PRE' chip to flag preprint entries (no published
    version known)."""
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup('<span foreground="#cc6600" weight="bold"><small>PRE</small></span>')
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    lbl.set_tooltip_text("Preprint")
    frame.set_child(lbl)
    return frame


def make_supplement_badge(si_of):
    """An 'SI' chip for a supporting-information file, naming its
    parent article. Sibling of the PRE badge."""
    frame = Gtk.Frame()
    frame.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="#7a5aa0" weight="bold"><small>SI</small>'
        '</span>')
    lbl.set_margin_start(5)
    lbl.set_margin_end(5)
    lbl.set_margin_top(1)
    lbl.set_margin_bottom(1)
    parent = (si_of or {}).get("title") or (si_of or {}).get("doi")
    lbl.set_tooltip_text(
        "Supporting information for:\n{}".format(parent)
        if parent else
        "Supporting information (parent article not identified)")
    frame.set_child(lbl)
    return frame


def _published_in_library(conn, doi):
    """Return the indexed row whose `doi` matches (case-insensitive),
    or None."""
    if not doi:
        return None
    try:
        cur = conn.execute(
            "SELECT pdf_path, title FROM papers WHERE LOWER(doi)=? LIMIT 1",
            (doi.lower(),))
        row = cur.fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def make_preprint_status(row, conn, parent_window):
    """Build the preprint chip(s) for a card. Returns one widget — a
    bare PRE badge, or a clickable button reflecting the published-
    version state. Returns None if not a preprint."""
    if not is_preprint(row):
        return None

    pv = None
    pv_json = row["published_version_json"] if "published_version_json" in row.keys() else None
    if pv_json:
        try:
            pv = json.loads(pv_json)
        except (TypeError, ValueError):
            pv = None

    if not pv:
        return make_preprint_badge()

    pub_doi = (pv.get("doi") or "").lower()
    journal = pv.get("journal") or "(journal)"
    year = pv.get("year")
    in_lib = _published_in_library(conn, pub_doi)

    btn = Gtk.Button()
    btn.add_css_class("flat")
    btn.set_valign(Gtk.Align.CENTER)
    inner = Gtk.Label()
    label_year = " {}".format(year) if year else ""
    if in_lib:
        # Green: we have it.
        inner.set_markup(
            '<span foreground="#33aa33" weight="bold"><small>'
            '✓ in library</small></span>')
        btn.set_tooltip_text(
            "Published as «{}» in {}{}.\n"
            "Click to navigate.".format(
                pv.get("title") or "(untitled)", journal, label_year))
        btn.connect(
            "clicked",
            lambda _b, d=pub_doi: parent_window._navigate_to_doi(d))
    else:
        # Orange: we know about it but don't have it.
        # No emoji prefix — U+1F4F0 (📰) is in the macOS colour-emoji
        # range and crashes the Cairo/CoreText pipeline (see memory:
        # `feedback_no_color_emoji`). Plain text reads fine.
        inner.set_markup(
            '<span foreground="#cc6600" weight="bold"><small>'
            'published — Add</small></span>')
        btn.set_tooltip_text(
            "Published as «{}» in {}{}.\n"
            "Click to download into the library.".format(
                pv.get("title") or "(untitled)", journal, label_year))
        btn.connect(
            "clicked",
            lambda _b, p=pv, b=btn:
                parent_window._add_published_version(p, b))
    btn.set_child(inner)
    return btn


def citation_stars_markup(n):
    """Pango markup for the citation-stars badge, or '' if below threshold."""
    if n is None:
        return ""
    if n >= 800:
        return ('<span foreground="#b8860b" weight="bold">'
                '★★★★★ Citation Classic Double</span>')
    if n >= 400:
        return ('<span foreground="#2e8b2e" weight="bold">'
                '★★★★ Citation Classic</span>')
    if n >= 200:
        return '<span foreground="#888888">★★★</span>'
    if n >= 100:
        return '<span foreground="#888888">★★</span>'
    if n >= 50:
        return '<span foreground="#888888">★</span>'
    return ""


# Colour-coded sparkline tiers, indexed by peak citations-per-year.
# Saturated hues mixed roughly half-and-half with mid-grey so they stay
# visually quiet on the card. Below 10/yr we just use the theme's
# foreground colour (no signal to communicate). The top tier matches
# the goldenrod foreground used by the Citation-Classic-Double star
# row (`#b8860b`) so a paper at that citation level reads as one
# colour-coordinated unit instead of olive-bars-above-gold-stars.
_SPARKLINE_TIERS = (
    (10, None),                  # < 10  → theme grey
    (20, (0x44, 0xaa, 0xaa)),    # < 20  → muted cyan
    (40, (0x44, 0xaa, 0x44)),    # < 40  → muted green
    (None, (0xb8, 0x86, 0x0b)),  # else  → goldenrod, matches stars
)


def _sparkline_colour(peak):
    """Return (r, g, b) ints in 0..255 for a peak yearly count, or None
    to mean "use the theme foreground"."""
    for threshold, rgb in _SPARKLINE_TIERS:
        if threshold is None or peak < threshold:
            return rgb


def make_citation_sparkline(cby):
    """Tiny per-year-citations bar chart, or None if not worth drawing.

    `cby` is a list of {year, count} dicts (oldest-first), as produced
    by metrics._openalex_metrics. Returns a Gtk.DrawingArea sized to
    sit inline beside the 'cited Nx' label, or None if there's too
    little data."""
    if not cby or len(cby) < 2:
        return None
    peak = max(r.get("count") or 0 for r in cby)
    if peak < 2:
        return None

    width, height = 90, 22
    area = Gtk.DrawingArea()
    area.set_content_width(width)
    area.set_content_height(height)
    area.set_valign(Gtk.Align.CENTER)

    # Tooltip: "2018: 12  ·  2019: 24  ·  …"
    tip = "  ·  ".join(
        "{}: {}".format(r["year"], r.get("count") or 0) for r in cby)
    area.set_tooltip_text(tip)

    rgb = _sparkline_colour(peak)

    def _draw(_a, cr, w, h):
        n = len(cby)
        gap = 1
        bw = max(1.5, (w - (n - 1) * gap) / n)
        if rgb is None:
            fg = area.get_style_context().get_color()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.55)
        else:
            cr.set_source_rgba(rgb[0] / 255, rgb[1] / 255, rgb[2] / 255, 0.85)
        for i, r in enumerate(cby):
            c = r.get("count") or 0
            if c <= 0:
                continue
            bh = (h - 2) * (c / peak)
            x = i * (bw + gap)
            y = h - 1 - bh
            cr.rectangle(x, y, bw, bh)
            cr.fill()
        # Faint baseline (always theme-coloured so it sits well on
        # both light and dark backgrounds).
        fg = area.get_style_context().get_color()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.25)
        cr.set_line_width(1.0)
        cr.move_to(0, h - 0.5)
        cr.line_to(w, h - 0.5)
        cr.stroke()

    area.set_draw_func(_draw)
    return area


def authors_str(authors_json):
    try:
        a = json.loads(authors_json or "[]")
    except Exception:
        return ""
    if not a:
        return ""
    if len(a) > 4:
        return ", ".join(a[:4]) + " et al."
    return ", ".join(a)


def _sidecar_record(sidecar_path):
    """The sidecar dict, or None when missing/unreadable."""
    if not sidecar_path:
        return None
    try:
        return sidecar.read(sidecar_path)
    except (OSError, ValueError):
        return None


def _summary_of(record):
    """The summary dict from an already-read sidecar record, or None
    when absent or empty."""
    if not record:
        return None
    s = record.get("summary")
    if s and (s.get("text") or "").strip():
        return s
    return None


def _sidecar_summary(sidecar_path):
    """The sidecar's summary dict by path (for callers that don't
    already hold the record)."""
    return _summary_of(_sidecar_record(sidecar_path))


# Overall reading width of the summary popover, margins included —
# so the number here is what you measure on screen.
SUMMARY_POPOVER_WIDTH = 584
_SUMMARY_POPOVER_MARGIN = 12

_SUMMARY_SOURCE_PHRASE = {
    "jats": "from the full text (JATS)",
    "pdf": "from the PDF text",
    "abstract": "from the abstract only",
}


def make_metadata_chip(record, parent_window=None, pdf_path=None,
                       sidecar_path=None, on_saved=None):
    """Chip flagging metadata the importer could not confirm.

    Two states, from the importer's DOI-first enrichment:
      * `metadata_conflict` — the DOI's record was used but the PDF
        says something different. Amber; the popover shows both and
        lets the user keep the PDF's version.
      * `metadata_unverified` — no DOI resolved to a paper record,
        so the fields are whatever scraping produced. Grey.
    Returns None when the record is confirmed, or hand-edited (the
    user's own answer settles it)."""
    if not record or record.get("hand_edited"):
        return None
    conflict = record.get("metadata_conflict")
    if not conflict and not record.get("metadata_unverified"):
        return None
    label = "Check metadata" if conflict else "Unverified"
    colour = "#c07000" if conflict else "#888888"
    btn = Gtk.MenuButton()
    btn.set_valign(Gtk.Align.CENTER)
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="{}" weight="bold"><small>{}</small>'
        '</span>'.format(colour, label))
    btn.set_child(lbl)
    btn.set_cursor(Gdk.Cursor.new_from_name("pointer"))

    pop = Gtk.Popover()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_size_request(420, -1)
    for m in (box.set_margin_start, box.set_margin_end,
              box.set_margin_top, box.set_margin_bottom):
        m(12)
    head = Gtk.Label(xalign=0.0)
    body = Gtk.Label(xalign=0.0)
    body.set_wrap(True)
    body.set_max_width_chars(52)
    body.set_selectable(True)
    if conflict:
        # Two writers, two questions. The importer compares what the
        # *PDF* said against the DOI's record; the citation refresher
        # compares what is *stored* against what the DOI says now. The
        # popover must not tell the user "the PDF says X" about a
        # conflict found long after import, when the stored value may
        # have come from anywhere.
        from_refresh = conflict.get("found_by") == "refresh"
        ours_label = "Stored" if from_refresh else "PDF"
        ours = conflict.get("stored_title") if from_refresh \
            else conflict.get("pdf_title")
        btn.set_tooltip_text(
            "The DOI's record and this paper's metadata disagree — "
            "click to compare")
        head.set_markup("<b>The DOI and this paper disagree</b>")
        lines = ["<b>{} says:</b> {}".format(
                     ours_label, safe_pango_markup(ours or "—")),
                 "<b>DOI ({}) says:</b> {}".format(
                     GLib.markup_escape_text(conflict.get("doi") or "?"),
                     safe_pango_markup(conflict.get("doi_title") or "—"))]
        if conflict.get("filename_doi"):
            # Often the answer outright: the publisher's own filename
            # carries a different DOI from the one on record.
            lines.append(
                "\n<b>The filename suggests:</b> {}".format(
                    GLib.markup_escape_text(conflict["filename_doi"])))
        body.set_markup("\n".join(lines))
    else:
        btn.set_tooltip_text(
            "No DOI could be confirmed for this paper")
        head.set_markup("<b>Metadata not verified</b>")
        body.set_text(
            "No DOI resolved to a paper record, so these fields come "
            "from the PDF alone. Use Edit \u2192 Find metadata to "
            "identify it.")
    box.append(head)
    box.append(body)
    if parent_window is not None and pdf_path:
        edit_btn = Gtk.Button(label="Edit metadata…")
        edit_btn.set_halign(Gtk.Align.END)
        edit_btn.connect(
            "clicked",
            lambda _b: edit_dialog.open_editor(
                parent_window, parent_window.conn, pdf_path,
                sidecar_path, on_saved))
        box.append(edit_btn)
    pop.set_child(box)
    btn.set_popover(pop)
    return btn


def library_change_message(status, path=None):
    """What the status bar says after the library changed underneath
    it.

    Reported 2026-10-03: a paper was deleted, the bar said "Library
    updated (deleted)", and a download started seconds later. With no
    name on it, the message read as the outcome of the download. The
    file is the one thing that tells the two apart, and the watcher
    knew it all along.

    `status` is the importer's or the watcher's own word; `path` the
    file it happened to. Statuses with no obvious phrasing fall back
    to the old sentence, so an internal reload reason
    ("crossref-backfill") still says something rather than claiming a
    paper arrived."""
    name = os.path.basename(path) if path else ""
    phrasing = {
        "deleted": "Removed from the library",
        "new": "Added to the library",
        "existing": "Updated in the library",
        "duplicate": "Already in the library",
        "merged": "Attached to its BibTeX entry",
    }.get(status)
    if phrasing and name:
        return "{}: {}".format(phrasing, name)
    if phrasing:
        return phrasing
    return "Library updated ({})".format(status or "")


def _row_is_backed(row):
    """Is this row's paper still on disk?

    `watcher.reconcile_startup` deliberately does not delete index
    rows whose files have gone — "a temporarily unmounted share would
    otherwise wipe the index" — which is right, and means every
    background walk meets those rows on every pass. Without this they
    spend a network call each before discovering there is nothing to
    write the answer into: observed 2026-09-25 as four CrossRef
    lookups per launch against a library folder that had been
    deleted.

    Checks the PDF rather than the sidecar. A missing PDF is "this
    paper is gone"; a missing sidecar beside a PDF that is still
    there is a different fault, and one worth repairing rather than
    skipping."""
    pdf = row.get("pdf_path")
    return not pdf or os.path.exists(pdf)


def _plain_summary_label(text):
    """The summary as a wrapping Label, rendering the subset
    `markdown_to_pango` knows. Used when markdown-it-py is absent —
    an installation predating the dependency shows a readable summary
    rather than nothing."""
    body = Gtk.Label(xalign=0.0)
    body.set_wrap(True)
    body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    body.set_max_width_chars(80)
    body.set_selectable(True)
    body.set_markup(markdown_to_pango(text))
    return body


def _fill_summary_body(pop, scroll, text, built):
    """Render `text` into `scroll`, in the theme `pop` is being drawn
    in. Called when the popover maps; a no-op if the body is already
    there in the right theme.

    A module-level function rather than a closure so a test can drive
    it without opening a real popover — popping one up needs a mapped
    parent window and a settled display, which makes for tests that
    pass two runs in three.

    On a theme change the body is rebuilt rather than restyled: the
    tag colours are baked into the buffer's tag table as the text is
    laid down."""
    renderer = _summary_renderer()
    if renderer is None:
        if scroll.get_child() is None:
            scroll.set_child(_plain_summary_label(text))
        return
    dark = _is_dark_theme(pop)
    if built.get("dark") == dark:
        return
    built["dark"] = dark
    scroll.set_child(renderer.make_summary_view(text, dark))


def make_summary_chip(summary):
    """Button opening the paper's summary in a popover.

    Framed and cursor-pointered rather than flat: a flat chip among
    PRE / CC-BY / Gold OA reads as a label describing the paper, not
    as something to click. The label says whether a machine or a
    person wrote it — see markup.summary_chip_label."""
    btn = Gtk.MenuButton()
    btn.set_valign(Gtk.Align.CENTER)
    label = summary_chip_label(summary)
    is_ai = label == "AI summary"
    lbl = Gtk.Label()
    lbl.set_markup(
        '<span foreground="{}" weight="bold"><small>{}</small>'
        '</span>'.format("#9141ac" if is_ai else "#3584e4",
                         GLib.markup_escape_text(label)))
    btn.set_child(lbl)
    btn.set_tooltip_text("{} — click to read".format(
        summary_attribution(summary)))
    btn.set_cursor(Gdk.Cursor.new_from_name("pointer"))

    pop = Gtk.Popover()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    # Fix the reading width here rather than on the scroller: with
    # POLICY_NEVER a ScrolledWindow propagates its child's *minimum*
    # width, and a wrapping label's minimum is a few pixels — so
    # set_min_content_width was silently ignored (measured: the
    # scroller requested 17px while asking for 720).
    box.set_size_request(
        SUMMARY_POPOVER_WIDTH - 2 * _SUMMARY_POPOVER_MARGIN, -1)
    box.set_margin_start(_SUMMARY_POPOVER_MARGIN)
    box.set_margin_end(_SUMMARY_POPOVER_MARGIN)
    box.set_margin_top(10)
    box.set_margin_bottom(10)

    head = Gtk.Label(xalign=0.0)
    tier = _SUMMARY_SOURCE_PHRASE.get(summary.get("source"))
    head.set_markup(
        "<b>{}</b>{}".format(
            GLib.markup_escape_text(label),
            "  <span size='small' alpha='65%'>{}</span>".format(
                GLib.markup_escape_text(tier)) if tier else ""))
    box.append(head)

    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scroll.set_propagate_natural_height(True)
    scroll.set_max_content_height(320)
    box.append(scroll)

    text = (summary.get("text") or "").strip()

    # The body is built when the popover is first shown, not now.
    # Two reasons, and the first is the one that forces it:
    # `_is_dark_theme` reads a *realized, styled* widget's resolved
    # foreground, and nothing here is realized while the card is
    # being built — an unrealized widget answers with a default
    # colour rather than failing, so the fallback would not fire and
    # every summary would be styled for the light theme. The second
    # is that a library reload builds every card's popover, and
    # parsing Markdown for summaries nobody opens is work thrown
    # away.
    built = {"dark": None}

    pop.connect("map",
                lambda *_a: _fill_summary_body(pop, scroll, text, built))

    foot_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    foot = Gtk.Label(xalign=0.0)
    foot.set_hexpand(True)
    foot.set_wrap(True)
    foot.set_max_width_chars(88)
    foot.set_markup(
        "<span size='small' alpha='70%'>— {}</span>".format(
            GLib.markup_escape_text(summary_attribution(summary))))
    foot_row.append(foot)
    copy_btn = Gtk.Button(label="Copy")
    copy_btn.add_css_class("flat")
    copy_btn.set_valign(Gtk.Align.CENTER)
    copy_btn.set_tooltip_text("Copy the summary text")
    copy_btn.connect(
        "clicked",
        lambda b, t=(summary.get("text") or "").strip():
            b.get_clipboard().set(t))
    foot_row.append(copy_btn)
    box.append(foot_row)

    pop.set_child(box)
    btn.set_popover(pop)
    return btn


def _pdf_comment_count(sidecar_path):
    """Number of highlights in this sidecar that carry a non-empty
    comment. Returns 0 on a missing or unreadable sidecar — surfacing
    a "no comments" state is the same as not having an indicator."""
    if not sidecar_path:
        return 0
    try:
        record = sidecar.read(sidecar_path)
    except (OSError, ValueError):
        return 0
    return _comment_count(record)


# Card thumbnail frame, in pixels. The no-PDF placeholder is scaled
# to the same height so it lines up with real thumbnails.
_THUMB_WIDTH = 146
_THUMB_HEIGHT = 185

# Placeholder for an entry with no PDF — a BibTeX-only "ghost"
# reference. The stock `text-x-generic-symbolic` is whatever the
# platform icon theme provides, and on macOS that is not a good
# match for the PDF thumbnails it sits beside; this is our own
# drawing, shipped with the package. Loaded by path rather than
# through the icon theme: it is a full-colour illustration, and an
# icon-theme lookup would recolour it and square its A4 proportions.
_NO_PDF_SVG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "icons", "hicolor", "scalable", "actions", "alexandria-no-pdf.svg")

_no_pdf_cache = {}


def no_pdf_paintable(height):
    """The no-PDF page drawing, scaled to `height` and cached.

    Returns None if it cannot be loaded, so a card falls back to the
    stock icon rather than failing to build."""
    got = _no_pdf_cache.get(height)
    if got is not None:
        return got
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            _NO_PDF_SVG, -1, height, True)
        tex = Gdk.Texture.new_for_pixbuf(pb)
    except Exception:
        tex = None
    _no_pdf_cache[height] = tex
    return tex


def _comment_count(record):
    """Commented highlights in an already-read sidecar record."""
    if not record:
        return 0
    return sum(
        1 for h in (record.get("highlights") or [])
        if (h.get("comment") or "").strip())


def make_card(row, parent_window, conn, on_saved, mark_labels=None,
              pdb_by_paper=None):
    # One sidecar read, shared by the comment count, the summary chip
    # and the metadata chip. Each used to read and parse the file for
    # itself — three reads per card, on every full rebuild.
    card_record = _sidecar_record(row["sidecar_path"])
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    box.set_margin_start(8)
    # 8 px sat under the results list's overlay scrollbar (which is
    # wider than that when hovered) — same overlap 4af9a98 fixed for
    # the author-popover button. 10 px extra keeps the card clear.
    box.set_margin_end(18)
    box.set_margin_top(6)
    box.set_margin_bottom(6)

    is_ghost = sidecar.is_ghost_path(row["pdf_path"])

    img = Gtk.Image()
    img.set_pixel_size(140)
    # Ghost (BibTeX-only) entries have no PDF and no thumbnail; show
    # our own "no PDF" page so the difference is obvious and the
    # placeholder sits properly beside the real thumbnails.
    ghost_page = no_pdf_paintable(_THUMB_HEIGHT) if is_ghost else None
    if ghost_page is not None:
        img.set_from_paintable(ghost_page)
    else:
        img.set_from_icon_name("text-x-generic-symbolic" if is_ghost
                               else "application-pdf")
    if (not is_ghost and row["thumb_path"]
            and os.path.isfile(row["thumb_path"])):
        try:
            tex = Gdk.Texture.new_from_file(Gio.File.new_for_path(row["thumb_path"]))
            img.set_from_paintable(tex)
        except Exception:
            pass
    frame = Gtk.Frame()
    frame.set_size_request(_THUMB_WIDTH, _THUMB_HEIGHT)
    comment_count = (0 if is_ghost
                     else _comment_count(card_record))
    if comment_count:
        # Yellow count-chip in the top-right of the thumbnail signals
        # "this PDF has commented highlights". The chip text is plain
        # digits — colour emoji rendering can crash CoreText/Cairo on
        # macOS, so we lean on the yellow background (matching the
        # viewer's comment-marker colour) and the tooltip below to
        # carry the meaning. `can-target=False` lets the click pass
        # through to the frame's open-viewer gesture.
        overlay = Gtk.Overlay()
        overlay.set_child(img)
        chip = Gtk.Label()
        # Background matches viewer.py:_HIGHLIGHT_FILL (RGB 1.0,0.95,0.0)
        # so the chip, the highlight, and the in-margin marker all read
        # as one yellow.
        chip.set_markup(
            '<small><span background="#fff200" foreground="#000000">'
            ' {} </span></small>'.format(comment_count))
        chip.set_halign(Gtk.Align.END)
        chip.set_valign(Gtk.Align.START)
        chip.set_margin_top(4)
        chip.set_margin_end(4)
        chip.set_can_target(False)
        overlay.add_overlay(chip)
        frame.set_child(overlay)
    else:
        frame.set_child(img)
    if not is_ghost:
        frame.set_cursor_from_name("pointer")
        tip = "View PDF"
        if comment_count:
            tip += "\n{} comment{}".format(
                comment_count, "" if comment_count == 1 else "s")
        frame.set_tooltip_text(tip)
        click = Gtk.GestureClick.new()
        click.set_button(1)
        click.connect(
            "released",
            lambda *_: viewer.open_viewer(parent_window, row["pdf_path"],
                                          row["sidecar_path"]))
        frame.add_controller(click)
    else:
        frame.set_tooltip_text(
            "BibTeX-only entry — drop a PDF here to attach it")
        # Drop target: a PDF dropped onto this thumbnail is attached
        # to the ghost via bibtex_import.attach_pdf_to_ghost().
        ghost_drop = Gtk.DropTarget.new(Gdk.FileList,
                                        Gdk.DragAction.COPY)
        ghost_drop.connect(
            "drop",
            lambda t, value, x, y, r=row:
                parent_window._on_ghost_drop(t, value, r))
        frame.add_controller(ghost_drop)
    box.append(frame)

    text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    text.set_hexpand(True)

    btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    if not is_ghost:
        open_btn = Gtk.Button.new_from_icon_name("document-open-symbolic")
        open_btn.set_tooltip_text("View PDF")
        open_btn.connect(
            "clicked",
            lambda _b: viewer.open_viewer(parent_window, row["pdf_path"],
                                          row["sidecar_path"]))
        btn_row.append(open_btn)
    else:
        # "Get PDF" — try every OA source we know (OpenAlex,
        # Unpaywall, EuropePMC) and on success run the ghost-merge
        # automatically. If nothing OA is downloadable (paywall,
        # Cloudflare, no OA URL), fall back to opening the DOI in the
        # browser so the user can save and drag in.
        get_btn = Gtk.Button.new_from_icon_name("folder-download-symbolic")
        if row["doi"]:
            get_btn.set_tooltip_text(
                "Get PDF — try downloading an open-access copy from "
                "OpenAlex, Unpaywall or EuropePMC; on failure, open "
                "the DOI in your browser.")
            get_btn.connect(
                "clicked",
                lambda _b, r=row: parent_window._on_get_pdf(r))
        else:
            get_btn.set_sensitive(False)
            get_btn.set_tooltip_text(
                "Get PDF — disabled: no DOI on this entry. "
                "Search for one first, or edit metadata to add it.")
        btn_row.append(get_btn)

        # On no-DOI ghosts, offer a "search OpenAlex for DOI" button.
        if not row["doi"]:
            find_btn = Gtk.Button.new_from_icon_name("system-search-symbolic")
            find_btn.set_tooltip_text(
                "Search OpenAlex for a DOI matching this entry's "
                "title + authors + year.")
            find_btn.connect(
                "clicked",
                lambda _b, r=row: parent_window._on_find_doi(r))
            btn_row.append(find_btn)
    edit_btn = Gtk.Button.new_from_icon_name("document-properties-symbolic")
    edit_btn.set_tooltip_text("Edit metadata")
    edit_btn.connect(
        "clicked",
        lambda _b: edit_dialog.open_editor(
            parent_window, conn,
            row["pdf_path"], row["sidecar_path"], on_saved))
    btn_row.append(edit_btn)
    if not is_ghost:
        rename_btn = Gtk.Button.new_from_icon_name("edit-rename-symbolic")
        rename_btn.set_tooltip_text("Rename PDF")
        rename_btn.connect("clicked",
                           lambda _b: parent_window._open_rename_dialog(row))
        btn_row.append(rename_btn)

        regen_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        regen_btn.set_tooltip_text(
            "Regenerate entry — re-extract from the PDF and re-fetch "
            "metadata (CrossRef / OpenAlex / PDB mentions). Tags, "
            "notes and citation count are preserved.")
        regen_btn.connect(
            "clicked",
            lambda _b, r=row, b=None: parent_window._on_regen_entry(r, _b))
        btn_row.append(regen_btn)
    if row["doi"]:
        related_btn = Gtk.Button.new_from_icon_name("view-more-symbolic")
        related_btn.set_tooltip_text(
            "Related works (OpenAlex)\n"
            "Note: similarity is fuzzy and topic-based, "
            "results can be loose")
        related_btn.connect(
            "clicked",
            lambda b: parent_window._open_related_popover(b, row))
        btn_row.append(related_btn)
        cited_by_btn = Gtk.Button.new_from_icon_name("mail-forward-symbolic")
        cited_by_btn.set_tooltip_text(
            "Cited by — papers that cite this one (OpenAlex)\n"
            "Shows the most recent and the most-cited citing papers")
        cited_by_btn.connect(
            "clicked",
            lambda b: parent_window._open_cited_by_popover(b, row))
        # The card already says "cited 0×" a few pixels away; an
        # enabled button beside it invites a round-trip to be told
        # the same thing. `== 0`, not falsiness: `None` means the count
        # has never been fetched, and greying that would hide a
        # working button on a guess.
        if row["citations"] == 0:
            cited_by_btn.set_sensitive(False)
            cited_by_btn.set_tooltip_text(
                "No papers cite this one yet (OpenAlex)")
        btn_row.append(cited_by_btn)
        refs_btn = Gtk.Button.new_from_icon_name("mail-reply-all-symbolic")
        refs_btn.set_tooltip_text(
            "References — papers this one cites (OpenAlex)\n"
            "Listed in publication order")
        refs_btn.connect(
            "clicked",
            lambda b: parent_window._open_references_popover(b, row))
        btn_row.append(refs_btn)
    if row["abstract"]:
        abstract_btn = Gtk.Button.new_from_icon_name(
            "format-justify-fill-symbolic")
        abstract_btn.set_tooltip_text("Show abstract")
        abstract_btn.connect(
            "clicked",
            lambda b: parent_window._open_abstract_popover(b, row))
        btn_row.append(abstract_btn)
    delete_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
    delete_btn.set_tooltip_text("Delete PDF from library")
    delete_btn.connect("clicked",
                       lambda _b: parent_window._confirm_delete(row))
    btn_row.append(delete_btn)
    path_lbl = Gtk.Label()
    if is_ghost:
        # Show "BibTeX entry: <key>" instead of `bibtex:<key>` directly.
        key = row["pdf_path"].split(":", 1)[1] if ":" in row["pdf_path"] else "?"
        path_lbl.set_markup(
            '<small><span alpha="65%">BibTeX entry: </span>'
            '<tt>{}</tt></small>'.format(GLib.markup_escape_text(key)))
    else:
        path_lbl.set_markup("<small><tt>{}</tt></small>".format(
            GLib.markup_escape_text(row["pdf_path"])))
    path_lbl.set_halign(Gtk.Align.START)
    path_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    path_lbl.set_max_width_chars(70)
    path_lbl.set_selectable(True)
    btn_row.append(path_lbl)
    text.append(btn_row)

    title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    mark_badge = make_mark_badge(row["mark"], labels=mark_labels)
    if mark_badge is not None:
        title_row.append(mark_badge)
    pre_chip = make_preprint_status(row, conn, parent_window)
    if pre_chip is not None:
        title_row.append(pre_chip)
    # Crossmark chip — retraction / correction / etc. Drawn before
    # the license chip so the more critical signal lands closer to
    # the title.
    try:
        cm_label = row["crossmark_label"] if "crossmark_label" in row.keys() else None
        cm_sev   = row["crossmark_severity"] if "crossmark_severity" in row.keys() else None
        cm_year  = row["crossmark_year"] if "crossmark_year" in row.keys() else None
        cm_doi   = row["crossmark_doi"] if "crossmark_doi" in row.keys() else None
    except Exception:
        cm_label = cm_sev = cm_year = cm_doi = None
    cm_chip = make_crossmark_chip(cm_label, cm_sev, cm_year, cm_doi)
    if cm_chip is not None:
        title_row.append(cm_chip)
    title = Gtk.Label()
    title.set_markup("<span foreground='{}'><b>{}</b></span>".format(
        _title_color(parent_window),
        safe_pango_markup(row["title"] or "(untitled)")))
    # FILL, not START. In a horizontal box a wrapping label is measured
    # for the row's height, and its natural width for that height is
    # the narrowest that fits. A chip taller than one line of title (the
    # MenuButton behind "Unverified" / "Check metadata", the summary
    # chip) made the row tall, and a START-aligned title then shrank to
    # that width: "Early Ribbon" / "diagrams for Proteins" with the rest
    # of the row empty. Filling the slot makes the title wrap only at
    # the window edge; xalign keeps the text on the left.
    title.set_halign(Gtk.Align.FILL)
    title.set_xalign(0.0)
    title.set_wrap(True)
    title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    # WORD_CHAR lets Pango break *inside* a word when it can't fit,
    # and Pango then inserts a hyphen at the break by default. On a
    # filename-derived title that invents punctuation the file never
    # had: "04_WatsonCrick_DNA_Structure_1953" wrapped as
    # "04_WatsonCrick_D-" / "NA_Structure_1953", which reads as a
    # hyphen in the title rather than a line break. Titles are data,
    # so never add characters to them.
    _no_hyphens = Pango.AttrList()
    _no_hyphens.insert(Pango.attr_insert_hyphens_new(False))
    title.set_attributes(_no_hyphens)
    title.set_max_width_chars(80)
    title.set_selectable(True)
    title.set_hexpand(True)
    title_row.append(title)

    # License / OA chip sits to the right of the title — it's
    # informational rather than critical, so the title gets the
    # left edge and the chip rides the right margin. The title
    # has hexpand=True above, so anything appended after it gets
    # pushed all the way over.
    try:
        lic_label = row["license_label"] if "license_label" in row.keys() else None
        lic_url   = row["license_url"]   if "license_url"   in row.keys() else None
    except Exception:
        lic_label, lic_url = None, None
    lic_chip = make_license_chip(lic_label, lic_url)
    if lic_chip is not None:
        lic_chip.set_valign(Gtk.Align.START)
        title_row.append(lic_chip)
    else:
        # No CrossRef license — fall back to OpenAlex's is_oa /
        # oa_status. Catches Science / Nature / Cell etc. where
        # CrossRef carries no license but OpenAlex knows the OA
        # status via PubMed Central or institutional deposits.
        try:
            is_oa_v = row["is_oa"] if "is_oa" in row.keys() else None
            oa_st   = row["oa_status"] if "oa_status" in row.keys() else None
        except Exception:
            is_oa_v, oa_st = None, None
        oa_chip = make_oa_chip(is_oa_v, oa_st)
        if oa_chip is not None:
            oa_chip.set_valign(Gtk.Align.START)
            title_row.append(oa_chip)
    for ft_chip in make_fulltext_chips(row["pdf_path"]):
        ft_chip.set_valign(Gtk.Align.START)
        title_row.append(ft_chip)
    si_of = (card_record or {}).get("si_of")
    if si_of:
        si_badge = make_supplement_badge(si_of)
        si_badge.set_valign(Gtk.Align.START)
        title_row.append(si_badge)

    grant_project = confirmed_ukri_grant(
        card_record, getattr(parent_window, "conn", None))
    grant_chip = make_funding_chip(grant_project)
    if grant_chip is not None:
        grant_chip.set_valign(Gtk.Align.START)
        title_row.append(grant_chip)

    meta_chip = make_metadata_chip(
        card_record, parent_window,
        row["pdf_path"], row["sidecar_path"], on_saved)
    if meta_chip is not None:
        meta_chip.set_valign(Gtk.Align.START)
        title_row.append(meta_chip)
    card_summary = _summary_of(card_record)
    if card_summary:
        s_chip = make_summary_chip(card_summary)
        s_chip.set_valign(Gtk.Align.START)
        title_row.append(s_chip)
    text.append(title_row)

    # "Supplement to: <parent>" — a supporting-information file's
    # own metadata says little, so name the article it belongs to
    # and make it one click away.
    if si_of and (si_of.get("title") or si_of.get("doi")):
        parent_lbl = Gtk.Label(xalign=0.0)
        parent_lbl.set_wrap(True)
        parent_lbl.set_max_width_chars(70)
        parent_lbl.set_markup(
            "<span size='small' alpha='75%'>Supplement to:</span> "
            "<a href='alex:si-parent'>{}</a>".format(
                safe_pango_markup(
                    si_of.get("title") or si_of.get("doi"))))
        if parent_window is not None and si_of.get("doi"):
            parent_lbl.connect(
                "activate-link",
                lambda _l, _u, d=si_of["doi"]: (
                    parent_window._navigate_to_doi(d), True)[1])
        parent_lbl.set_tooltip_text(si_of.get("doi") or "")
        text.append(parent_lbl)

    # Authors row: clickable, opens a popover with the full list and
    # per-author actions. Styled as a "link" so the user sees it's
    # different from a plain label.
    n_authors = 0
    try:
        n_authors = len(json.loads(row["authors_json"] or "[]"))
    except (TypeError, ValueError):
        pass
    auth_text = authors_str(row["authors_json"])
    if len(auth_text) > 120:
        auth_text = auth_text[:117] + "..."
    suffix = "  ▾"
    if n_authors > 4 and "..." not in auth_text:
        # Already showed everyone but there are >4 — keep the caret.
        pass
    if "..." in auth_text:
        suffix = "  ({} authors)  ▾".format(n_authors)
    # With no authors at all (extraction found nothing, or the PDF
    # was never enriched) `auth_text` is empty and this row collapses
    # to a lone "▾" that opens an empty popover. Skip just the button
    # — the rest of the card (year, journal, rating, PDB links) still
    # has to be built, so this is a guard, not an early return.
    if auth_text.strip():
        auth_btn = Gtk.Button()
        auth_btn.add_css_class("flat")
        auth_btn.add_css_class("alexandria-author-link")
        auth_btn.set_halign(Gtk.Align.START)
        auth_btn.set_has_frame(False)
        auth_btn.set_tooltip_text("Click for full author list and actions")
        auth_inner = Gtk.Label()
        auth_inner.set_markup(
            "<small><span underline='single'>{}</span>{}</small>".format(
                GLib.markup_escape_text(auth_text),
                GLib.markup_escape_text(suffix)))
        auth_inner.set_halign(Gtk.Align.START)
        auth_inner.set_ellipsize(Pango.EllipsizeMode.END)
        auth_inner.set_max_width_chars(80)
        auth_btn.set_child(auth_inner)
        auth_btn.connect("clicked",
                         lambda b: parent_window._open_authors_popover(b, row))
        text.append(auth_btn)

    yj_bits = []
    if row["year"]:
        yj_bits.append(str(row["year"]))
    if row["journal"]:
        yj_bits.append(row["journal"])
    if row["citations"] is not None:
        yj_bits.append("cited {}×".format(row["citations"]))
    if yj_bits:
        yj_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        yj_row.set_halign(Gtk.Align.START)
        yj = Gtk.Label()
        yj.set_markup("<small><i>{}</i></small>".format(
            GLib.markup_escape_text("  ·  ".join(yj_bits))))
        yj.set_halign(Gtk.Align.START)
        yj_row.append(yj)
        # Per-year citations sparkline, when we have OpenAlex data.
        cby_json = (row["citations_by_year_json"]
                    if "citations_by_year_json" in row.keys() else None)
        try:
            cby = json.loads(cby_json or "[]")
        except (TypeError, ValueError):
            cby = []
        spark = make_citation_sparkline(cby)
        if spark is not None:
            yj_row.append(spark)
        text.append(yj_row)

    stars = citation_stars_markup(row["citations"])
    if stars:
        star_lbl = Gtk.Label()
        star_lbl.set_markup("<small>{}</small>".format(stars))
        star_lbl.set_halign(Gtk.Align.START)
        text.append(star_lbl)

    # Funders. Up to two displayed inline on the button label
    # ("Funded by NIH, Wellcome"); the rest collapse to "+N more"
    # so a heavily-funded consortium paper doesn't blow the card
    # height up. Click → popover with each grant as a clickable
    # link to the registry (Gateway to Research for UKRI funders,
    # NIH RePORTER, NSF Award Search, OSTI, CORDIS — see
    # funding_links.py for the dispatch table).
    grants_json = (row["grants_json"]
                   if "grants_json" in row.keys() else None)
    try:
        grants = json.loads(grants_json or "[]")
    except (TypeError, ValueError):
        grants = []
    if grants:
        # Dedupe: OpenAlex's awards array often repeats the same
        # (funder, award_id) pair (the Argonne paper had 33 awards
        # collapsing to 9 unique funders).
        seen = set()
        unique = []
        for g in grants:
            key = (g.get("funder") or "", g.get("award_id") or "")
            if key in seen:
                continue
            seen.add(key)
            unique.append(g)
        # Distinct funder names for the button label.
        funder_names = []
        for g in unique:
            f = g.get("funder")
            if f and f not in funder_names:
                funder_names.append(f)
        if funder_names:
            visible = funder_names[:2]
            extra = len(funder_names) - len(visible)
            txt = "Funded by " + ", ".join(visible)
            if extra > 0:
                txt += " · +{} more".format(extra)
            funder_btn = Gtk.Button()
            funder_btn.add_css_class("flat")
            funder_btn.set_halign(Gtk.Align.START)
            funder_btn.set_can_focus(False)
            funder_lbl = Gtk.Label(xalign=0.0)
            # Wrap with a width cap so a long funder name (or two)
            # doesn't set the whole window's minimum width. The full
            # list stays available via the click-popover and tooltip.
            funder_lbl.set_wrap(True)
            funder_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            funder_lbl.set_max_width_chars(60)
            funder_lbl.set_markup(
                "<small><span alpha='75%'>{}</span></small>".format(
                    GLib.markup_escape_text(txt)))
            funder_btn.set_child(funder_lbl)
            funder_btn.set_tooltip_text(
                "Show all funders and award IDs with clickable links")
            funder_btn.connect(
                "clicked",
                lambda b, gs=unique, d=row["doi"]:
                    _open_funders_popover(b, gs, d, parent_window))
            text.append(funder_btn)

    # Auto-keywords (OpenAlex concepts). Hidden by default — they bulk
    # the card up without being especially actionable. Will be revealed
    # by a future "Display Options → Verbose" preset.
    if display_auto_keywords:
        auto_kw_json = (row["auto_keywords_json"]
                        if "auto_keywords_json" in row.keys() else None)
        try:
            auto_kw = json.loads(auto_kw_json or "[]")
        except (TypeError, ValueError):
            auto_kw = []
        if auto_kw:
            kw_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            for kw in auto_kw[:5]:
                kw_row.append(make_keyword_chip(kw))
            text.append(kw_row)

    try:
        # `pdb_by_paper` is the whole page's mentions, fetched in one
        # query by the caller; fall back to a per-card query for
        # callers that build a single card.
        mentions = (pdb_by_paper.get(row["id"], [])
                    if pdb_by_paper is not None
                    else pdb_mentions.get_pdb_mentions(conn, row["id"]))
        pdb_ids = sorted({m["pdb_id"].upper() for m in mentions})
    except Exception:
        pdb_ids = []
    if pdb_ids:
        # One Gtk.Label per PDB id (rather than a single label with all
        # links inline) so right-click can target a specific accession
        # code — the popover offers "Open in Coot" for that code.
        # FlowBox wraps the chips onto multiple rows when the card is
        # narrower than the full set; a plain HORIZONTAL Box would run
        # them off the edge of the window for papers with many PDB ids.
        pdb_row = Gtk.FlowBox()
        pdb_row.set_selection_mode(Gtk.SelectionMode.NONE)
        pdb_row.set_homogeneous(False)
        pdb_row.set_max_children_per_line(64)
        pdb_row.set_column_spacing(6)
        pdb_row.set_row_spacing(2)
        prefix = Gtk.Label()
        prefix.set_use_markup(True)
        prefix.set_markup("<span size='small' alpha='75%'>PDB:</span>")
        pdb_row.append(prefix)
        for pid in pdb_ids:
            pdb_row.append(_make_pdb_chip(pid, parent_window))
        text.append(pdb_row)

    box.append(text)
    box.alexandria_pdf_path = row["pdf_path"]

    focus_click = Gtk.GestureClick.new()
    focus_click.set_button(0)
    focus_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    focus_click.connect(
        "pressed",
        lambda *_: parent_window._mark_focus(row["pdf_path"]))
    box.add_controller(focus_click)

    # Right-click (or press-and-hold) → "Cite this paper as…" submenu.
    # One button per vendored CSL style; click → format → clipboard →
    # toast.
    gestures.add_context_menu(
        box,
        lambda g, x, y: _show_cite_menu(g, x, y, row, parent_window))

    return box


def _open_funders_popover(anchor_btn, grants, doi, parent_window):
    """Popover anchored under the card's 'Funded by …' button. One
    row per `(funder, award_id)`: funder name in plain text on the
    left, award ID as a clickable link on the right pointing at the
    relevant registry (Gateway to Research / NIH RePORTER / NSF /
    OSTI / CORDIS) or a DuckDuckGo search fallback. `grants` is
    the already-deduped list from the card builder. `doi` is the
    paper's DOI — used to build the footer link to the OpenAlex
    Work page where errors can be reported."""
    pop = Gtk.Popover()
    pop.set_parent(anchor_btn)
    pop.set_has_arrow(True)
    pop.set_autohide(True)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    outer.set_margin_start(10)
    outer.set_margin_end(10)
    outer.set_margin_top(8)
    outer.set_margin_bottom(8)

    header = Gtk.Label(xalign=0.0)
    header.set_markup("<b>Funding</b>")
    header.set_margin_bottom(4)
    outer.append(header)

    # Sort by funder name so the same funder's awards cluster.
    rows = sorted(
        grants, key=lambda g: ((g.get("funder") or "").lower(),
                               (g.get("award_id") or "")))

    grid = Gtk.Grid()
    grid.set_column_spacing(12)
    grid.set_row_spacing(2)
    for i, g in enumerate(rows):
        fname = g.get("funder") or "(unknown funder)"
        aid = g.get("award_id")
        f_lbl = Gtk.Label(xalign=0.0)
        f_lbl.set_text(fname)
        f_lbl.set_max_width_chars(55)
        f_lbl.set_wrap(True)
        f_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        grid.attach(f_lbl, 0, i, 1, 1)
        if aid:
            url = funding_links.funding_url(fname, aid)
            a_lbl = Gtk.Label(xalign=0.0)
            a_lbl.set_use_markup(True)
            if url:
                a_lbl.set_markup("<a href='{}'>{}</a>".format(
                    GLib.markup_escape_text(url),
                    GLib.markup_escape_text(aid)))
                a_lbl.connect(
                    "activate-link",
                    lambda _l, uri: (
                        parent_window._open_uri_external(uri), True)[1])
            else:
                a_lbl.set_text(aid)
            a_lbl.set_selectable(True)
            grid.attach(a_lbl, 1, i, 1, 1)
    outer.append(grid)

    # Footer: link to the OpenAlex Work page so the user can
    # report errors upstream (OpenAlex's funder/award extraction
    # is occasionally wrong — see BACKLOG entry "CrossRef funder
    # fallback" for examples). Only useful when we have a DOI,
    # which is almost always.
    if doi:
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.set_margin_top(6)
        sep.set_margin_bottom(4)
        outer.append(sep)
        oa_url = ("https://openalex.org/works/doi:"
                  + urllib.parse.quote(doi, safe=""))
        foot = Gtk.Label(xalign=0.0)
        foot.set_use_markup(True)
        foot.set_markup(
            "<small><span alpha='65%'>Source: OpenAlex · </span>"
            "<a href='{}'>Report errors</a></small>".format(
                GLib.markup_escape_text(oa_url)))
        foot.connect(
            "activate-link",
            lambda _l, uri: (
                parent_window._open_uri_external(uri), True)[1])
        outer.append(foot)

    pop.set_child(outer)
    pop.popup()


def _make_pdb_chip(pdb_id, parent_window):
    """One small clickable PDB accession label.

    Left-click follows the link to PDBe (handled by the standard
    activate-link path). Right-click pops a menu offering 'Open in
    Coot' for this specific code. The chip is also a drag source —
    dragging it onto Coot (or another URL-aware target) hands over
    the RCSB download URL for the entry."""
    code = pdb_id.upper()
    url = "https://www.ebi.ac.uk/pdbe/entry/pdb/" + code.lower()
    rcsb_url = "https://files.rcsb.org/download/" + code.lower() + ".pdb"
    lbl = Gtk.Label()
    lbl.set_use_markup(True)
    # Styled as a link but *not* an <a href> — Gtk.Label's built-in
    # link gesture eats the press sequence and would prevent any
    # DragSource on the same widget from ever starting a drag.
    # Manual click handling instead.
    lbl.set_markup(
        "<span foreground='#3584e4' underline='single'>{}</span>".format(code))
    lbl.set_cursor_from_name("pointer")
    lbl.set_tooltip_text(
        "Open {} on PDBe\n(drag onto Coot to load the structure)".format(code))
    lc = Gtk.GestureClick.new()
    lc.set_button(1)
    lc.connect(
        "released",
        lambda *_: parent_window._open_uri_external(url))
    lbl.add_controller(lc)

    # Drag source: hand over the RCSB .pdb download URL. Build two
    # content providers and union them so the drop target can pick
    # whichever MIME it prefers:
    #   * text/uri-list — the canonical "this is a URL" MIME that
    #     file managers, browsers and Coot recognise.
    #   * text/plain — fallback for editors / terminals that only
    #     accept plain text drops.
    def _prepare(_s, _x, _y, u=rcsb_url):
        uri_bytes = GLib.Bytes.new((u + "\r\n").encode("utf-8"))
        txt_bytes = GLib.Bytes.new(u.encode("utf-8"))
        return Gdk.ContentProvider.new_union([
            Gdk.ContentProvider.new_for_bytes("text/uri-list", uri_bytes),
            Gdk.ContentProvider.new_for_bytes(
                "text/plain;charset=utf-8", txt_bytes),
        ])
    drag = Gtk.DragSource.new()
    drag.set_actions(Gdk.DragAction.COPY)
    drag.connect("prepare", _prepare)
    lbl.add_controller(drag)
    # `capture=True` intercepts the press before Gtk.Label's own
    # link-context-menu handler (the "Copy Link Address / Open Link"
    # popup) runs on the bubble phase, and `claim_click=True` stops it
    # firing as well — see `gestures.add_context_menu`.
    gestures.add_context_menu(
        lbl,
        lambda g, x, y: _show_pdb_menu(g, x, y, code, parent_window),
        capture=True, claim_click=True)
    return lbl


def _show_pdb_menu(gesture, x, y, code, parent_window):
    """Right-click menu on a PDB chip — offers 'Open in Coot'.

    The popover is parented to the chip's FlowBox ancestor (a proper
    container) rather than the chip Gtk.Label itself: parenting on a
    Label deadlocked the main loop on the first menu click."""
    chip = gesture.get_widget()
    anchor = chip.get_ancestor(Gtk.FlowBox) or chip
    pop = Gtk.Popover()
    pop.set_parent(anchor)
    pop.set_has_arrow(True)
    pop.set_autohide(True)

    # Point at the chip's allocation inside the anchor; raw click
    # coords are in chip-local space and meaningless to a popover
    # parented elsewhere.
    ok, bounds = chip.compute_bounds(anchor)
    rect = Gdk.Rectangle()
    if ok:
        rect.x = int(bounds.origin.x)
        rect.y = int(bounds.origin.y)
        rect.width = int(bounds.size.width)
        rect.height = int(bounds.size.height)
    else:
        rect.x = rect.y = 0
        rect.width = rect.height = 1
    pop.set_pointing_to(rect)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    outer.set_margin_start(8)
    outer.set_margin_end(8)
    outer.set_margin_top(6)
    outer.set_margin_bottom(6)

    btn = Gtk.Button(label="Open {} in Coot".format(code))
    btn.add_css_class("flat")
    btn.set_halign(Gtk.Align.START)

    btn.connect(
        "clicked",
        lambda _b: _open_pdb_in_coot(code, parent_window, pop))
    outer.append(btn)

    pop.set_child(outer)
    # Defer popup() to the next main-loop iteration so the gesture's
    # grab on the right-click press is fully released first. Showing
    # the autohide popover during the still-active grab triggers
    # "Tried to map a grabbing popup with a non-top most parent" and
    # leaves the popover in a half-mapped state.
    GLib.idle_add(lambda: (pop.popup(), False)[1])


def _open_pdb_in_coot(code, parent_window, pop):
    """Launch `coot --no-state-script --code <code>` fully detached.

    Resolution order for the coot executable:
      1. `coot_path` key in ~/.config/Alexandria/config.json
      2. $COOT env var
      3. plain `coot` on the inherited PATH

    stdin/stdout/stderr → /dev/null and start_new_session=True so
    coot survives Alexandria's exit and never blocks on a pipe
    buffer.
    """
    pop.popdown()
    coot_exe = prefs.get_coot_path() or shutil.which("coot") or "coot"
    cmd = [coot_exe, "--no-state-script", "--code", code]
    devnull_r = devnull_w = None
    try:
        devnull_r = open(os.devnull, "rb")
        devnull_w = open(os.devnull, "wb")
        subprocess.Popen(
            cmd,
            stdin=devnull_r,
            stdout=devnull_w,
            stderr=devnull_w,
            close_fds=True,
            start_new_session=True)
    except FileNotFoundError:
        parent_window._toast(
            "coot not found — set \"coot_path\" in "
            "~/.config/Alexandria/config.json",
            timeout=8)
        return
    except Exception as e:
        parent_window._toast(
            "Couldn't launch coot: {}".format(e), timeout=6)
        print("coot launch failed:", e)
        return
    finally:
        if devnull_r is not None:
            devnull_r.close()
        if devnull_w is not None:
            devnull_w.close()
    parent_window._toast("Opening {} in Coot…".format(code))


def _show_cite_menu(gesture, x, y, row, parent_window):
    """Pop a small "Cite this paper as…" menu next to the click. Each
    button formats the citation in that style and copies it to the
    clipboard. Anchored to the card widget; positioned at the click
    point via `set_pointing_to`."""
    anchor = gesture.get_widget()
    pop = Gtk.Popover()
    pop.set_parent(anchor)
    pop.set_has_arrow(True)
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
    pop.set_pointing_to(rect)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    outer.set_margin_start(8)
    outer.set_margin_end(8)
    outer.set_margin_top(6)
    outer.set_margin_bottom(6)
    header = Gtk.Label(xalign=0.0)
    header.set_markup(
        "<small><span alpha='65%'>Cite this paper as…</span></small>")
    outer.append(header)

    for style in csl_format.list_styles():
        btn = Gtk.Button(label=style["label"])
        btn.add_css_class("flat")
        btn.set_halign(Gtk.Align.START)
        btn.connect(
            "clicked",
            lambda _b, s=style: _do_copy_citation(
                s, row, parent_window, pop))
        outer.append(btn)

    # A second heading rather than four more entries in the list
    # above: those are prose citation *styles*, these are data
    # *formats*, and BibTeX sitting under "Cite this paper as…"
    # alongside APA and Chicago would be a category error.
    #
    # "Extract as…", not "Export as…": the hamburger menu already
    # uses Export to mean writing a file through a save dialog, so a
    # card menu offering "Export → BibTeX" that silently copied to
    # the clipboard would contradict the app's own vocabulary.
    outer.append(Gtk.Separator())
    extract_header = Gtk.Label(xalign=0.0)
    extract_header.set_markup(
        "<small><span alpha='65%'>Extract as…</span></small>")
    outer.append(extract_header)

    for label, fmt in (("BibTeX", "bibtex"), ("RIS", "ris")):
        btn = Gtk.Button(label=label)
        btn.add_css_class("flat")
        btn.set_halign(Gtk.Align.START)
        btn.connect(
            "clicked",
            lambda _b, f=fmt, l=label: _do_copy_record(
                f, l, row, parent_window, pop))
        outer.append(btn)

    pop.set_child(outer)
    pop.popup()


def _do_copy_record(fmt, label, row, parent_window, pop):
    """Copy this paper as one BibTeX entry or one RIS record.

    Both formats could already render a single record —
    `sidecar_to_bibtex_record` and `sidecar_to_ris_lines` take one
    paper, and nothing about them was list-only. The only callers
    were the whole-library exports behind a save dialog, so there
    was no way to get the BibTeX for the paper in front of you."""
    try:
        rec = sidecar.read(row["sidecar_path"])
    except Exception as e:
        parent_window._toast(
            "Could not read sidecar: {}".format(e), timeout=6)
        pop.popdown()
        return
    try:
        if fmt == "bibtex":
            text = bibtex_export.records_to_text(
                [bibtex_export.sidecar_to_bibtex_record(
                    rec, row["pdf_path"])])
        else:
            # lines_to_text takes one record's (tag, value) pairs,
            # unlike records_to_text which takes a list of records.
            text = ris_export.lines_to_text(
                ris_export.sidecar_to_ris_lines(rec, row["pdf_path"]))
    except Exception as e:
        parent_window._toast(
            "Could not build {}: {}".format(label, e), timeout=6)
        pop.popdown()
        return
    if not text or not text.strip():
        parent_window._toast(
            "Nothing to copy — the record is empty", timeout=5)
        pop.popdown()
        return
    parent_window.get_clipboard().set(text)
    parent_window._toast("Copied as {}".format(label))
    pop.popdown()


def _do_copy_citation(style, row, parent_window, pop):
    """Format the citation in `style` and copy it to the clipboard.
    Reads the sidecar fresh so any edits since the card was rendered
    are reflected."""
    try:
        rec = sidecar.read(row["sidecar_path"])
    except Exception as e:
        parent_window._toast(
            "Could not read sidecar: {}".format(e), timeout=6)
        pop.popdown()
        return
    try:
        text = csl_format.format_citation(
            rec, style["key"], mode="bibliography")
    except Exception as e:
        parent_window._toast(
            "Format failed: {}".format(e), timeout=6)
        pop.popdown()
        return
    if not text:
        parent_window._toast("Empty citation — missing fields?", timeout=5)
        pop.popdown()
        return
    clipboard = parent_window.get_clipboard()
    clipboard.set(text)
    parent_window._toast(
        "Copied {} citation".format(style["label"]))
    pop.popdown()


class BrowserWindow(Adw.ApplicationWindow):
    # Set when the pdftoppm-missing toast has been shown for this
    # process. Class-level so opening a second catalogue window doesn't
    # re-toast — the warning is about PATH, which is process-wide.
    _pdftoppm_warned = False

    def __init__(self, app, catalogue):
        """`catalogue` is a `{name, library_root}` dict (see
        `prefs.get_catalogues`). The window opens its own DB
        connection for the catalogue's per-name path; multiple
        windows can coexist, each pointed at a different
        catalogue."""
        super().__init__(application=app)
        self.catalogue = catalogue
        self.library_root = catalogue["library_root"]
        # Per-catalogue DB. Migrations run once per open — both
        # are idempotent so this is cheap even for catalogues
        # that have already been brought up to date.
        self._db_path = index.db_path_for_catalogue(catalogue["name"])
        self.conn = index.open_db(self._db_path)
        sidecar.migrate_library_sidecars(self.library_root)
        index.migrate_sidecar_paths(self.conn)
        # Title: bare "Alexandria" for the default catalogue (to
        # match the pre-multi-catalogue UX); name-suffixed for
        # any user-created catalogue.
        if catalogue["name"] == "default":
            self.set_title("Alexandria")
        else:
            self.set_title(
                "Alexandria — {}".format(catalogue["name"]))
        self.set_default_size(900, 700)
        # Icon picked up via the `icons/` search path registered
        # in `on_activate`. Name matches the application_id so
        # window managers and taskbars can use the same lookup.
        self.set_icon_name("io.github.pemsley.Alexandria")

        # Close-request hook so closing this window checkpoints
        # and closes its own DB connection. Without this, with
        # multi-catalogue windows open, only the last-to-close
        # window's conn would get a tidy shutdown via on_shutdown.
        self.connect("close-request", self._on_close_request)

        # ---- Window-scoped Gio actions (driven by menu items) -----
        self._install_actions()

        # ---- Search entry (lives inside a Gtk.SearchBar) ----------
        self.search = Gtk.SearchEntry()
        self.search.set_hexpand(True)
        self.search.set_placeholder_text(
            "Search title / authors / DOI / journal")
        # Pending typing-debounce timer, and the flag that lets a
        # programmatic set skip it.
        self._search_timeout = None
        self._search_applied = None
        # Text this window put in the box itself; the delayed
        # search-changed it provokes is ignored once.
        self._search_forced = None
        self.search.connect("search-changed", self._on_search)
        self.search_bar = Gtk.SearchBar()
        self.search_bar.connect_entry(self.search)
        self.search_bar.set_child(self.search)
        # Modern GNOME pattern: typing anywhere in the window opens the
        # search bar with the typed character.
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.set_show_close_button(True)

        # ---- Marks (used for the filter dropdown + popover) -------
        self.mark_labels = marks_config.load()
        self._MARK_FILTER_VALUES = [None, "red", "orange", "green", "cyan",
                                    index.MARK_FILTER_NONE]
        self.mark_filter_dd = self._build_mark_filter_dd()

        # ---- Sort (key dropdown + asc/desc toggle) ----------------
        # Session-only state; default added_date DESC keeps newly-
        # imported papers at row 0 (the import-flow ergonomic).
        self._SORT_KEY_VALUES = [
            ("added_date",   "Added"),
            ("year",         "Year"),
            ("title",        "Title"),
            ("first_author", "First author"),
            ("last_author",  "Last author"),
            ("citations",    "Citations"),
            ("mark",         "Mark"),
        ]
        self.sort_key_dd = self._build_sort_key_dd()
        self.sort_dir_btn = self._build_sort_dir_btn()

        # ---- HeaderBar --------------------------------------------
        header = Adw.HeaderBar()

        # START: a single "+ Import" menu button covering all import
        # paths and an Export entry. Saves three header slots.
        import_menu = Gio.Menu()
        import_section = Gio.Menu()
        import_section.append("Import Files…",   "win.import-files")
        import_section.append("Import Folder…",  "win.import-folder")
        import_section.append("Import BibTeX…",  "win.import-bibtex")
        import_section.append("Import BibTeX from Clipboard",
                              "win.import-bibtex-clipboard")
        import_section.append("Import from DOI or PubMed ID…",
                              "win.import-doi")
        import_menu.append_section(None, import_section)
        export_section = Gio.Menu()
        export_section.append("Export BibTeX…",  "win.export-bibtex")
        export_section.append("Export RIS…",     "win.export-ris")
        export_section.append("Export CSL JSON…", "win.export-csl-json")
        import_menu.append_section(None, export_section)
        import_btn = Gtk.MenuButton()
        import_btn.set_label("Import")
        import_btn.set_icon_name("list-add-symbolic")
        import_btn.set_always_show_arrow(True)
        import_btn.set_menu_model(import_menu)
        import_btn.set_tooltip_text("Import / Export")
        header.pack_start(import_btn)

        # END: hamburger first → far right; then mark filter; then
        # search toggle. Order in pack_end is rightmost-first.
        hamburger_menu = Gio.Menu()
        # Catalogues section. One menu entry per configured
        # catalogue (clicking opens that catalogue in a new
        # window), plus "New catalogue…" which prompts for a name
        # and a folder. The active catalogue is included for
        # symmetry but is a no-op (the user is already looking at
        # it) — they can tell which one they're in from the
        # window title.
        catalogues_section = Gio.Menu()
        for c in prefs.get_catalogues():
            catalogues_section.append(
                "Open: " + c["name"],
                "win.open-catalogue('{}')".format(
                    c["name"].replace("'", "\\'")))
        catalogues_section.append("New catalogue…",
                                  "win.new-catalogue")
        catalogues_section.append("Remove catalogue…",
                                  "win.remove-catalogue")
        hamburger_menu.append_section("Catalogues",
                                      catalogues_section)
        discover_section = Gio.Menu()
        discover_section.append("Authors…", "win.authors")
        # Not "(OpenAlex)": the window has five tabs and two of them
        # go elsewhere — By PDB asks PDBe, Preprints asks Europe PMC,
        # and the preprint tab exists precisely *because* OpenAlex is
        # late on preprints. Naming one source in the menu promises
        # something the window does not do, and would need editing
        # again with every source added.
        discover_section.append("Discover…", "win.discover")
        discover_section.append("Subscriptions…", "win.subscriptions")
        hamburger_menu.append_section(None, discover_section)
        tools_section = Gio.Menu()
        tools_section.append(
            "Open PDF Without Importing…", "win.open-pdf-no-import")
        tools_section.append("Toggle terminal", "win.toggle-terminal")
        tools_section.append("Fetch JATS full text…", "win.jats-backfill")
        hamburger_menu.append_section(None, tools_section)
        hamburger_menu.append("Preferences…", "win.preferences")
        hamburger_menu.append("Keyboard Shortcuts", "win.shortcuts")
        hamburger_menu.append("Show Log", "win.show-log")
        hamburger_menu.append("About Alexandria", "win.about")
        hamburger_btn = Gtk.MenuButton()
        hamburger_btn.set_icon_name("open-menu-symbolic")
        hamburger_btn.set_menu_model(hamburger_menu)
        hamburger_btn.set_tooltip_text("Main menu")
        header.pack_end(hamburger_btn)

        header.pack_end(self.mark_filter_dd)

        # Sort dir button is packed first (rightmost of the pair),
        # then key dropdown — so the pair reads "key | dir" L→R.
        header.pack_end(self.sort_dir_btn)
        header.pack_end(self.sort_key_dd)

        self.search_toggle = Gtk.ToggleButton()
        self.search_toggle.set_icon_name("system-search-symbolic")
        self.search_toggle.set_tooltip_text("Search (Ctrl-F)")
        self.search_toggle.bind_property(
            "active",
            self.search_bar, "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL
            | GObject.BindingFlags.SYNC_CREATE)
        header.pack_end(self.search_toggle)

        # ---- Progress strip (toolbar_view top bar) ----------------
        self.progress_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.progress_box.set_margin_start(8)
        self.progress_box.set_margin_end(8)
        self.progress_box.set_margin_bottom(4)
        self.progress_label = Gtk.Label(xalign=0.0)
        self.progress_label.set_hexpand(True)
        self.progress_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_valign(Gtk.Align.CENTER)
        self.progress_box.append(self.progress_label)
        self.progress_box.append(self.progress_bar)
        self.progress_box.set_visible(False)
        self._import_busy = False

        # ---- Status bar (toolbar_view bottom bar) -----------------
        # Stays for now; Phase 3 will replace with Adw.Toast.
        self.status = Gtk.Label()
        self.status.set_halign(Gtk.Align.START)
        self.status.set_use_markup(True)
        self.status.connect("activate-link", self._on_status_link)
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_bar.set_margin_start(8)
        status_bar.set_margin_end(8)
        status_bar.set_margin_top(2)
        status_bar.set_margin_bottom(2)
        status_bar.append(self.status)

        # ---- Results list -----------------------------------------
        self.results_scrolled = Gtk.ScrolledWindow()
        self.results_scrolled.set_vexpand(True)
        self.results_scrolled.set_hexpand(True)
        self.results_scrolled.set_policy(Gtk.PolicyType.AUTOMATIC,
                                         Gtk.PolicyType.AUTOMATIC)
        self.results = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.results_scrolled.set_child(self.results)

        # ---- Toast overlay wraps the results area -----------------
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(self.results_scrolled)

        # ---- Bottom terminal pane (lazily populated) --------------
        # A vertical Gtk.Paned with the cards on top and a hidden
        # wrapper for the VTE on the bottom. Hidden by default;
        # toggled via the "Toggle terminal" hamburger entry. The
        # VTE itself is built on first toggle so headless / no-Vte
        # environments pay zero cost.
        self._terminal_wrapper = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL)
        self._terminal_wrapper.set_visible(False)
        self._terminal = None
        self._terminal_paned = Gtk.Paned.new(Gtk.Orientation.VERTICAL)
        self._terminal_paned.set_start_child(self.toast_overlay)
        self._terminal_paned.set_end_child(self._terminal_wrapper)
        self._terminal_paned.set_resize_start_child(True)
        self._terminal_paned.set_resize_end_child(True)
        self._terminal_paned.set_shrink_start_child(False)
        self._terminal_paned.set_shrink_end_child(False)

        # ---- Compose with Adw.ToolbarView -------------------------
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header)
        toolbar_view.add_top_bar(self.search_bar)
        toolbar_view.add_top_bar(self.progress_box)
        toolbar_view.add_bottom_bar(status_bar)

        # The library, and the welcome page that stands in front of it
        # on a first run. A stack rather than a dialog: a modal asking
        # where to keep files, before the user has seen the
        # application, is a question they cannot yet evaluate — and one
        # dismissed by accident is a decision lost, where a page is
        # still there.
        self._content_stack = Gtk.Stack()
        self._content_stack.add_named(self._terminal_paned, "library")
        self._content_stack.add_named(self._build_welcome_page(), "welcome")
        toolbar_view.set_content(self._content_stack)
        if not prefs.library_root_chosen():
            self._content_stack.set_visible_child_name("welcome")

        self.set_content(toolbar_view)

        # Last card the user interacted with (clicked thumbnail, button
        # row, opened a popover…). Reloads scroll this card back into
        # view so filter changes don't lose the user's place.
        self._focus_pdf_path = None

        self._reload(None)

        # Toast a warning if the SQLite DB landed on a network
        # filesystem. WAL files don't survive NFS-style locking
        # quirks intact and the cache is regeneratable, so the right
        # call is to nudge the user to set XDG_STATE_HOME somewhere
        # local. Defer with idle_add so the toast appears after the
        # window has finished mapping.
        if index.is_network_filesystem(index.DEFAULT_DB_PATH):
            GLib.idle_add(self._toast_network_db)

        # Drop target: accept files (Gdk.FileList) dragged in from the
        # file manager. Copy each PDF into LIBRARY_ROOT and import it;
        # duplicates are detected and the copy discarded.
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        # Ctrl-F focuses the search entry; Ctrl-? is the GNOME
        # convention for "what are the keys?".
        shortcuts = Gtk.ShortcutController()
        shortcuts.add_shortcut(Gtk.Shortcut.new(
            trigger=Gtk.ShortcutTrigger.parse_string("<Control>f"),
            action=Gtk.CallbackAction.new(self._focus_search)))
        shortcuts.add_shortcut(Gtk.Shortcut.new(
            trigger=Gtk.ShortcutTrigger.parse_string("<Control>question"),
            action=Gtk.CallbackAction.new(
                lambda *_a: (self._open_shortcuts(None), True)[1])))
        self.add_controller(shortcuts)

        # Background citation-count refresh.
        self._cit_stop = threading.Event()
        self._cit_failed_session = set()
        threading.Thread(target=self._citation_refresher,
                         daemon=True).start()

        # Background citing-impact pre-fetch. Same shape as the
        # citation refresher: a single daemon thread that walks
        # distinct OpenAlex author IDs across the library and
        # pre-fills the `author_scores` cache so the author
        # dialog's chip resolves instantly. Pause-aware so an
        # arbitrarily large library doesn't burn the polite pool.
        self._asc_stop = threading.Event()
        self._asc_failed_session = set()
        threading.Thread(target=self._author_score_refresher,
                         daemon=True).start()

        # Subscription feed refresher. Walks `subscriptions`,
        # refreshes the stale ones, writes hits into `discovered`.
        # Daemon thread + `_feed_stop` event for clean shutdown,
        # consistent with the other two refreshers above.
        self._feed_stop = threading.Event()
        threading.Thread(target=self._feed_refresher,
                         daemon=True).start()

        # Resolve UKRI grant references so cards can name the grant.
        self._gtr_stop = threading.Event()
        threading.Thread(target=self._gtr_reference_filler,
                         daemon=True).start()

        # One-shot CrossRef-extras backfill. CrossRef-only, so it
        # doesn't touch the OpenAlex budget; one /works/{doi} call
        # per row fills both the license chip and the Crossmark
        # chip (retraction / correction / etc.) for free. Walks
        # every paper that has a DOI but no cached license; runs
        # independently of the 30-day citation-refresh window.
        self._lic_stop = threading.Event()
        threading.Thread(target=self._crossref_extras_backfill,
                         daemon=True).start()

        # One-shot PDB-mention backfill. Walks every non-ghost paper
        # imported before PDB indexing was wired into the importer
        # (i.e. pdb_indexed_at IS NULL). One EuropePMC call per row,
        # plus a local-regex fallback over the PDF full text.
        self._pdb_stop = threading.Event()
        threading.Thread(target=self._pdb_mentions_backfill,
                         daemon=True).start()

        # Live BibTeX export. A poll rather than a callback from the
        # import paths: papers arrive down half a dozen routes (the
        # importer, BibTeX import, ghosts from Discover, the watcher
        # seeing a sidecar appear, the edit dialog) and all of them
        # already go through `index.upsert`, which bumps
        # `index.CHANGE_SERIAL`. Watching one integer catches the lot
        # and cannot be forgotten by the next route added.
        #
        # Two seconds: fast enough that the `.bib` is written before
        # anyone switches to a terminal and runs LaTeX, slow enough
        # that a folder import of 500 PDFs coalesces into one rewrite
        # rather than 500 — see `_bib_live_tick` for how, and why it
        # waits for the library to settle rather than acting on every
        # change. The tick costs an integer compare when nothing has
        # changed, which is almost always.
        self._bib_live_serial = index.CHANGE_SERIAL
        self._bib_live_seen = index.CHANGE_SERIAL
        self._bib_live_busy = False
        self._bib_live_last_error = None
        self._bib_live_timer_id = None
        if bibtex_live.get_path():
            self._bib_live_start_timer()

        # GFileMonitor-based library watcher: react to external file
        # changes in LIBRARY_ROOT (drops via Files / cp / sync tools,
        # plus sidecar rewrites from `alexandria-import --refresh`).
        self._reload_timer_id = None
        self._pending_reload_status = ""
        # Import-start toast coalescing (see import_toast.py). Basenames
        # seen in the current rolling window, the window-expiry timer,
        # and the retained count toast when collapsed (3+).
        self._import_window_names = []
        self._import_window_timer_id = None
        self._import_count_toast = None
        # Built on first use and kept: the ticker holds the queue that
        # stops each milestone being overwritten within 100 ms.
        self._import_ticker = None
        self.library_watcher = watcher_mod.LibraryWatcher(
            self._db_path, self.library_root,
            on_change_cb=self._on_watcher_change,
            on_import_start_cb=self._on_import_start,
            on_import_progress_cb=self._on_import_progress,
            on_sidecar_rejected_cb=self._on_sidecar_rejected,
            skip_roots=self._other_catalogue_roots())
        self.library_watcher.start()
        self.library_watcher.reconcile_startup()
        self.connect("close-request", self._on_close_request)

        # Warn if pypdf isn't available — without it nothing can read
        # the PDF's own metadata, XMP or /Info.
        if not extract._can_read_pdf_metadata():
            GLib.idle_add(self._warn_no_pypdf)

        # Warn (once per process) if pdftoppm isn't on PATH — without
        # it `thumbnail.make_thumbnail` silently produces no PNG, so
        # imported PDFs end up with the generic application-pdf icon
        # instead of a page render. Toast not dialog: the app still
        # works, the user just gets no thumbnails.
        if (not BrowserWindow._pdftoppm_warned
                and shutil.which("pdftoppm") is None):
            BrowserWindow._pdftoppm_warned = True
            GLib.idle_add(self._warn_no_pdftoppm)

    def _warn_no_pypdf(self):
        dlg = Gtk.AlertDialog()
        dlg.set_modal(True)
        dlg.set_message("pypdf not installed")
        dlg.set_detail(
            "The 'pypdf' Python module is not importable in this "
            "environment.\n\n"
            "Metadata extraction will be compromised — nothing can "
            "read the PDF's own XMP packet or /Info dictionary, so "
            "titles, authors, DOI and journal will come only from the "
            "page text, with CrossRef enrichment as a fallback.\n\n"
            "To fix: pip install pypdf")
        dlg.set_buttons(["OK"])
        dlg.set_default_button(0)
        dlg.show(self)
        return False

    def _warn_no_pdftoppm(self):
        """Toast (not dialog) when poppler's pdftoppm isn't on PATH —
        thumbnails won't render but everything else still works, so
        the user shouldn't be blocked by a modal."""
        self._toast(
            "pdftoppm not found on PATH — PDF thumbnails will not be "
            "generated. Install poppler (e.g. `brew install poppler`) "
            "and relaunch.",
            timeout=10)
        return False

    def _focus_search(self, *_args):
        # Reveal the search bar (if hidden) and put the cursor in it.
        self.search_bar.set_search_mode(True)
        self.search.grab_focus()
        self.search.select_region(0, -1)
        return True

    def _other_catalogue_roots(self):
        """All configured catalogue library_roots *except* this
        window's. Passed to the watcher as `skip_roots` so the
        reconcile walk doesn't descend into a nested sibling
        catalogue's folder and import its PDFs into this DB."""
        my = self.catalogue.get("name")
        return [c["library_root"] for c in prefs.get_catalogues()
                if c.get("name") != my and c.get("library_root")]

    def _on_open_catalogue(self, name):
        """Open `name` in a new BrowserWindow attached to the
        same Adw.Application. If it's the catalogue we're already
        looking at, raise our own window instead of duplicating.
        Persists the choice so the next launch opens this
        catalogue by default."""
        print("[open-catalogue] requested name={!r} current={!r}".format(
            name, self.catalogue.get("name")), flush=True)
        if name == self.catalogue["name"]:
            print("[open-catalogue] same catalogue, presenting self",
                  flush=True)
            self.present()
            return
        cat = prefs.get_catalogue(name)
        print("[open-catalogue] prefs.get_catalogue({!r}) -> {!r}".format(
            name, cat), flush=True)
        if cat is None:
            self._toast("Unknown catalogue: {}".format(name))
            return
        try:
            print("[open-catalogue] constructing BrowserWindow", flush=True)
            win = BrowserWindow(self.get_application(), cat)
            print("[open-catalogue] constructed {!r}".format(win),
                  flush=True)
        except Exception as e:
            import traceback
            print("[open-catalogue] construction raised:", flush=True)
            traceback.print_exc()
            self._toast("Open catalogue failed: {}".format(e),
                        timeout=6)
            return
        try:
            prefs.set_current_catalogue(name)
            print("[open-catalogue] prefs.set_current_catalogue ok",
                  flush=True)
            win.present()
            print("[open-catalogue] win.present() returned", flush=True)
        except Exception as e:
            import traceback
            print("[open-catalogue] present/persist raised:", flush=True)
            traceback.print_exc()
            self._toast("Open catalogue failed (present): {}".format(e),
                        timeout=6)

    def _on_new_catalogue(self, _btn):
        """Prompt for a name + library folder; on confirm, register
        the catalogue in prefs and open it in a new window."""
        dlg = Gtk.Window(transient_for=self, modal=True)
        dlg.set_title("New catalogue")
        dlg.set_default_size(520, 180)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(14)
        box.set_margin_end(14)
        box.set_margin_top(14)
        box.set_margin_bottom(14)

        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                           spacing=8)
        name_row.append(Gtk.Label(label="Name", xalign=1.0,
                                  width_chars=8))
        name_entry = Gtk.Entry()
        name_entry.set_hexpand(True)
        name_entry.set_placeholder_text(
            "e.g. teaching, personal, work")
        name_row.append(name_entry)
        box.append(name_row)

        # Folder row: read-only entry plus a "Choose…" button. Default
        # to a sibling of the current catalogue's root, named after
        # whatever the user types, but updates only on explicit
        # picking — auto-naming the folder from the entry is too
        # magical for v0.
        folder_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                             spacing=8)
        folder_row.append(Gtk.Label(label="Folder", xalign=1.0,
                                    width_chars=8))
        folder_entry = Gtk.Entry()
        folder_entry.set_hexpand(True)
        folder_entry.set_placeholder_text("(pick a folder)")
        folder_row.append(folder_entry)
        pick_btn = Gtk.Button.new_with_label("Choose…")
        folder_row.append(pick_btn)
        box.append(folder_row)

        msg = Gtk.Label(xalign=0.0)
        msg.set_wrap(True)
        box.append(msg)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                          spacing=6)
        btn_row.set_halign(Gtk.Align.END)
        cancel_btn = Gtk.Button.new_with_label("Cancel")
        cancel_btn.connect("clicked", lambda _b: dlg.close())
        create_btn = Gtk.Button.new_with_label("Create")
        create_btn.add_css_class("suggested-action")
        btn_row.append(cancel_btn)
        btn_row.append(create_btn)
        box.append(btn_row)

        def _on_pick(_b):
            fd = Gtk.FileDialog()
            fd.set_title("Pick the catalogue's PDF folder")
            fd.set_initial_folder(
                Gio.File.new_for_path(
                    os.path.dirname(self.library_root)
                    or os.path.expanduser("~")))

            def _picked(d, result):
                try:
                    folder = d.select_folder_finish(result)
                except GLib.Error:
                    return
                if folder is None:
                    return
                p = folder.get_path()
                if p:
                    folder_entry.set_text(p)
            fd.select_folder(dlg, None, _picked)

        pick_btn.connect("clicked", _on_pick)

        def _on_create(_b):
            name = (name_entry.get_text() or "").strip()
            folder = (folder_entry.get_text() or "").strip()
            if not name:
                msg.set_text("Name is required.")
                return
            if not folder:
                msg.set_text("Folder is required.")
                return
            if not os.path.isabs(folder):
                msg.set_text("Folder must be an absolute path.")
                return
            if not prefs.add_catalogue(name, folder):
                msg.set_text(
                    "A catalogue named {!r} already exists.".format(name))
                return
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as e:
                msg.set_text("Couldn't create folder: {}".format(e))
                return
            dlg.close()
            # Open the new catalogue in a fresh window. (Doesn't
            # auto-update the *current* window's hamburger menu —
            # that picks up new catalogues on next open of the
            # menu, since the menu is rebuilt by libadwaita on
            # show. If it doesn't, restart Alexandria.)
            self._on_open_catalogue(name)

        create_btn.connect("clicked", _on_create)
        name_entry.connect("activate", _on_create)
        folder_entry.connect("activate", _on_create)

        dlg.set_child(box)
        dlg.present()

    def _on_remove_catalogue(self, _btn):
        """Prompt for which catalogue to remove. The currently-viewed
        catalogue is excluded — you can't pull the rug out from
        under the window that's removing it. Removal deletes the
        prefs entry and (when the user opts in) the per-catalogue
        SQLite cache directory; the catalogue's PDF folder on
        disk is never touched."""
        removable = [c for c in prefs.get_catalogues()
                     if c["name"] != self.catalogue["name"]]
        if not removable:
            self._toast(
                "No other catalogue to remove — switch to another "
                "catalogue first, then remove this one from there.",
                timeout=6)
            return

        dlg = Gtk.Window(transient_for=self, modal=True)
        dlg.set_title("Remove catalogue")
        dlg.set_default_size(520, 200)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(14)
        box.set_margin_end(14)
        box.set_margin_top(14)
        box.set_margin_bottom(14)

        pick_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                           spacing=8)
        pick_row.append(Gtk.Label(label="Catalogue", xalign=1.0,
                                  width_chars=12))
        sl = Gtk.StringList()
        for c in removable:
            sl.append(c["name"])
        dd = Gtk.DropDown(model=sl)
        dd.set_hexpand(True)
        pick_row.append(dd)
        box.append(pick_row)

        also_dbcache = Gtk.CheckButton(
            label="Also delete the per-catalogue SQLite cache")
        also_dbcache.set_active(True)
        box.append(also_dbcache)

        note = Gtk.Label(xalign=0.0)
        note.set_wrap(True)
        note.set_markup(
            "<small><span alpha='75%'>The catalogue's PDF "
            "folder on disk is never deleted — the PDFs and "
            "sidecars stay put. Only the prefs entry and "
            "(optionally) the regenerable SQLite cache "
            "directory are removed.</span></small>")
        box.append(note)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                          spacing=6)
        btn_row.set_halign(Gtk.Align.END)
        cancel_btn = Gtk.Button.new_with_label("Cancel")
        cancel_btn.connect("clicked", lambda _b: dlg.close())
        remove_btn = Gtk.Button.new_with_label("Remove")
        remove_btn.add_css_class("destructive-action")
        btn_row.append(cancel_btn)
        btn_row.append(remove_btn)
        box.append(btn_row)

        def _on_remove(_b):
            idx = dd.get_selected()
            if idx < 0 or idx >= len(removable):
                return
            name = removable[idx]["name"]
            ok = prefs.remove_catalogue(name)
            if not ok:
                self._toast(
                    "Couldn't remove {!r}.".format(name), timeout=6)
                dlg.close()
                return
            if also_dbcache.get_active():
                cache_dir = os.path.join(
                    os.path.dirname(index.db_path_for_catalogue(name)))
                # Safety: only delete a path under the Alexandria
                # state dir; never touch home or anything outside.
                state_root = os.path.realpath(
                    os.path.join(index.XDG_STATE, "Alexandria"))
                if (cache_dir
                        and os.path.realpath(cache_dir).startswith(
                            state_root + os.sep)
                        and os.path.isdir(cache_dir)):
                    try:
                        shutil.rmtree(cache_dir)
                    except Exception as e:
                        self._toast(
                            "Removed prefs entry; cache delete "
                            "failed: {}".format(e), timeout=6)
                        dlg.close()
                        return
            self._toast(
                "Removed catalogue {!r}.".format(name), timeout=4)
            dlg.close()

        remove_btn.connect("clicked", _on_remove)
        dlg.set_child(box)
        dlg.present()

    def _on_close_request(self, *_args):
        """Window is being closed: checkpoint and close our DB
        connection so the next open of this catalogue starts
        clean. Returning False lets the window destruction
        proceed."""
        conn = getattr(self, "conn", None)
        if conn is not None:
            try:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
                conn.close()
            except Exception as e:
                print("close: conn close failed:", e)
            self.conn = None
        return False

    def _open_shortcuts(self, _btn=None):
        """The keyboard-shortcuts window (hamburger menu, or Ctrl-?)."""
        try:
            shortcuts_help.present(self)
        except Exception as e:
            print("shortcuts window failed:", e)

    def _open_about(self, _btn):
        """Adw.AboutDialog with the standard fields. Icon resolves
        via the icon-theme search path registered in `on_activate`
        (or via the system install when present)."""
        from . import __version__ as _alexandria_version
        dlg = Adw.AboutDialog(
            application_name="Alexandria",
            application_icon="io.github.pemsley.Alexandria",
            version=_alexandria_version,
            developer_name="Paul Emsley",
            copyright="© 2026 Paul Emsley",
            license_type=Gtk.License.GPL_3_0,
            website="https://github.com/pemsley/Alexandria",
            issue_url=("https://github.com/pemsley/Alexandria/"
                       "issues"),
            comments=("A personal library for scientific PDFs. "
                      "\n\n"
                      "Alexandria relies heavily on OpenAlex to provide the associated metadata "
                      "(CrossRef also).\n\n"
                      "The per-PDF <tt>.alexandria</tt> JSON sidecar is the "
                      "source of truth, and the SQLite index is a "
                      "regenerable cache.\n\n"
                      "Each citation sparkline is drawn in a single colour, "
                      "chosen by its peak citations in any one year:\n"
                      "<span foreground=\"#888888\">grey</span> fewer than 10 · "
                      "<span foreground=\"#44aaaa\">cyan</span> 10–19 · "
                      "<span foreground=\"#44aa44\">green</span> 20–39 · "
                      "<span foreground=\"#b8860b\">goldenrod</span> 40+ "
                      "(matching the Citation-Classic stars)."),
        )
        # Acknowledge OpenAlex — the primary metadata source for
        # citations, authorships, funders / awards, abstracts and
        # related works. Plain name in the acknowledgement section
        # because libadwaita's `Name <url>` tokeniser strips the
        # URL but leaves the leading `<` visible (Adw 1.9). The
        # actual clickable link lives on the Details page via
        # add_link, which renders cleanly.
        dlg.add_acknowledgement_section("Data sources", ["OpenAlex"])
        dlg.add_link("OpenAlex", "https://openalex.org")
        dlg.present(self)

    def _on_toggle_terminal(self, _btn):
        """Hamburger 'Toggle terminal' entry. Lazily spawns a $SHELL
        in a Vte.Terminal at the bottom of the window on first call;
        subsequent calls just hide/show the panel. The shell process
        survives the hide so terminal state (history, cwd, any
        running `claude` session) is preserved across toggles."""
        Vte = _try_load_vte()
        if Vte is None:
            self._toast(
                "Terminal unavailable: vte-2.91-gtk4 not installed",
                timeout=4)
            return
        if self._terminal is None:
            self._build_terminal(Vte)
            # First-time positioning: ~60% cards / ~40% terminal.
            try:
                h = self.get_height() or 800
            except Exception:
                h = 800
            self._terminal_paned.set_position(int(h * 0.6))
        visible = not self._terminal_wrapper.get_visible()
        self._terminal_wrapper.set_visible(visible)
        if visible and self._terminal is not None:
            self._terminal.grab_focus()

    def _on_jats_backfill(self, _btn):
        """Hamburger 'Fetch JATS full text…': walk DOI-bearing
        papers and store Europe PMC JATS XML beside each PDF where
        the OA full text exists. Runs on a daemon thread with its
        own connection; progress on the status line."""
        if getattr(self, "_jats_busy", False):
            self.status.set_text("JATS fetch already running")
            return
        self._jats_busy = True
        self.status.set_text("[jats] starting…")

        def progress(done, total):
            GLib.idle_add(self.status.set_text,
                          "[jats] {}/{}…".format(done, total))

        def finish(totals):
            self._jats_busy = False
            msg = ("JATS: {stored} stored, {absent} without full "
                   "text, {skipped} already done".format(**totals))
            if totals["errors"]:
                msg += ", {} errors".format(totals["errors"])
            self.status.set_text(msg)
            self._toast(msg, timeout=5)
            return False

        # Silence the watcher for each file the backfill writes.
        # sidecar.write is atomic and normally invisible, but at
        # backfill write-rates macOS coalesces the replace into
        # DELETED + CREATED on the destination, and a CREATED on a
        # `*.alexandria` path reads as an externally-dropped sidecar
        # — one toast per paper. 60s covers the fetch that follows.
        w = getattr(self, "library_watcher", None)

        def suppress(path):
            if w is None:
                return
            try:
                w.suppress(path, 60)
            except Exception:
                pass

        def work():
            conn = index.connect_existing(self._db_path)
            try:
                totals = jats.backfill(conn, on_progress=progress,
                                       suppress=suppress)
            finally:
                conn.close()
            GLib.idle_add(finish, totals)

        threading.Thread(target=work, daemon=True).start()

    def _apply_terminal_colours(self):
        """Set both ends of the terminal's colour pair for the
        current theme. Setting only the background (as this did
        before) leaves VTE's default light-grey foreground, which
        is unreadable on the light scheme's white."""
        if self._terminal is None:
            return
        fg_hex, bg_hex = theme.terminal_colours(_is_dark_theme(self))
        fg, bg = Gdk.RGBA(), Gdk.RGBA()
        fg.parse(fg_hex)
        bg.parse(bg_hex)
        self._terminal.set_colors(fg, bg, None)

    def _build_terminal(self, Vte):
        """Construct the Vte.Terminal and spawn the user's shell with
        ALEXANDRIA_* env vars set so a `claude` invocation from the
        prompt picks up library config automatically."""
        self._terminal = Vte.Terminal()
        self._terminal.set_vexpand(True)
        self._terminal.set_hexpand(True)
        # Make the terminal a usable size: ~80 cols, ~12 rows. The
        # Paned position governs actual rendered size; this is just
        # the minimum / fallback.
        self._terminal.set_size(80, 12)
        self._apply_terminal_colours()
        # Follow later light/dark switches: the colours are resolved
        # once here, so without this a theme change mid-session
        # leaves the panel in the old scheme until it's rebuilt.
        try:
            Adw.StyleManager.get_default().connect(
                "notify::dark",
                lambda *_a: self._apply_terminal_colours())
        except Exception:
            pass
        # Ctrl-+ / Ctrl-- / Ctrl-0 — zoom convention every terminal
        # emulator uses. Scoped to the terminal widget so the rest
        # of the window's keybindings aren't shadowed.
        zoom = Gtk.ShortcutController()
        zoom.set_scope(Gtk.ShortcutScope.LOCAL)
        for trig, delta in (
            ("<Control>plus",  +0.1),
            ("<Control>equal", +0.1),    # `+` without Shift on US layouts
            ("<Control>minus", -0.1),
        ):
            zoom.add_shortcut(Gtk.Shortcut.new(
                trigger=Gtk.ShortcutTrigger.parse_string(trig),
                action=Gtk.CallbackAction.new(
                    lambda *_a, d=delta: self._terminal_zoom(d))))
        zoom.add_shortcut(Gtk.Shortcut.new(
            trigger=Gtk.ShortcutTrigger.parse_string("<Control>0"),
            action=Gtk.CallbackAction.new(
                lambda *_a: self._terminal_zoom_reset())))
        self._terminal.add_controller(zoom)
        self._terminal_wrapper.append(self._terminal)

        shell = os.environ.get("SHELL") or "/bin/sh"
        env = os.environ.copy()
        env["ALEXANDRIA_LIBRARY_ROOT"] = self.library_root
        env["ALEXANDRIA_DB"] = index.DEFAULT_DB_PATH
        env_list = ["{}={}".format(k, v) for k, v in env.items()]

        # PyGObject's VTE binding for spawn_async expects 10 args:
        # pty_flags, cwd, argv, envv, spawn_flags, child_setup,
        # child_setup_data, timeout, cancellable, callback. The
        # `child_setup_data_destroy` and `user_data` slots from the
        # C signature are absorbed by the binding (not exposed in
        # Python). Empirically verified — the introspection stub
        # and the lazka docs both mis-report this signature.
        def _on_spawned(_term, _pid, err):
            if err is not None:
                print("[terminal] spawn failed:", err.message)
        self._terminal.spawn_async(
            Vte.PtyFlags.DEFAULT,
            self.library_root,        # working directory
            [shell],             # argv
            env_list,            # envv
            GLib.SpawnFlags.DEFAULT,
            None,                # child_setup
            None,                # child_setup_data
            -1,                  # timeout
            None,                # cancellable
            _on_spawned,         # callback
        )

    def _terminal_zoom(self, delta):
        """Bump the terminal's font scale by `delta`, clamped to a
        sane range so accidental key-repeat can't make the text
        unreadably tiny or absurdly huge."""
        if self._terminal is None:
            return True
        new = max(0.5, min(3.0, self._terminal.get_font_scale() + delta))
        self._terminal.set_font_scale(new)
        return True

    def _terminal_zoom_reset(self):
        if self._terminal is None:
            return True
        self._terminal.set_font_scale(1.0)
        return True

    def _on_search(self, entry):
        """Schedule a search, rather than running one per keystroke.

        `search-changed` fires on every letter, and each reload is a
        full index.search plus a rebuild of every card."""
        text = entry.get_text()
        if self._search_forced is not None and text == self._search_forced:
            # Our own set_text, already applied by _set_search_query.
            # GtkSearchEntry delays this signal, so it arrives well
            # after that call returned — and running it again would
            # re-judge a deliberate two-character filter against the
            # typing minimum and silently clear it.
            self._search_forced = None
            return
        self._search_forced = None
        if self._search_timeout is not None:
            GLib.source_remove(self._search_timeout)
        self._search_timeout = GLib.timeout_add(
            reload_policy.SEARCH_DEBOUNCE_MS, self._search_timer_fired)

    def _search_timer_fired(self):
        self._search_timeout = None
        self._run_search(self.search.get_text())
        return False

    def _run_search(self, text, min_chars=reload_policy.SEARCH_MIN_CHARS):
        query = reload_policy.search_query(text, min_chars=min_chars)
        # GTK's SearchEntry has debouncing of its own, so the timer
        # can fire twice for one word and ask for the same query
        # again. Rebuilding every card to reach the list already on
        # screen is pure waste.
        if query == self._search_applied:
            return
        self._search_applied = query
        self._reload(query)

    def _set_search_query(self, query):
        """Put `query` in the search box and apply it at once.

        Used by the filter chips and the "show me this DOI" paths: a
        programmatic set is a deliberate search, so it should neither
        wait for the typing debounce nor be discarded for being two
        characters long."""
        query = query or ""
        self._search_forced = query
        if self._search_timeout is not None:
            GLib.source_remove(self._search_timeout)
            self._search_timeout = None
        self.search.set_text(query)
        self._run_search(query, min_chars=1)

    def _install_actions(self):
        """Wire window-scoped Gio actions for menu items. Each action
        delegates to the existing button-style handler (which takes a
        button arg we ignore)."""
        for name, handler in (
            ("import-files",  self._on_import_files),
            ("import-folder", self._on_import_folder),
            ("import-bibtex", self._on_import_bibtex),
            ("import-bibtex-clipboard",
             self._on_import_bibtex_clipboard),
            ("import-doi",    self._on_import_doi),
            ("export-bibtex", self._on_export_bibtex),
            ("export-ris",    self._on_export_ris),
            ("export-csl-json", self._on_export_csl_json),
            ("discover",      self._open_discover),
            ("subscriptions", self._open_subscriptions),
            ("authors",       self._open_authors),
            ("preferences",   self._open_preferences),
            ("open-pdf-no-import", self._on_open_pdf_no_import),
            ("toggle-terminal", self._on_toggle_terminal),
            ("jats-backfill", self._on_jats_backfill),
            ("shortcuts",     self._open_shortcuts),
            ("show-log",      self._open_log),
            ("about",         self._open_about),
            ("new-catalogue", self._on_new_catalogue),
            ("remove-catalogue", self._on_remove_catalogue),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect(
                "activate",
                lambda a, p, h=handler: h(None))
            self.add_action(action)

        # `open-catalogue` takes a string parameter (the catalogue
        # name) — Gio.SimpleAction needs an explicit parameter
        # type, so it lives outside the parameterless loop above.
        open_cat_action = Gio.SimpleAction.new(
            "open-catalogue", GLib.VariantType.new("s"))

        def _open_cat_activate(_action, param):
            print("[open-catalogue] action activated, param={!r}".format(
                param.get_string() if param is not None else None),
                flush=True)
            self._on_open_catalogue(param.get_string())

        open_cat_action.connect("activate", _open_cat_activate)
        self.add_action(open_cat_action)

    # --- Open without importing (confidential manuscripts) --------------

    def _on_open_pdf_no_import(self, _btn):
        dlg = Gtk.FileDialog()
        dlg.set_title("Open PDF without importing")
        f = Gtk.FileFilter()
        f.set_name("PDF files")
        f.add_pattern("*.pdf")
        f.add_pattern("*.PDF")
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(f)
        dlg.set_filters(store)
        dlg.set_default_filter(f)
        dlg.open(self, None, self._on_open_pdf_no_import_chosen)

    def _on_open_pdf_no_import_chosen(self, dlg, result):
        try:
            gfile = dlg.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path() if gfile else None
        if path:
            self._open_pdf_without_importing(path)

    def _open_pdf_without_importing(self, path):
        viewer.open_viewer(self, path, None)

    # --- Import (file dialog + background thread) -----------------------

    def _on_import_files(self, _btn):
        if self._import_busy:
            self.status.set_text("Import already running")
            return
        dlg = Gtk.FileDialog()
        dlg.set_title("Import PDF files")
        f = Gtk.FileFilter()
        f.set_name("PDF files")
        f.add_pattern("*.pdf")
        f.add_pattern("*.PDF")
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(f)
        dlg.set_filters(store)
        dlg.set_default_filter(f)
        dlg.open_multiple(self, None, self._on_files_chosen)

    def _on_files_chosen(self, dlg, result):
        try:
            files = dlg.open_multiple_finish(result)
        except GLib.Error:
            return
        paths = [f.get_path() for f in files if f and f.get_path()]
        paths = [p for p in paths if p.lower().endswith(".pdf")]
        if not paths:
            self.status.set_text("No PDFs selected")
            return
        self._start_import_paths(paths)

    def _on_import_folder(self, _btn):
        if self._import_busy:
            self.status.set_text("Import already running")
            return
        dlg = Gtk.FileDialog()
        dlg.set_title("Import folder of PDFs")
        dlg.select_folder(self, None, self._on_folder_chosen)

    def _on_folder_chosen(self, dlg, result):
        try:
            folder = dlg.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is None:
            return
        path = folder.get_path()
        if not path:
            return
        self._start_import_tree(path)

    # --- DOI import ---------------------------------------------------

    def _on_import_doi(self, _btn):
        doi_import_dialog.open_doi_import(self)

    # --- BibTeX import ------------------------------------------------

    def _on_import_bibtex(self, _btn):
        if self._import_busy:
            self.status.set_text("Import already running")
            return
        dlg = Gtk.FileDialog()
        dlg.set_title("Import a .bib file")
        bib_filter = Gtk.FileFilter()
        bib_filter.set_name("BibTeX (*.bib)")
        bib_filter.add_pattern("*.bib")
        bib_filter.add_pattern("*.bibtex")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(bib_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")
        filters.append(all_filter)
        dlg.set_filters(filters)
        dlg.set_default_filter(bib_filter)
        dlg.open(self, None, self._on_bib_chosen)

    def _on_bib_chosen(self, dlg, result):
        try:
            f = dlg.open_finish(result)
        except GLib.Error:
            return
        if f is None:
            return
        path = f.get_path()
        if not path:
            return
        self._start_import_bib(path)

    # --- BibTeX import from the clipboard -----------------------------

    def _on_import_bibtex_clipboard(self, _btn):
        """Import whatever BibTeX is on the clipboard. No dialog: the
        user has already chosen the entries by copying them, and a
        file chooser in the middle would be asking a question they
        just answered. Publishers' "cite this" buttons and Google
        Scholar both hand over BibTeX this way."""
        if self._import_busy:
            self.status.set_text("Import already running")
            return
        # Claim the import *before* the asynchronous read, not in the
        # callback. The other import routes open a modal file chooser,
        # which blocks a second activation on its own; this one shows
        # no dialog, so between the check above and the callback below
        # the menu item is live and a second activation would pass the
        # same guard and start a parallel import — two worker threads
        # on the shared connection, which is what `connect_existing`
        # exists to avoid.
        self._import_busy = True
        self.get_clipboard().read_text_async(
            None, self._on_clipboard_bibtex_read)

    def _on_clipboard_bibtex_read(self, clipboard, result):
        # Every path out of here that does not reach
        # `_start_import_bib_text` has to hand the claim back, or a
        # clipboard holding something else would wedge importing for
        # the rest of the session. `_start_import_bib_text` sets the
        # flag again itself, which is why the success path can leave
        # it alone.
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error as e:
            self._import_busy = False
            self._toast("Couldn't read the clipboard: {}".format(e.message))
            return
        if not bibtex_import.looks_like_bibtex(text):
            # Distinguish "nothing was copied" from "what was copied
            # isn't BibTeX": the fix is different in each case. GTK
            # hands back None for an empty clipboard and for one
            # holding something that isn't text at all — both are the
            # first case from here.
            self._import_busy = False
            self._toast("No BibTeX on the clipboard"
                        if (text or "").strip()
                        else "Nothing on the clipboard to import")
            return
        self._start_import_bib_text(text)

    def _start_import_bib(self, bib_path):
        self._show_progress(
            "Reading {}...".format(os.path.basename(bib_path)), 0.0)
        self._import_busy = True
        threading.Thread(target=self._do_import_bib,
                         args=(bib_path,), daemon=True).start()

    def _start_import_bib_text(self, text):
        self._show_progress("Reading the clipboard...", 0.0)
        self._import_busy = True
        threading.Thread(target=self._do_import_bib_text,
                         args=(text,), daemon=True).start()

    def _bib_import_progress(self):
        """The `on_progress` callback both BibTeX import paths use —
        it marshals back onto the GTK thread."""
        def progress(i, n, key, status):
            frac = (i / n) if n else 0.0
            label = "{}/{}  {}  ({})".format(i, n, key or "?", status)
            GLib.idle_add(self._show_progress, label, frac)
        return progress

    def _do_import_bib(self, bib_path):
        try:
            counts = bibtex_import.import_bib(
                self.conn, bib_path, self.library_root,
                on_progress=self._bib_import_progress())
        except Exception as e:
            print("BibTeX import failed:", e)
            counts = None
        GLib.idle_add(self._do_import_bib_done, counts)

    def _do_import_bib_text(self, text):
        try:
            counts = bibtex_import.import_bib_text(
                self.conn, text, self.library_root,
                on_progress=self._bib_import_progress())
        except Exception as e:
            print("BibTeX clipboard import failed:", e)
            counts = None
        GLib.idle_add(self._do_import_bib_done, counts)

    def _do_import_bib_done(self, counts):
        self._import_busy = False
        self._hide_progress()
        if counts is None:
            self._toast("BibTeX import failed (see terminal)", timeout=6)
        elif not any(counts[k] for k in
                     ("imported", "ghost", "duplicate", "error")):
            # Four zeroes read as a successful import of nothing.
            # Say what actually happened instead.
            self._toast("No BibTeX entries found", timeout=5)
        else:
            msg = "BibTeX: {} imported, {} ghost, {} duplicate, {} errors".format(
                counts["imported"], counts["ghost"],
                counts["duplicate"], counts["error"])
            renamed = counts.get("renamed") or []
            if renamed:
                # Not a toast. A citation key is what the user types
                # in a manuscript, so a rename is something to
                # acknowledge, not something to notice in passing.
                self._report_renamed_keys(renamed)
            n_new = counts["imported"] + counts["ghost"]
            if n_new:
                self._set_status_with_show(msg)
            else:
                self.status.set_text(msg)
        self._reload(self.search.get_text() or None)
        return False

    # --- BibTeX export ------------------------------------------------

    def _on_export_bibtex(self, _btn):
        dlg = Gtk.FileDialog()
        dlg.set_title("Export BibTeX")
        dlg.set_initial_name("alexandria-export.bib")
        bib_filter = Gtk.FileFilter()
        bib_filter.set_name("BibTeX (*.bib)")
        bib_filter.add_pattern("*.bib")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(bib_filter)
        dlg.set_filters(filters)
        dlg.set_default_filter(bib_filter)
        dlg.save(self, None, self._on_bib_save_chosen)

    def _on_bib_save_chosen(self, dlg, result):
        try:
            f = dlg.save_finish(result)
        except GLib.Error:
            return
        if f is None:
            return
        path = f.get_path()
        if not path:
            return
        if not path.lower().endswith(".bib"):
            path += ".bib"

        # Export *the currently visible rows* — search text + mark
        # filter applied. That makes "filtered export" the natural
        # default; users who want everything just clear filters first.
        query = self.search.get_text() or None
        mark_filter = self._MARK_FILTER_VALUES[
            self.mark_filter_dd.get_selected()]
        sort_key, sort_direction = self._current_sort()
        rows = index.search(self.conn, query, mark_filter=mark_filter,
                            sort_key=sort_key, sort_direction=sort_direction)

        try:
            written, skipped = bibtex_export.export_rows_to_file(rows, path)
        except Exception as e:
            print("BibTeX export failed:", e)
            self._toast("Export failed: {}".format(e), timeout=6)
            return

        msg = "Exported {} entries to {}".format(
            written, os.path.basename(path))
        if skipped:
            msg += " ({} skipped — sidecar missing)".format(skipped)
        self._toast(msg)

    # --- Live BibTeX export ---------------------------------------------
    #
    # The `.bib` the user's LaTeX document cites, kept in step with
    # the library so they never have to remember to re-export. See
    # `bibtex_live` for what gets written and why it is a rewrite
    # rather than an append.

    def _bib_live_tick(self):
        """Has the library settled somewhere new since the last live
        export? Rewrite if so. Scheduled every 2 s from the
        constructor; returns True to stay scheduled.

        Settled, not merely changed. A render reads every sidecar in
        the library (`bibtex_export.rows_to_text`), so firing on each
        change during a bulk import would mean one full-library render
        every two seconds for the length of the import, each competing
        with the import threads for the GIL and the SQLite lock —
        which is what `reload_policy` exists to prevent, and it
        measured a 4.7 s freeze with only 33 papers in the library. It
        would also defeat the point of the mtime guard in
        `bibtex_live.sync`: mid-import the text genuinely differs each
        time, so every render writes, and `latexmk -pvc` rebuilds
        continuously until the import ends.

        So two brakes, both inside the tick rather than hooked into
        the import paths: skip while an import is running, and
        otherwise require the serial to have held still for a whole
        tick. Nothing has to be remembered by the next import route
        somebody adds — which is the argument for the serial in the
        first place. `_import_busy` is cleared in two places
        (`_end_progress` and `_do_import_bib_done`), and hooking
        either one would have missed the other."""
        serial = index.CHANGE_SERIAL
        if not bibtex_live.get_path():
            # Off. Keep the serial current so that turning it on
            # doesn't look like "everything changed" — Preferences
            # asks for the first write explicitly.
            self._bib_live_serial = serial
            self._bib_live_seen = serial
            return True
        if self._bib_live_busy:
            # A big library takes a moment to render; let it finish.
            # Whatever changed meanwhile moves the serial again and
            # is picked up on a later tick.
            return True
        if getattr(self, "_import_busy", False):
            # Mid-import. Follow the serial without acting on it, so
            # that the first quiet tick afterwards writes once.
            self._bib_live_seen = serial
            return True
        if serial != getattr(self, "_bib_live_seen", serial):
            # Still moving — a multi-file drop, or an import that does
            # not go through the progress bar. Let it stop first and
            # write the result once.
            self._bib_live_seen = serial
            return True
        self._bib_live_seen = serial
        if serial == self._bib_live_serial:
            return True
        self._bib_live_serial = serial
        self._start_bib_live_sync()
        return True

    def _bib_live_start_timer(self):
        """Begin polling for library changes, if not already.

        The timer exists only while the feature is on: an application
        that nobody has pointed at a `.bib` should not wake up every
        two seconds for the life of the window to find out that it
        still has nothing to do."""
        if getattr(self, "_bib_live_timer_id", None):
            return
        self._bib_live_serial = index.CHANGE_SERIAL
        self._bib_live_seen = index.CHANGE_SERIAL
        self._bib_live_timer_id = GLib.timeout_add_seconds(
            2, self._bib_live_tick)

    def _bib_live_stop_timer(self):
        if getattr(self, "_bib_live_timer_id", None):
            try:
                GLib.source_remove(self._bib_live_timer_id)
            except Exception:
                pass
            self._bib_live_timer_id = None

    def _start_bib_live_sync(self, allow_foreign=False):
        """Render and write the live `.bib` on a worker thread. Reads
        every sidecar in the library, so not on the GTK thread.

        `allow_foreign` carries the yes the Preferences dialog has
        just taken to overwriting a hand-written file; see
        `bibtex_live.sync`."""
        self._bib_live_busy = True
        threading.Thread(target=self._do_bib_live_sync,
                         args=(allow_foreign,),
                         daemon=True).start()

    def _do_bib_live_sync(self, allow_foreign=False):
        # Own connection: sqlite3 objects belong to the thread that
        # made them, same as the refreshers above.
        conn = None
        try:
            conn = index.connect_existing(self._db_path)
            result = bibtex_live.sync(conn, allow_foreign=allow_foreign)
        except bibtex_live.Foreign as e:
            # Not a failure: a decision deferred to the user. Its
            # message is written to be read, so it is passed through
            # whole rather than wrapped in "failed".
            GLib.idle_add(self._on_bib_live_refused, str(e))
        except Exception as e:
            GLib.idle_add(self._on_bib_live_failed,
                          "{}{}".format(e, _sqlite_err_info(e)))
        else:
            GLib.idle_add(self._on_bib_live_done, result)
        finally:
            if conn is not None:
                conn.close()

    def _on_bib_live_done(self, result):
        self._bib_live_busy = False
        self._bib_live_last_error = None
        if result and result[3]:
            path, written, skipped, _changed = result
            _wlog("bibtex-live", "wrote {} entries to {}{}".format(
                written, path,
                " ({} skipped — sidecar missing)".format(skipped)
                if skipped else ""))
        return False

    def _on_bib_live_refused(self, message):
        self._bib_live_busy = False
        _wlog("bibtex-live", "refused: " + message)
        # Deduped the same way a failure is: every library change
        # will reach this again until the user re-adopts the file or
        # turns the feature off.
        if message != self._bib_live_last_error:
            self._bib_live_last_error = message
            self._toast(message, timeout=8)
        return False

    def _on_bib_live_failed(self, message):
        self._bib_live_busy = False
        _wlog("bibtex-live", "failed: " + message)
        # A path that has gone away — an unmounted share, a deleted
        # project folder — fails on every tick. Say it once per
        # distinct message rather than every two seconds.
        if message != self._bib_live_last_error:
            self._bib_live_last_error = message
            self._toast("Live BibTeX export failed: " + message,
                        timeout=6)
        return False

    # --- Export RIS (mirror of BibTeX export) ---------------------------

    def _on_export_ris(self, _btn):
        dlg = Gtk.FileDialog()
        dlg.set_title("Export RIS")
        dlg.set_initial_name("alexandria-export.ris")
        ris_filter = Gtk.FileFilter()
        ris_filter.set_name("RIS (*.ris)")
        ris_filter.add_pattern("*.ris")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(ris_filter)
        dlg.set_filters(filters)
        dlg.set_default_filter(ris_filter)
        dlg.save(self, None, self._on_ris_save_chosen)

    def _on_ris_save_chosen(self, dlg, result):
        try:
            f = dlg.save_finish(result)
        except GLib.Error:
            return
        if f is None:
            return
        path = f.get_path()
        if not path:
            return
        if not path.lower().endswith(".ris"):
            path += ".ris"

        # Same as BibTeX: export the *currently visible rows* — the
        # user's search + mark + sort filters are honoured.
        query = self.search.get_text() or None
        mark_filter = self._MARK_FILTER_VALUES[
            self.mark_filter_dd.get_selected()]
        sort_key, sort_direction = self._current_sort()
        rows = index.search(self.conn, query, mark_filter=mark_filter,
                            sort_key=sort_key, sort_direction=sort_direction)

        try:
            written, skipped = ris_export.export_rows_to_file(rows, path)
        except Exception as e:
            print("RIS export failed:", e)
            self._toast("Export failed: {}".format(e), timeout=6)
            return

        msg = "Exported {} entries to {}".format(
            written, os.path.basename(path))
        if skipped:
            msg += " ({} skipped — sidecar missing)".format(skipped)
        self._toast(msg)

    # --- Export CSL JSON (mirror of BibTeX/RIS exports) -----------------

    def _on_export_csl_json(self, _btn):
        dlg = Gtk.FileDialog()
        dlg.set_title("Export CSL JSON")
        dlg.set_initial_name("alexandria-export.json")
        csl_filter = Gtk.FileFilter()
        csl_filter.set_name("CSL JSON (*.json)")
        csl_filter.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(csl_filter)
        dlg.set_filters(filters)
        dlg.set_default_filter(csl_filter)
        dlg.save(self, None, self._on_csl_save_chosen)

    def _on_csl_save_chosen(self, dlg, result):
        try:
            f = dlg.save_finish(result)
        except GLib.Error:
            return
        if f is None:
            return
        path = f.get_path()
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"

        query = self.search.get_text() or None
        mark_filter = self._MARK_FILTER_VALUES[
            self.mark_filter_dd.get_selected()]
        sort_key, sort_direction = self._current_sort()
        rows = index.search(self.conn, query, mark_filter=mark_filter,
                            sort_key=sort_key, sort_direction=sort_direction)

        try:
            written, skipped = csl_export.export_rows_to_file(rows, path)
        except Exception as e:
            print("CSL JSON export failed:", e)
            self._toast("Export failed: {}".format(e), timeout=6)
            return

        msg = "Exported {} entries to {}".format(
            written, os.path.basename(path))
        if skipped:
            msg += " ({} skipped — sidecar missing)".format(skipped)
        self._toast(msg)

    def _start_import_paths(self, paths):
        self._show_progress("Importing {} file(s)...".format(len(paths)), 0.0)
        self._import_busy = True
        threading.Thread(target=self._do_import_paths,
                         args=(paths,), daemon=True).start()

    def _start_import_tree(self, root):
        self._show_progress("Scanning {}...".format(root), 0.0)
        self._import_busy = True
        threading.Thread(target=self._do_import_tree,
                         args=(root,), daemon=True).start()

    def _do_import_paths(self, paths):
        self._run_import(paths)

    def _do_import_tree(self, root):
        try:
            paths = list(importer.find_pdfs(root))
        except Exception as e:
            GLib.idle_add(self._end_progress, "Scan failed: {}".format(e))
            return
        if not paths:
            GLib.idle_add(self._end_progress, "No PDFs under " + root)
            return
        self._run_import(paths)

    def _run_import(self, paths):
        # Stage each picked PDF into the library root before indexing.
        # This makes Import a *copy* operation: the user's source file
        # stays untouched and the sidecar JSON / thumbnail are written
        # alongside the in-library copy. Required inside Flatpak (the
        # FileChooser portal hands us a transient bind-mount that
        # disappears once the app stops referencing it) and a
        # quality-of-life win outside it (no scattered .alexandria
        # files on the user's Desktop / Downloads).
        library_root = prefs.get_library_root()
        n = len(paths)
        # This runs on a worker thread, so it needs its own SQLite
        # connection. Python's sqlite3 serialises every statement on
        # a Connection with an internal lock, so sharing self.conn
        # with the main thread means each blocks the other: measured
        # 2026-08-30 importing 184 PDFs, the GUI froze for minutes at
        # a time while the import made no progress either. Same
        # reason the PDB indexer and the watcher open their own — see
        # index.connect_existing.
        conn = index.connect_existing(self._db_path)
        try:
            self._run_import_with_conn(conn, paths, library_root, n)
        finally:
            conn.close()

    def _run_import_with_conn(self, conn, paths, library_root, n):
        for i, p in enumerate(paths, 1):
            try:
                staged, stage_status = importer.stage_into_library(
                    p, library_root, conn=conn)
            except Exception as e:
                print("stage failed for {}: {}".format(p, e))
                GLib.idle_add(self._update_progress, i, n, p, None, "error")
                continue
            if stage_status == "duplicate":
                # SHA hit against an already-indexed file. Skip the
                # full import; just report what we matched against so
                # the progress line says "DUP of <existing.pdf>".
                try:
                    rec = sidecar.read(sidecar.sidecar_path_for(staged))
                except Exception:
                    rec = {"pdf_path": staged}
                rec.setdefault("pdf_path", staged)
                GLib.idle_add(self._update_progress, i, n, p, rec, "duplicate")
                continue
            try:
                rec, status = importer.import_pdf(conn, staged)
            except Exception as e:
                print("import failed for {}: {}".format(staged, e))
                rec, status = None, "error"
            GLib.idle_add(self._update_progress, i, n, p, rec, status)
        GLib.idle_add(self._end_progress, None)

    def _show_progress(self, text, fraction):
        self.progress_label.set_text(text)
        self.progress_bar.set_fraction(fraction)
        self.progress_box.set_visible(True)

    def _update_progress(self, i, n, path, rec, status):
        bits = []
        if status == "duplicate":
            bits.append("DUP")
        elif status == "error":
            bits.append("ERR")
        elif status == "existing":
            bits.append("=")
        bits.append("[{}/{}]".format(i, n))
        bits.append(os.path.basename(path))
        if rec and status != "duplicate":
            a = rec.get("authors") or []
            if a:
                if len(a) > 2:
                    bits.append("- " + ", ".join(a[:2]) + " et al.")
                else:
                    bits.append("- " + ", ".join(a))
            if rec.get("year"):
                bits.append("({})".format(rec["year"]))
        elif status == "duplicate" and rec:
            bits.append("of " + os.path.basename(rec.get("pdf_path") or ""))
        self.progress_label.set_text(" ".join(bits))
        self.progress_bar.set_fraction(i / n if n else 1.0)
        return False

    def _report_renamed_keys(self, renamed):
        """Tell the user which citation keys had to change, and make
        them dismiss it.

        A .bib that uses one key twice is not an error — both entries
        are real papers — but only one can keep the key. Renaming
        silently would leave a \\cite in a manuscript pointing at the
        wrong paper, or at nothing, with no way to find out.

        No warning icon, deliberately: GTK4 dropped message-type
        icons from its dialogs (GTK3's MessageDialog had them,
        Gtk.AlertDialog and Adw.AlertDialog have no icon property at
        all), because the heading is meant to carry the weight. So
        the heading names the consequence — a citation now pointing
        somewhere else — rather than the event.
        """
        lines = "\n".join(
            "\t<tt>{}</tt>  \u2192  <tt>{}</tt>".format(
                GLib.markup_escape_text(a), GLib.markup_escape_text(b))
            for a, b in renamed[:12])
        more = ("\n\t\u2026 and {} more".format(len(renamed) - 12)
                if len(renamed) > 12 else "")
        n = len(renamed)
        dlg = Adw.AlertDialog()
        dlg.set_heading(
            "A citation in your manuscript may now point elsewhere"
            if n == 1 else
            "{} citations in your manuscript may now point "
            "elsewhere".format(n))
        dlg.set_body_use_markup(True)
        dlg.set_body(
            "The file used {} twice, so both papers were kept but the "
            "later one needed a new key:\n\n{}{}\n\n"
            "Any <tt>\\cite</tt> using the old key now resolves to the "
            "<i>other</i> paper. The new key is stored with the "
            "paper and shown in Edit metadata.".format(
                "a citation key" if n == 1 else "some citation keys",
                lines, more))
        dlg.add_response("ok", "I understand")
        dlg.set_default_response("ok")
        dlg.set_close_response("ok")
        dlg.present(self)

    def _hide_progress(self):
        """Take the progress bar down without touching anything else.

        `_end_progress` is the usual way to finish, but the BibTeX
        import does its own reload and status message, so it wants
        only this — calling `_end_progress` there would rebuild the
        card list twice."""
        self.progress_box.set_visible(False)

    def _end_progress(self, msg):
        self._import_busy = False
        self._hide_progress()
        self._reload(self.search.get_text() or None)
        if msg:
            self.status.set_text(msg)
        return False

    # --- Delete / Rename ------------------------------------------------

    def _confirm_delete(self, row):
        is_ghost = sidecar.is_ghost_path(row["pdf_path"])
        dlg = Gtk.AlertDialog()
        dlg.set_modal(True)
        if is_ghost:
            dlg.set_message("Delete this BibTeX-only entry?")
            dlg.set_detail(
                "This will remove the metadata sidecar and the index "
                "row for «{}». No PDF on disk will be touched.".format(
                    row["title"] or row["pdf_path"]))
        else:
            dlg.set_message("Delete this PDF from the library?")
            dlg.set_detail(
                "This will remove:\n  {}\n  + sidecar + thumbnail".format(
                    row["pdf_path"]))
        dlg.set_buttons(["Cancel", "Delete"])
        dlg.set_default_button(0)
        dlg.set_cancel_button(0)
        dlg.choose(self, None, lambda d, r: self._on_delete_response(d, r, row))

    def _on_delete_response(self, dlg, result, row):
        try:
            choice = dlg.choose_finish(result)
        except GLib.Error:
            return
        if choice != 1:
            return
        try:
            importer.delete_pdf(self.conn, row["pdf_path"])
        except Exception as e:
            print("delete failed:", e)
            self._toast("Delete failed: {}".format(e), timeout=6)
            return
        self._toast("Deleted: " + os.path.basename(row["pdf_path"]))
        self._reload(self.search.get_text() or None)

    def _on_regen_entry(self, row, btn):
        """Re-run importer.refresh_pdf on this paper: re-extract from
        the PDF, re-fetch CrossRef + OpenAlex, and re-run PDB-mention
        indexing (via the existing wiring in refresh_pdf). Tags,
        notes, citations and other curated fields are preserved by
        refresh_pdf's merge."""
        pdf_path = row["pdf_path"]
        if sidecar.is_ghost_path(pdf_path):
            return
        btn.set_sensitive(False)
        self.status.set_text("Regenerating {}…".format(
            os.path.basename(pdf_path)))
        threading.Thread(target=self._do_regen_entry,
                         args=(pdf_path, btn),
                         daemon=True).start()

    def _do_regen_entry(self, pdf_path, btn):
        try:
            _rec, status = importer.refresh_pdf(self.conn, pdf_path)
            err = None
        except Exception as e:
            status, err = "error", str(e)

        def _done():
            btn.set_sensitive(True)
            if err:
                self._toast("Regenerate failed: {}".format(err))
            else:
                self._toast("Regenerated ({})".format(status))
                self._reload(self.search.get_text() or None)
            return False
        GLib.idle_add(_done)

    def _open_rename_dialog(self, row):
        old_path = row["pdf_path"]
        win = Gtk.Window(transient_for=self, modal=True)
        win.set_title("Rename PDF")
        win.set_default_size(520, 120)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(12)
        box.set_margin_bottom(12)

        lbl = Gtk.Label(label="New filename (in same folder):")
        lbl.set_halign(Gtk.Align.START)
        box.append(lbl)

        entry = Gtk.Entry()
        entry.set_text(os.path.basename(old_path))
        entry.set_hexpand(True)
        box.append(entry)

        msg = Gtk.Label()
        msg.set_halign(Gtk.Align.START)
        box.append(msg)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btns.set_halign(Gtk.Align.END)
        cancel = Gtk.Button(label="Cancel")
        rename_b = Gtk.Button(label="Rename")
        rename_b.add_css_class("suggested-action")
        btns.append(cancel)
        btns.append(rename_b)
        box.append(btns)

        def do_rename(_b):
            new_basename = entry.get_text().strip()
            if not new_basename:
                msg.set_markup("<small>Name cannot be empty.</small>")
                return
            if not new_basename.lower().endswith(".pdf"):
                new_basename += ".pdf"
            new_path = os.path.join(os.path.dirname(old_path), new_basename)
            if new_path == old_path:
                win.close()
                return
            if os.path.exists(new_path):
                msg.set_markup("<small>A file with that name already exists.</small>")
                return
            try:
                importer.rename_pdf(self.conn, old_path, new_path)
            except Exception as e:
                msg.set_markup("<small>Rename failed: {}</small>".format(
                    GLib.markup_escape_text(str(e))))
                return
            win.close()
            self._toast("Renamed to " + new_basename)
            self._reload(self.search.get_text() or None)

        cancel.connect("clicked", lambda _b: win.close())
        rename_b.connect("clicked", do_rename)
        entry.connect("activate", do_rename)

        win.set_child(box)
        win.present()

    # --- Background citation refresh ------------------------------------

    def _citation_refresher(self, max_age_days=30, pause_seconds=3.0):
        """Slowly refresh citation counts that are missing or older than
        max_age_days. Runs once per browser session (a daemon thread).
        On a successful fetch, citations_fetched is bumped to today.
        On failure, the date is left unchanged so we'll retry next
        session, but we record the path in a per-session set so we
        don't pummel a failing endpoint within one run.

        Owns its own sqlite3 connection — see `_pdb_mentions_backfill`
        for why."""
        if self._cit_stop.wait(2.0):
            return
        conn = index.connect_existing(self._db_path)
        try:
            self._citation_refresher_loop(conn, max_age_days, pause_seconds)
        finally:
            conn.close()

    def _citation_refresher_loop(self, conn, max_age_days, pause_seconds):
        rows = index.stale_citation_rows(conn, max_age_days=max_age_days)
        if not rows:
            return
        for row in rows:
            if self._cit_stop.is_set():
                return
            # If OpenAlex tripped its session breaker (daily quota
            # exhausted, or a key it would not accept), bail — the rest
            # of this run would just log one failure per row. The
            # refresher is the library-wide walk, so it is also the
            # right place to notice an auth failure and say so once.
            if metrics.openalex_paused_until() > 0:
                _wlog("citations", "OpenAlex paused ({}), stopping "
                      "refresher".format(metrics.openalex_blocked_reason()
                                         or "reason unknown"))
                if metrics.openalex_auth_failed():
                    GLib.idle_add(self._warn_openalex_auth)
                return
            if row["pdf_path"] in self._cit_failed_session:
                continue
            doi = row.get("doi")
            if not doi:
                continue
            if not _row_is_backed(row):
                continue
            (n, src, kw, abstract, authorships, cby,
             oa_title, oa_year, is_oa, oa_status,
             funders, grants) = metrics.fetch_metrics(doi)
            if n is None:
                self._cit_failed_session.add(row["pdf_path"])
            else:
                today = metrics.today_iso()
                try:
                    rec = sidecar.read(row["sidecar_path"])
                    conflict = importer.conflict_from_refresh(
                        rec, oa_title, oa_year,
                        pdf_path=row["pdf_path"])
                    if conflict is not None:
                        # Record it, do not merely log it. The card's
                        # "Check metadata" chip has rendered this
                        # field since the DOI-first work; nothing but
                        # the importer ever wrote it, so a paper with
                        # wrong metadata looked exactly like a
                        # correct one.
                        _wlog("citations",
                              "OpenAlex record for {} disagrees with "
                              "the stored metadata — flagged"
                              .format(doi))
                        if rec.get("metadata_conflict") != conflict:
                            rec["metadata_conflict"] = conflict
                            try:
                                sidecar.write(row["sidecar_path"], rec)
                            except Exception as e:
                                _wlog("citations",
                                      "could not flag {}: {}".format(
                                          doi, e))
                        continue
                    if not importer._openalex_record_matches(
                            rec.get("title"), rec.get("year"),
                            oa_title, oa_year):
                        continue
                    rec["citations"] = n
                    rec["citations_source"] = src
                    rec["citations_fetched"] = today
                    if kw:
                        rec["auto_keywords"] = kw
                    if abstract:
                        rec["abstract"] = abstract
                    if authorships:
                        rec["authorships"] = authorships
                        oa_names = metrics.oa_author_names(
                            authorships, rec.get("authors"))
                        if oa_names:
                            rec["authors"] = oa_names
                    if cby:
                        rec["citations_by_year"] = cby
                    if is_oa is not None:
                        rec["is_oa"] = is_oa
                    if oa_status:
                        rec["oa_status"] = oa_status
                    if funders:
                        rec["funders"] = funders
                    if grants:
                        rec["grants"] = grants
                    # One-shot CrossRef-extras fetch (license +
                    # crossmark). Cheap — one polite-pool call —
                    # and piggybacks on the citation-refresh visit
                    # so a paper grows its chips the first time
                    # this refresher reaches it. Skip when both
                    # are already cached. License rarely changes;
                    # crossmark *can* (a retraction issued later
                    # is exactly the case we want to catch), but
                    # the dedicated backfill loop revisits stale
                    # rows on demand via the refresh affordance.
                    if not (rec.get("license") and rec.get("crossmark")):
                        try:
                            extras = metrics.fetch_crossref_extras(doi)
                            if extras:
                                if extras.get("license") and not rec.get("license"):
                                    rec["license"] = extras["license"]
                                if extras.get("crossmark"):
                                    rec["crossmark"] = extras["crossmark"]
                        except Exception as e:
                            _wlog("citations",
                                  "CrossRef-extras fetch failed for {}: {}"
                                  .format(doi, e))
                    sidecar.write(row["sidecar_path"], rec)
                    # Push the updated record into the index too so the
                    # next reload picks up the new keywords.
                    th = row.get("thumb_path")
                    mtime = os.path.getmtime(row["sidecar_path"])
                    index.upsert(conn, row["pdf_path"],
                                 row["sidecar_path"], th, rec, mtime)
                except Exception as e:
                    _wlog("citations",
                          "sidecar write failed for {}: {}{}".format(
                              row.get("pdf_path"), e, _sqlite_err_info(e)))
                    index.update_citations(conn, row["pdf_path"],
                                           n, src, today)
                GLib.idle_add(self._refresh_visible_row,
                              row["pdf_path"], n)
            if self._cit_stop.wait(pause_seconds):
                return

    def _refresh_visible_row(self, pdf_path, count):
        # Rebuilds the whole list (a single-card update is the real
        # answer, see BACKLOG). Route it through the policy: the
        # citation refresher calls this once per refreshed row, and
        # during a bulk import those rebuilds pile onto the import
        # threads until the window stops responding entirely.
        return self.request_reload("citations")

    def _crossref_extras_backfill(self, initial_delay_seconds=10.0,
                                   pause_seconds=3.0):
        """One-shot pass that fills `license_*` and `crossmark_*` for
        every paper with a DOI but no cached license. One CrossRef
        call per row covers both, so it doesn't compete with the
        OpenAlex budget. Stops cleanly via `_lic_stop`.

        Owns its own sqlite3 connection — see `_pdb_mentions_backfill`
        for why."""
        if self._lic_stop.wait(initial_delay_seconds):
            return
        conn = index.connect_existing(self._db_path)
        try:
            try:
                rows = index.rows_missing_crossref_extras(conn)
            except Exception as e:
                _wlog("crossref",
                      "index lookup failed: {}{}".format(
                          e, _sqlite_err_info(e)))
                return
            if not rows:
                return
            filled = 0
            for row in rows:
                if self._lic_stop.is_set():
                    return
                doi = row.get("doi")
                if not doi:
                    continue
                if not _row_is_backed(row):
                    # Before the network call, not after it: there is
                    # nowhere to put the answer.
                    continue
                try:
                    extras = metrics.fetch_crossref_extras(doi)
                except Exception as e:
                    _wlog("crossref",
                          "fetch failed for {}: {}".format(doi, e))
                    extras = None
                if not extras or not (extras.get("license")
                                      or extras.get("crossmark")):
                    if self._lic_stop.wait(pause_seconds):
                        return
                    continue
                try:
                    rec = sidecar.read(row["sidecar_path"])
                except Exception as e:
                    # Named separately from the write below: this said
                    # "sidecar write failed" for a read that failed,
                    # which sends anyone debugging it to the wrong
                    # line.
                    _wlog("crossref",
                          "sidecar read failed for {}: {}".format(
                              row.get("pdf_path"), e))
                    if self._lic_stop.wait(pause_seconds):
                        return
                    continue
                try:
                    if extras.get("license"):
                        rec["license"] = extras["license"]
                    if extras.get("crossmark"):
                        rec["crossmark"] = extras["crossmark"]
                    sidecar.write(row["sidecar_path"], rec)
                    th = row.get("thumb_path")
                    mtime = os.path.getmtime(row["sidecar_path"])
                    index.upsert(conn, row["pdf_path"],
                                 row["sidecar_path"], th, rec, mtime)
                    filled += 1
                except Exception as e:
                    _wlog("crossref",
                          "sidecar write failed for {}: {}{}".format(
                              row.get("pdf_path"), e, _sqlite_err_info(e)))
                if self._lic_stop.wait(pause_seconds):
                    return
            if filled:
                _wlog("crossref", "backfilled {} row(s)".format(filled))
                # Repaint cards so newly-filled chips appear without
                # the user having to scroll or reload — through the
                # policy, so a bulk import isn't interrupted.
                GLib.idle_add(self.request_reload, "crossref-backfill")
        finally:
            conn.close()

    def _pdb_mentions_backfill(self, initial_delay_seconds=15.0,
                                pause_seconds=2.0):
        """One-shot pass that runs PDB-mention indexing on every
        non-ghost paper whose `pdb_indexed_at` stamp is NULL — i.e.
        every paper imported before that wiring landed in the
        importer. The indexer stamps the column on every exit path
        (hits, no hits, no text), so a paper is touched at most once
        per library.

        Owns its own sqlite3 connection — the GUI's `self.conn` is
        not safe to use from a background thread on Apple's
        libsqlite3 (segfaults inside VdbeExec when two threads share
        one connection)."""
        if self._pdb_stop.wait(initial_delay_seconds):
            return
        conn = index.connect_existing(self._db_path)
        try:
            try:
                rows = index.rows_missing_pdb_indexing(conn)
            except Exception as e:
                _wlog("pdb",
                      "index lookup failed: {}{}".format(
                          e, _sqlite_err_info(e)))
                return
            if not rows:
                return
            filled = 0
            for row in rows:
                if self._pdb_stop.is_set():
                    return
                if not _row_is_backed(row):
                    # This one asks Europe PMC before it falls back to
                    # the PDF's own text, so a missing file costs a
                    # network call too.
                    continue
                try:
                    n = pdb_mentions.index_pdb_mentions_for_paper(
                        conn, row["id"])
                    if n:
                        filled += 1
                except Exception as e:
                    _wlog("pdb",
                          "indexing failed for {}: {}{}".format(
                              row.get("pdf_path"), e, _sqlite_err_info(e)))
                if self._pdb_stop.wait(pause_seconds):
                    return
            if filled:
                _wlog("pdb",
                      "backfilled mentions for {} row(s)".format(filled))
                GLib.idle_add(self.request_reload, "pdb-backfill")
        finally:
            conn.close()

    def _feed_refresher(self, initial_delay_seconds=20.0,
                        check_interval_seconds=900.0,
                        per_sub_pause_seconds=2.0,
                        prune_every_n_passes=4):
        """Walk subscriptions and refresh the stale ones.

        Wakes every `check_interval_seconds` (15 min default) and
        runs through `index.stale_subscriptions`. Each
        subscription's own `fetch_interval_hours` (or the global
        FEED_FETCH_INTERVAL_HOURS default, 6 h) decides whether it
        needs refreshing — the timer just decides when we *check*.

        Every fourth pass we also prune the `discovered` table so
        old entries don't pile up indefinitely. Daemon thread +
        `_feed_stop` event for shutdown; consistent with the
        citation / author-score refreshers above.

        Owns its own sqlite3 connection — see `_pdb_mentions_backfill`
        for why."""
        if self._feed_stop.wait(initial_delay_seconds):
            return
        conn = index.connect_existing(self._db_path)
        try:
            pass_n = 0
            while True:
                try:
                    stale = index.stale_subscriptions(conn)
                except Exception as e:
                    _wlog("feed",
                          "stale lookup failed: {}{}".format(
                              e, _sqlite_err_info(e)))
                    stale = []
                for sub in stale:
                    if self._feed_stop.is_set():
                        return
                    if metrics.openalex_paused_until() > 0:
                        _wlog("feed", "OpenAlex paused, skipping pass")
                        break
                    try:
                        fetched, new = feed.refresh_subscription(
                            conn, sub)
                        index.mark_subscription_fetched(conn, sub["id"])
                        if new:
                            _wlog("feed",
                                  "{}: {} new article(s)".format(
                                      sub["name"], new))
                            GLib.idle_add(self._on_feed_updated,
                                          sub["id"], new)
                    except Exception as e:
                        _wlog("feed",
                              "{} failed: {}{}".format(
                                  sub.get("name"), e,
                                  _sqlite_err_info(e)))
                    if self._feed_stop.wait(per_sub_pause_seconds):
                        return
                pass_n += 1
                if pass_n % prune_every_n_passes == 0:
                    try:
                        index.prune_old_discovered(conn)
                    except Exception as e:
                        _wlog("feed",
                              "prune failed: {}{}".format(
                                  e, _sqlite_err_info(e)))
                if self._feed_stop.wait(check_interval_seconds):
                    return
        finally:
            conn.close()

    def _on_feed_updated(self, subscription_id, n_new):
        """Idle callback fired from the refresher thread when a
        subscription gained new articles. If a `FeedWindow` is
        currently open as a transient child, refresh its list so
        the new entries appear without the user having to close
        and re-open it."""
        try:
            for child in self.list_transient_windows():
                if isinstance(child, feed_window.FeedWindow):
                    child._refresh_feed()
        except AttributeError:
            # GTK4 doesn't expose a transient-children list on
            # Window; we walk our own toplevel app windows
            # instead.
            try:
                app = self.get_application()
                if app is not None:
                    for w in app.get_windows():
                        if isinstance(w, feed_window.FeedWindow):
                            w._refresh_feed()
            except Exception:
                pass
        return False

    def _gtr_reference_filler(self, initial_delay_seconds=240.0,
                              per_call_delay_seconds=0.4):
        """Resolve the library's UKRI grant references against
        Gateway to Research, so a card can name the grant that paid
        for the paper without a lookup while it renders.

        Only UKRI-shaped references are asked about: an NIH or ERC
        number cannot be in GtR, and asking is a request that can
        only fail. Misses are cached too, so the second pass over a
        library asks about nothing it has already asked about.

        Slow and once per session, behind the other refreshers —
        this is the least urgent thing in the app, and GtR is a
        small public service.

        Owns its own connection, like the other refreshers."""
        if self._gtr_stop.wait(initial_delay_seconds):
            return
        conn = None
        try:
            conn = index.connect_existing(self._db_path)
            refs = set()
            for paper in funding.papers_from_index(conn):
                for grant in paper.get("grants") or []:
                    if not isinstance(grant, dict):
                        continue
                    ref = gtr.normalise_reference(grant.get("award_id"))
                    if ref and gtr.looks_like_ukri_reference(ref):
                        refs.add(ref)
            n = 0
            for ref in sorted(refs):
                if self._gtr_stop.is_set():
                    return
                cached = index.get_gtr_project(conn, ref)
                if cached and index.gtr_project_fresh(cached):
                    continue
                try:
                    project = gtr.project_by_reference(ref)
                except Exception:
                    project = None
                try:
                    index.set_gtr_project(conn, ref, project)
                except Exception:
                    pass
                n += project is not None
                if self._gtr_stop.wait(per_call_delay_seconds):
                    return
            if n:
                print("[gtr] resolved {} UKRI grant reference(s)".format(n))
        except Exception as e:
            _wlog("gtr", "reference fill failed: {}".format(e))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _author_score_refresher(self, initial_delay_seconds=180.0,
                                pause_seconds=60.0,
                                per_call_delay_seconds=0.2):
        """Slowly pre-fill the `author_scores` cache for every
        distinct OpenAlex author across the library, so the
        author-dialog's citing-impact chip resolves from cache
        instead of triggering a ~3-min compute on first open.

        Runs once per browser session. Daemon thread, so closing
        the window is enough to stop it (and `_asc_stop` provides
        a cleaner shutdown path between iterations). Longer
        initial delay than the citation refresher because the
        per-author compute is heavier and we'd rather let
        citation counts settle first.

        Owns its own sqlite3 connection — see `_pdb_mentions_backfill`
        for why."""
        if self._asc_stop.wait(initial_delay_seconds):
            return
        conn = index.connect_existing(self._db_path)
        try:
            self._author_score_refresher_loop(
                conn, pause_seconds, per_call_delay_seconds)
        finally:
            conn.close()

    def _author_score_refresher_loop(self, conn, pause_seconds,
                                     per_call_delay_seconds):
        try:
            ids = index.stale_author_score_ids(conn)
        except Exception as e:
            _wlog("author-score",
                  "index lookup failed: {}{}".format(e, _sqlite_err_info(e)))
            return
        if not ids:
            return
        for aid in ids:
            if self._asc_stop.is_set():
                return
            # This refresher is THE heaviest OpenAlex consumer in
            # the app (compute_citing_impact = O(top_n × citers
            # per work) API calls per author). Two gates:
            #
            # 1. Hard breaker — daily quota exhausted, server is
            #    rejecting us. Stop the whole walk for the session.
            # 2. Soft budget — credits remaining below the buffer.
            #    Stop walking so we leave headroom for foreground
            #    actions and the lighter refreshers.
            if metrics.openalex_paused_until() > 0:
                _wlog("author-score", "OpenAlex paused, stopping refresher")
                return
            if metrics.openalex_credits_below(_AUTHOR_SCORE_CREDIT_BUFFER):
                remaining = metrics.openalex_credits_remaining()
                _wlog("author-score",
                      "OpenAlex credits at {}, below buffer {} — "
                      "stopping refresher".format(
                          remaining, _AUTHOR_SCORE_CREDIT_BUFFER))
                return
            if aid in self._asc_failed_session:
                continue
            try:
                # Capped at ~5 req/s within one author's compute
                # (polite_delay=0.2). OpenAlex's polite pool tops
                # out at 10 req/s, and we kept bursting through
                # that on prolific authors — the per-minute Cloud-
                # flare throttle then 429'd us with Retry-After
                # in the hundreds of seconds. Half the rate keeps
                # us under the burst ceiling with headroom for
                # foreground actions running on the same pool.
                result = metrics.compute_citing_impact(
                    aid, exclude_self_cites=True,
                    polite_delay=per_call_delay_seconds)
            except Exception as e:
                _wlog("author-score",
                      "compute failed for {}: {}".format(aid, e))
                self._asc_failed_session.add(aid)
                if self._asc_stop.wait(pause_seconds):
                    return
                continue
            if not result:
                self._asc_failed_session.add(aid)
            else:
                try:
                    t0 = time.monotonic()
                    index.set_author_score(conn, aid, result,
                                           self_excluded=True)
                except Exception as e:
                    waited_ms = int((time.monotonic() - t0) * 1000)
                    _wlog("author-score",
                          "cache write failed for {} after {} ms: {}{}".format(
                              aid, waited_ms, e, _sqlite_err_info(e)))
            if self._asc_stop.wait(pause_seconds):
                return

    # --- Drag-and-drop --------------------------------------------------

    def _on_drop(self, _target, value, _x, _y):
        try:
            files = value.get_files()
        except Exception:
            return False
        paths = []
        unreachable = []
        for f in files:
            p = f.get_path() if f else None
            if not p or not p.lower().endswith(".pdf"):
                continue
            if os.path.isfile(p):
                paths.append(p)
            elif not sandbox.can_access(p):
                # Under a sandbox a file we may not open is
                # indistinguishable from one that is not there, and
                # "no PDFs found" blames the file. Say which it is.
                unreachable.append(p)
        if not paths:
            if unreachable:
                self._toast("Can't open {} — {}".format(
                    os.path.basename(unreachable[0]),
                    sandbox.access_summary()
                    or "it is outside this Flatpak's permitted folders."))
            else:
                self._toast("Drop: no PDFs found")
            return False
        self.status.set_text("Importing {} dropped file(s)...".format(len(paths)))
        threading.Thread(target=self._do_drop_import,
                         args=(paths,), daemon=True).start()
        return True

    def _on_ghost_drop(self, _target, value, ghost_row):
        """A PDF was dropped onto the thumbnail of a BibTeX-only card.
        Route it through bibtex_import.attach_pdf_to_ghost — which
        does its own DOI match check, copies the PDF in, runs the
        full import, merges the ghost's curation onto the new
        sidecar, and removes the ghost."""
        try:
            files = value.get_files()
        except Exception:
            return False
        src_path = None
        for f in files:
            p = f.get_path() if f else None
            if p and p.lower().endswith(".pdf") and os.path.isfile(p):
                src_path = p
                break
        if not src_path:
            self._toast("Ghost-drop: not a PDF")
            return False
        self.status.set_text("Attaching {}...".format(os.path.basename(src_path)))
        threading.Thread(
            target=self._do_ghost_drop,
            args=(dict(ghost_row), src_path),
            daemon=True).start()
        return True

    def _do_ghost_drop(self, ghost_row, src_path):
        try:
            new_path, status, msg = bibtex_import.attach_pdf_to_ghost(
                self.conn, ghost_row, src_path, self.library_root)
        except Exception as e:
            print("attach_pdf_to_ghost failed:", e)
            new_path, status, msg = None, "error", str(e)
        GLib.idle_add(self._on_ghost_drop_done, status, msg)

    def _on_ghost_drop_done(self, status, msg):
        self._toast(msg or status, timeout=5)
        self._reload(self.search.get_text() or None)
        return False

    def _ghost_for_doi(self, doi):
        """Find a ghost (BibTeX-only) row whose DOI matches `doi`,
        or None. Used to route Path C — auto-merge when a dropped
        PDF's DOI matches an existing ghost."""
        if not doi:
            return None
        ndoi = index.normalize_doi(doi)
        if not ndoi:
            return None
        try:
            cur = self.conn.execute(
                "SELECT * FROM papers WHERE LOWER(doi) = ?",
                (ndoi.lower(),))
            for row in cur:
                d = dict(row)
                if sidecar.is_ghost_path(d["pdf_path"]):
                    return d
        except Exception:
            pass
        return None

    def _do_drop_import(self, paths):
        # Worker thread: its own connection, never self.conn — see
        # _run_import for what sharing one costs.
        conn = index.connect_existing(self._db_path)
        try:
            self._do_drop_import_with_conn(conn, paths)
        finally:
            conn.close()

    def _suppress_watcher(self, path, secs=120):
        """Silence library-watcher events on `path`.

        A drop copies the file into the library root, which the
        watcher sees as an externally-added PDF and imports on its
        own — in parallel with the import this thread is already
        doing. The two then contend for the SQLite writer, and the
        GUI thread, wanting the same lock, waits behind them: seven
        files dropped at once froze the window for the full 30s
        `busy_timeout`. The menu-driven import has always suppressed;
        the drop path never did."""
        w = getattr(self, "library_watcher", None)
        if w is None:
            return
        try:
            w.suppress(path, secs)
        except Exception:
            pass

    def _do_drop_import_with_conn(self, conn, paths):
        os.makedirs(self.library_root, exist_ok=True)
        results = {"imported": [], "duplicate": [], "exists": [],
                   "error": [], "merged": []}
        for src in paths:
            # Same "Importing x…" toast a file appearing in the library
            # directory gets. A drop never raised one: the toast is
            # fired by the watcher, and this path deliberately
            # suppresses the watcher to stop the two importing the same
            # file at once. So the one route a user is most likely to
            # take was the one route that said nothing until the card
            # appeared. Reuses the coalescing — named for one or two
            # files, "Importing N PDFs…" at three or more.
            GLib.idle_add(self._on_import_start, os.path.basename(src))
            # Path C — auto-merge: if the dropped PDF's DOI matches a
            # ghost in the library, run the merge flow directly so
            # the BibTeX provenance is preserved.
            try:
                src_doi = extract._scan_doi_in_pages(src, max_pages=4)
            except Exception:
                src_doi = None
            ghost = self._ghost_for_doi(src_doi) if src_doi else None
            if ghost:
                # attach_pdf_to_ghost does its own copy into the
                # library, under the BibTeX key; same race.
                self._suppress_watcher(
                    os.path.join(self.library_root,
                                 (ghost.get("bibtex_key") or "") + ".pdf"))
                try:
                    new_path, gstatus, gmsg = (
                        bibtex_import.attach_pdf_to_ghost(
                            conn, ghost, src, self.library_root))
                except Exception as e:
                    results["error"].append((src, None, str(e)))
                    continue
                if gstatus == "merged":
                    results["merged"].append((src, new_path, ghost))
                else:
                    results["error"].append((src, None, gmsg))
                continue

            target = os.path.join(self.library_root, os.path.basename(src))
            if os.path.realpath(src) == os.path.realpath(target):
                # Already in the library — just (re)import in place.
                try:
                    rec, status = importer.import_pdf(
                        conn, target,
                        on_progress=self._drop_progress(target))
                    results.setdefault(status, []).append((src, target, rec))
                except Exception as e:
                    results["error"].append((src, target, str(e)))
                continue
            if os.path.exists(target):
                results["exists"].append((src, target, None))
                continue
            # Before the copy, not after: the watcher can see the
            # file the moment it appears.
            self._suppress_watcher(target)
            try:
                shutil.copy2(src, target)
            except Exception as e:
                results["error"].append((src, target, str(e)))
                continue
            try:
                rec, status = importer.import_pdf(
                    conn, target, on_progress=self._drop_progress(target))
            except Exception as e:
                results["error"].append((src, target, str(e)))
                try: os.remove(target)
                except Exception: pass
                continue
            if status == "duplicate":
                # Drop the copy; the library already had it.
                try: os.remove(target)
                except Exception: pass
                results["duplicate"].append((src, target, rec))
            else:
                results["imported"].append((src, target, rec))
        GLib.idle_add(self._on_drop_done, results)

    def _on_drop_done(self, results):
        # Refresh the visible list to show newly-imported entries.
        self._reload(self.search.get_text() or None)
        bits = []
        if results["imported"]:
            bits.append("imported {}".format(len(results["imported"])))
        if results.get("merged"):
            bits.append("attached to BibTeX {}".format(len(results["merged"])))
        if results["duplicate"]:
            bits.append("duplicate {}".format(len(results["duplicate"])))
        if results["exists"]:
            bits.append("name-clash {}".format(len(results["exists"])))
        if results["error"]:
            bits.append("error {}".format(len(results["error"])))
        if not bits:
            bits.append("nothing to do")
        # Newly imported entries land at the top of the list (added_date
        # DESC). Offer a "show ↗" link in the status so the user can
        # jump there from anywhere in a long scroll.
        n_new = len(results["imported"]) + len(results.get("merged") or [])
        msg = "Drop: " + ", ".join(bits)
        if n_new:
            self._set_status_with_show(msg)
        else:
            self.status.set_text(msg)
        for src, target, rec in results["error"]:
            print("drop error:", src, "->", target, ":", rec)
        for src, target, rec in results["duplicate"]:
            existing = rec.get("pdf_path") if rec else "?"
            print("drop duplicate: {} matches existing {}".format(src, existing))
        return False

    # --- Toasts -------------------------------------------------------

    def _status_progress(self):
        """A pdf_fetch `on_progress` callback that writes to the
        status bar, holding each milestone long enough to read.

        The source lookups answer in well under a second and each
        verdict is followed immediately by the next "Asking…", so
        written straight to the label the interesting lines showed
        for under 100 ms. The ticker queues milestones and lets the
        byte counter fill the gaps."""
        ticker = status_ticker.StatusTicker(
            show=lambda message: GLib.idle_add(
                self.status.set_text, message),
            schedule=lambda delay_ms, fn: GLib.timeout_add(delay_ms, fn))
        return ticker.callback()

    def _toast(self, message, timeout=3):
        """Show a transient Adw.Toast over the results area."""
        t = Adw.Toast.new(message)
        t.set_timeout(timeout)
        self.toast_overlay.add_toast(t)

    def _toast_network_db(self):
        """Surface a one-shot warning when the SQLite cache lives on
        NFS / SMB / sshfs. Fired from the constructor via
        GLib.idle_add. See docs/design/database-and-nfs.md for why
        this matters — even with the per-host DB filename, a network
        FS is still a bad place for SQLite's WAL."""
        msg = ("Warning: SQLite cache is on a network filesystem. "
               "Set XDG_STATE_HOME to a local-disk path.")
        t = Adw.Toast.new(msg)
        t.set_timeout(10)
        self.toast_overlay.add_toast(t)
        # Mirror to stderr — terminal users see it without waiting
        # for the toast and have a record after dismissal.
        print("Alexandria: " + msg + " (db at {})".format(
            index.DEFAULT_DB_PATH),
              file=sys.stderr)
        return False

    # --- Status-line "show ↗" affordance ------------------------------

    def _set_status_with_show(self, message):
        """Set the status label to `message` followed by a clickable
        'show ↗' link. The link scrolls the cards list to the top —
        which, with the added-date sort, is where newly-imported
        entries live."""
        self.status.set_markup(
            '{}  <a href="alex:show-top">show ↗</a>'.format(
                GLib.markup_escape_text(message)))

    def _on_status_link(self, _label, uri):
        """Intercept clicks on `<a href="alex:...">` links in the
        status bar. Returning True stops Gtk from trying to open it
        with xdg-open."""
        if uri == "alex:show-top":
            self._scroll_results_to_top()
            return True
        return False

    def _scroll_results_to_top(self):
        try:
            adj = self.results_scrolled.get_vadjustment()
            adj.set_value(0)
        except Exception:
            pass

    def _reload(self, query):
        child = self.results.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.results.remove(child)
            child = nxt
        mark_filter = self._MARK_FILTER_VALUES[
            self.mark_filter_dd.get_selected()]
        sort_key, sort_direction = self._current_sort()
        rows = index.search(self.conn, query, mark_filter=mark_filter,
                            sort_key=sort_key, sort_direction=sort_direction)
        on_saved = lambda: self._reload(self.search.get_text() or None)
        # One query for the whole page's PDB mentions rather than one
        # per card.
        try:
            pdb_by_paper = pdb_mentions.get_pdb_mentions_bulk(
                self.conn, [r["id"] for r in rows])
        except Exception:
            pdb_by_paper = {}
        for r in rows:
            self.results.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            self.results.append(make_card(r, self, self.conn, on_saved,
                                          mark_labels=self.mark_labels,
                                          pdb_by_paper=pdb_by_paper))
        self.status.set_text("{} entries".format(len(rows)))
        if self._focus_pdf_path:
            GLib.idle_add(self._scroll_focus_into_view)

    def _mark_focus(self, pdf_path):
        self._focus_pdf_path = pdf_path

    def _scroll_focus_into_view(self):
        target = self._focus_pdf_path
        if not target:
            return False
        child = self.results.get_first_child()
        while child:
            if getattr(child, "alexandria_pdf_path", None) == target:
                a = child.get_allocation()
                adj = self.results_scrolled.get_vadjustment()
                page = adj.get_page_size()
                upper = adj.get_upper()
                adj.set_value(max(0, min(a.y, max(0, upper - page))))
                return False
            child = child.get_next_sibling()
        return False

    def _on_mark_filter_changed(self, _dd, _pspec):
        self._reload(self.search.get_text() or None)

    # --- Find DOI (no-DOI ghost) --------------------------------------

    def _on_find_doi(self, row):
        """Ghost-card "Search OpenAlex for DOI": run a background
        title+author search; on a hit, write the DOI back to the ghost
        sidecar and reload. Toast either way."""
        try:
            rec = sidecar.read(row["sidecar_path"])
        except Exception as e:
            self._toast("Could not read sidecar: {}".format(e), timeout=6)
            return
        title = rec.get("title")
        if not title:
            self._toast("No title to search on", timeout=5)
            return
        self._toast("Searching OpenAlex for «{}»…".format(title[:50]),
                    timeout=2)
        threading.Thread(
            target=self._do_find_doi,
            args=(row["sidecar_path"], rec),
            daemon=True).start()

    def _do_find_doi(self, sc_path, rec):
        try:
            doi = metrics.find_doi(
                title=rec.get("title"),
                year=rec.get("year"),
                author_names=rec.get("authors") or [],
                journal=rec.get("journal"))
        except Exception as e:
            GLib.idle_add(self._toast,
                          "DOI search failed: {}".format(e), 6)
            return
        GLib.idle_add(self._on_find_doi_done, sc_path, doi)

    def _on_find_doi_done(self, sc_path, doi):
        if not doi:
            self._toast("No DOI match found on OpenAlex", timeout=5)
            return False
        # Write DOI back to the ghost sidecar; refresh the index row.
        try:
            rec = sidecar.read(sc_path)
            rec["doi"] = doi
            sidecar.write(sc_path, rec)
            # Find the ghost's pdf_path so we can re-upsert.
            cur = self.conn.execute(
                "SELECT pdf_path, thumb_path FROM papers "
                "WHERE sidecar_path=?", (sc_path,)).fetchone()
            if cur:
                mtime = os.path.getmtime(sc_path)
                index.upsert(self.conn, cur["pdf_path"], sc_path,
                             cur["thumb_path"], rec, mtime)
        except Exception as e:
            self._toast("Found DOI {} but save failed: {}".format(doi, e),
                        timeout=8)
            return False
        self._toast("Found DOI: {}".format(doi), timeout=5)
        self._reload(self.search.get_text() or None)
        return False

    # --- Preprint → published-version actions -------------------------

    def find_existing_by_doi(self, doi):
        """Public lookup used by the citation popover in viewer.py to
        check whether a resolved reference is already in the library.
        Returns the index row dict, or None when there's no match.
        DOI matching is case-insensitive and tolerant of the usual
        prefixes (`doi:`, `https://doi.org/`)."""
        if not doi:
            return None
        try:
            return index.find_duplicate(self.conn, doi=doi)
        except Exception:
            return None

    def show_paper_in_library(self, pdf_path):
        """Public scroll-and-focus used by the citation popover when
        the resolved reference is already in the library — clicking
        "Show in library" lands the user at the existing card."""
        if not pdf_path:
            return
        # Clear any active filter so a search-restricted results list
        # doesn't hide the target card.
        try:
            self._set_search_query("")
        except Exception:
            pass
        self._mark_focus(pdf_path)
        self._reload(None)
        self.present()

    def _open_uri_external(self, uri):
        """Open a URL (e.g. a DOI link) in the user's browser. Uses
        Gtk.UriLauncher so it routes through the desktop portal — this
        works inside Flatpak and in plain desktop sessions, unlike
        webbrowser.open(), which can report success without launching
        anything in sandboxed/portal contexts. Falls back to the
        cross-platform opener if UriLauncher is unavailable."""
        try:
            Gtk.UriLauncher.new(uri).launch(self, None, None)
            return
        except (AttributeError, TypeError, GLib.Error):
            pass
        if not opener.open_external(uri):
            self._toast("Couldn't open {}".format(uri))
            print("open failed:", uri)

    def add_reference_from_viewer(self, br, also_get_pdf, on_done):
        """Public entry point used by `viewer.py` when the user clicks
        the "Add to library" button on a citation popover. Wraps the
        BibTeX-style import path so the viewer doesn't have to know
        about `conn`, `self.library_root`, or the cards-list refresh.

        `br` is a BibTeX-shaped dict (title/authors/year/journal/doi
        plus a synthesised `bibtex_key`). `also_get_pdf=True` chases
        the OA download via the existing `_on_get_pdf` flow once the
        ghost is in. `on_done(success, message, label=None)` is invoked
        on the GTK thread as the import progresses; `label` is an
        optional explicit button caption (e.g. "Fetching PDF…", "Added
        (ghost, no PDF)") for callers that surface one — when the PDF
        fetch is involved it may be called more than once (interim
        "Fetching PDF…" then a terminal state)."""
        try:
            rec, status = bibtex_import.import_record(
                self.conn, br, self.library_root)
        except Exception as e:
            GLib.idle_add(on_done, False,
                          "Import failed: {}".format(e))
            return
        # Refresh the cards list so the new ghost is visible.
        self._reload(self.search.get_text() or None)
        if status == "duplicate":
            GLib.idle_add(on_done, True,
                          "Already in your library.")
            return
        if status == "error" or rec is None:
            GLib.idle_add(on_done, False, "Could not import.")
            return
        if also_get_pdf and rec.get("doi"):
            # Find the freshly-imported row by DOI so we can hand it
            # to the existing OA-download flow. The ghost was just
            # upserted, so this should always succeed.
            row = index.find_duplicate(self.conn, doi=rec["doi"],
                                       exclude_path="")
            if row:
                # Immediate feedback while the async fetch runs, then
                # resolve to the real outcome: a PDF that lands upgrades
                # the ghost ("Added"); a blocked download leaves the
                # metadata ghost in place ("Added (ghost, no PDF)").
                GLib.idle_add(on_done, True, "Added; fetching PDF…",
                              "Fetching PDF…")

                def _settled(pdf_ok, settle_msg):
                    if pdf_ok:
                        GLib.idle_add(on_done, True, "Added with PDF.",
                                      "Added")
                    else:
                        GLib.idle_add(
                            on_done, True,
                            "Added as ghost; PDF not fetched ({})".format(
                                settle_msg),
                            "Added (ghost, no PDF)")
                self._on_get_pdf(row, on_pdf_settled=_settled)
                return
        GLib.idle_add(on_done, True,
                      "Added as ghost." if status == "ghost"
                      else "Added.")

    def _on_get_pdf(self, row, on_pdf_settled=None):
        """Ghost-card "Get PDF": ask OpenAlex for OA pdf URLs for the
        entry's DOI, try them in order via our existing downloader, and
        on success route through the ghost-merge flow so the BibTeX
        provenance is preserved on the resulting normal entry. If
        nothing OA is available — or every download is blocked
        (Cloudflare, paywall HTML, etc.) — fall back to opening the
        DOI in the system browser as before."""
        doi = row["doi"]
        if not doi:
            self.status.set_text(
                "No DOI on this entry — edit metadata to add one")
            if on_pdf_settled:
                on_pdf_settled(False, "no DOI on this entry")
            return
        self.status.set_text("Looking for an open-access PDF…")
        threading.Thread(
            target=self._do_get_pdf,
            args=(dict(row), doi, on_pdf_settled),
            daemon=True).start()

    def _do_get_pdf(self, row, doi, on_pdf_settled=None):
        import tempfile

        # One chain, shared with the MCP server: OpenAlex → Unpaywall
        # → EuropePMC, de-duplicated and ordered. This used to be a
        # hand-rolled copy of the first two, which is how the GUI came
        # to be missing EuropePMC — the source that routinely rescues
        # Cloudflare-blocked publishers.
        skipped = pdf_fetch.unavailable_sources()
        if skipped:
            GLib.idle_add(self._warn_oa_source_unavailable, skipped)

        # Say what is happening while it happens. This runs for tens
        # of seconds across three lookups and one or more downloads,
        # and a single frozen "Looking for an open-access PDF…" for
        # all of it reads as a hang rather than as work.
        #
        # Through a ticker, because the lookups answer back to back:
        # each verdict was replaced by the next "Asking…" within
        # 100 ms, so the informative lines were the ones nobody saw.
        progress = self._status_progress()

        fd, tmp_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
        ok, _url, last_msg = pdf_fetch.fetch_oa_pdf(
            doi, tmp_path, on_progress=progress)
        if not ok:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            if skipped:
                last_msg += " ({} not consulted)".format(", ".join(skipped))
            GLib.idle_add(self._get_pdf_fallback, doi, last_msg,
                          on_pdf_settled)
            return

        # Attach to the ghost: copy into LIBRARY_ROOT (named for the
        # bibtex_key), run import_pdf, merge the ghost's curation,
        # remove the ghost.
        try:
            new_path, status, msg = bibtex_import.attach_pdf_to_ghost(
                self.conn, row, tmp_path, self.library_root)
        except Exception as e:
            new_path, status, msg = None, "error", str(e)
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        GLib.idle_add(self._get_pdf_done, status, msg, on_pdf_settled)

    def _warn_openalex_auth(self):
        """Say, once, that OpenAlex is refusing us for want of a key.

        Without this the failure is invisible: enrichment returns the
        same "nothing" it returns for a paper OpenAlex has never heard
        of, so an unauthenticated library looks like a library of
        unknown papers. Twelve seconds, because it names a preference
        to go and set."""
        if getattr(self, "_warned_openalex_auth", False):
            return False
        self._warned_openalex_auth = True
        t = Adw.Toast.new(
            "OpenAlex rejected the request — it needs an API key. Set "
            "one in Preferences → Online services.")
        t.set_timeout(12)
        self.toast_overlay.add_toast(t)
        return False

    def _warn_oa_source_unavailable(self, skipped):
        """Say when Get PDF is searching fewer sources than it could.

        Once per session, not per click: the condition is a missing
        preference, so it does not change between two attempts, and
        repeating it on every card would train the user to ignore
        toasts. Ten seconds rather than the default three — it names
        a setting to go and change, which is longer than a glance."""
        if getattr(self, "_warned_oa_sources", False):
            return False
        self._warned_oa_sources = True
        t = Adw.Toast.new(
            "{} needs a contact email and is being skipped — set one "
            "in Preferences → Online services.".format(
                " and ".join(skipped)))
        t.set_timeout(10)
        self.toast_overlay.add_toast(t)
        return False

    def _get_pdf_fallback(self, doi, error_msg, on_pdf_settled=None):
        """No OA copy is downloadable; open DOI in browser and let the
        user save+drag the PDF in."""
        self._open_uri_external("https://doi.org/" + doi)
        self._toast(
            "Direct download failed ({}) — opened DOI in browser; "
            "save and drag the PDF onto the card".format(error_msg),
            timeout=8)
        if on_pdf_settled:
            on_pdf_settled(False, error_msg)
        return False

    def _get_pdf_done(self, status, msg, on_pdf_settled=None):
        self._toast(msg or status, timeout=5)
        self._reload(self.search.get_text() or None)
        if on_pdf_settled:
            on_pdf_settled(status == "merged", msg)
        return False

    def _navigate_to_doi(self, doi):
        """Filter the visible list to the given DOI (FTS prefix-matches it)."""
        if not doi:
            return
        self.search_bar.set_search_mode(True)
        self._set_search_query(doi)
        self.search.grab_focus()

    def _add_published_version(self, pv, btn):
        """Download the published-version PDF (using OpenAlex to resolve
        OA URLs for the journal DOI) and import it into the library."""
        doi = pv.get("doi")
        if not doi:
            return
        # Already in library? (race against the user clicking twice.)
        if _published_in_library(self.conn, doi):
            btn.set_label("✓ in library")
            btn.set_sensitive(False)
            return
        btn.set_sensitive(False)
        btn.set_label("Looking up…")
        threading.Thread(
            target=self._do_add_published_version,
            args=(doi, btn),
            daemon=True,
        ).start()

    def _do_add_published_version(self, doi, btn):
        """Fetch the published version's PDF and import it.

        Same chain and same narration as the ghost-card "Get PDF":
        this used to keep its own copy of the OpenAlex + Unpaywall
        URL collection — the third in the file — and so was also
        missing EuropePMC. The button shows the short state; the
        detail goes to the status bar, which has room for it."""
        skipped = pdf_fetch.unavailable_sources()
        if skipped:
            GLib.idle_add(self._warn_oa_source_unavailable, skipped)

        os.makedirs(self.library_root, exist_ok=True)
        # Filename: derive from DOI.
        fname = doi.replace("/", "_") + ".pdf"
        target = os.path.join(self.library_root, fname)
        if os.path.exists(target):
            GLib.idle_add(self._add_pv_done, btn, False, "filename clash")
            return

        progress = self._status_progress()

        GLib.idle_add(btn.set_label, "Downloading…")
        ok, _url, last_msg = pdf_fetch.fetch_oa_pdf(
            doi, target, on_progress=progress)
        if not ok:
            if skipped:
                last_msg += " ({} not consulted)".format(", ".join(skipped))
            GLib.idle_add(self._add_pv_done, btn, False, last_msg)
            return

        try:
            rec, status = importer.import_pdf(self.conn, target)
        except Exception as e:
            GLib.idle_add(self._add_pv_done, btn, False, str(e))
            return
        GLib.idle_add(self._add_pv_done, btn, True, status)

    def _add_pv_done(self, btn, ok, status_or_msg):
        if ok:
            btn.set_label("✓ added")
            btn.set_sensitive(False)
            self._toast("Added published version")
            # The watcher's reconcile or our own reload will update the
            # card on next refresh; force one now.
            self._reload(self.search.get_text() or None)
        else:
            btn.set_label("published — Add (failed)")
            btn.set_tooltip_text("Last error: " + str(status_or_msg))
            btn.set_sensitive(True)
        return False

    # --- File-system watcher callbacks --------------------------------

    def _on_sidecar_rejected(self, basename):
        """A sidecar was created/changed in the library from outside
        Alexandria — most likely a shared sidecar saved in by the
        recipient. Importing other people's notes isn't supported yet
        (it needs a merge / import-preview flow — see BACKLOG
        "Sharing"), and a blind import could overwrite the user's own
        notes, so we make no change and just tell them. Runs on the
        GLib main thread (the watcher marshals via idle_add)."""
        self._toast(
            "Ignored an external sidecar change ({}). Editing or "
            "importing sidecars outside Alexandria isn't supported "
            "yet.".format(basename),
            timeout=5)
        return False

    def notify_sidecar_changed(self, status="annotation saved"):
        """Public hook for child windows (the PDF viewer) to request a
        library refresh after they have written a sidecar themselves.

        The library watcher deliberately suppresses our own sidecar
        writes (to avoid a write→event→reload feedback loop), so a
        highlight/comment saved in the viewer would otherwise not
        update the card's comment-count chip until an unrelated
        reload. The viewer calls this on save; it rides the same
        300 ms debounce as watcher changes, so rapid successive
        saves collapse into one redraw. The chip is recomputed from
        the on-disk sidecar in make_card, so no DB write is needed."""
        self._on_watcher_change(status)

    def report_library_change(self, status, path=None):
        """An in-app import changed the library: say so, and redraw.

        The watcher cannot do this for us. Our own `import_pdf` has
        already written the sidecar by the time its pass runs, so it
        returns "recent" and the watcher deliberately stays quiet
        (`watcher.py`, "the no-op self-event case"). Nothing then told
        the main window, so a paper added from the Authors window
        arrived in silence — and the status bar went on showing
        whatever it last said, which on 2026-10-03 was a deletion that
        had nothing to do with it."""
        self._on_watcher_change(status, path)
        return False

    def _on_watcher_change(self, status, path=None):
        """Called on the GLib main thread after the watcher has applied
        a change to the index (import / delete / rename / reconcile /
        sidecar-resync). Debounced so a bulk refresh of N rows produces
        one redraw rather than N.

        `path` is the file it happened to, where there is one — the
        status bar names it, because "deleted" with no name reads as
        the outcome of whatever the user was doing at the time."""
        self._pending_reload_status = status
        self._pending_reload_path = path
        if getattr(self, "_reload_timer_id", None):
            try:
                GLib.source_remove(self._reload_timer_id)
            except Exception:
                pass
        # Ration rebuilds during a burst: a bulk import otherwise
        # rebuilds every card once per imported file, and each
        # rebuild competes with the import threads for the GIL and
        # the SQLite lock. See reload_policy.
        delay = reload_policy.reload_delay_ms(
            time.monotonic(), getattr(self, "_last_reload_at", None),
            import_busy=getattr(self, "_import_busy", False))
        if delay is None:
            # Bulk import in progress: _end_progress rebuilds once
            # when it finishes.
            return False
        self._reload_timer_id = GLib.timeout_add(
            delay, self._do_debounced_reload)
        return False

    def _register_author_window(self, win):
        """Track the Authors window so it can be told to refresh its
        in-library badges when an import lands (e.g. via the browser
        extension) while it's open. Deregisters itself on close."""
        if not hasattr(self, "_author_windows"):
            self._author_windows = []
        if win in self._author_windows:
            return
        self._author_windows.append(win)

        def _on_close(_w):
            try:
                self._author_windows.remove(_w)
            except ValueError:
                pass
            return False
        win.connect("close-request", _on_close)

    def request_reload(self, status="updated"):
        """Ask for a card repaint, subject to the reload policy.

        Background workers (the CrossRef and PDB backfills, and
        anything else that finishes off the main thread) must come
        through here rather than calling _reload directly: during a
        bulk import a direct rebuild competes with the import
        threads for the GIL and loses for minutes at a time — the
        window goes catatonic while the import stops progressing.
        Called from the main thread (wrap in GLib.idle_add if you
        are on a worker)."""
        self._on_watcher_change(status)
        return False

    def _do_debounced_reload(self):
        self._reload_timer_id = None
        self._last_reload_at = time.monotonic()
        self._reload(self.search.get_text() or None)
        self.status.set_text(library_change_message(
            getattr(self, "_pending_reload_status", ""),
            getattr(self, "_pending_reload_path", None)))
        # Live-refresh any open author dialogs so a paper imported
        # elsewhere (browser extension, another window) flips its
        # '✓ in library' badge without needing a reopen.
        for win in list(getattr(self, "_author_windows", ())):
            try:
                win.refresh_in_library()
            except Exception as e:
                print("[author_works] in-library refresh failed:", e)
        return False  # don't repeat

    # --- Import-start toasts -----------------------------------------

    # Quiet gap (ms) after which the current import-start window closes.
    # Bursts of idle_add callbacks from a multi-file drop all land in
    # one window before this fires.
    _IMPORT_WINDOW_MS = 300

    def _on_import_start(self, basename):
        """Called on the GLib main thread when the watcher begins
        importing a PDF. Coalesces near-simultaneous starts: name each
        for 1-2 files, collapse to one 'Importing N PDFs…' toast at 3+.
        See import_toast.toast_action for the decision logic."""
        self._import_window_names, is_new = import_toast.record_start(
            self._import_window_names, basename)
        if not is_new:
            # Same file, same window: the watcher's second event or
            # the drop handler's own import. Already toasted.
            return False
        kind, payload = import_toast.toast_action(self._import_window_names)
        if kind == "name":
            self._toast("Importing {}…".format(payload))
        elif kind == "count":
            msg = "Importing {} PDFs…".format(payload)
            if self._import_count_toast is None:
                t = Adw.Toast.new(msg)
                t.set_timeout(5)
                self._import_count_toast = t
                self.toast_overlay.add_toast(t)
            else:
                self._import_count_toast.set_title(msg)
        # (Re)arm the window-close timer.
        if self._import_window_timer_id:
            try:
                GLib.source_remove(self._import_window_timer_id)
            except Exception:
                pass
        self._import_window_timer_id = GLib.timeout_add(
            self._IMPORT_WINDOW_MS, self._close_import_window)
        return False

    def _close_import_window(self):
        self._import_window_timer_id = None
        self._import_window_names = []
        self._import_count_toast = None
        return False  # don't repeat

    # --- Import progress in the status bar ----------------------------

    def _drop_progress(self, path):
        """An `on_progress` for a PDF dropped onto the window.

        Same narration as the watcher's, bound to one file — a drop
        onto the window goes straight to `import_pdf` and never reaches
        the watcher, so without this the two ways of adding a paper
        would behave differently for no reason the user could see."""
        name = os.path.basename(path)
        return lambda message: self._on_import_progress(name, message)

    def _on_import_progress(self, basename, message):
        """Narrate an import in the status bar, beneath the toast.

        The toast says *that* a file is importing and then sits there:
        a cold import shells out to poppler twice and makes up to five
        network calls, so "Importing x…" can stand unchanged for many
        seconds with nothing to say whether it is working or wedged.
        This is the same treatment `Get PDF` got — the difference being
        that imports arrive in bursts, so the line names the file only
        when more than one is in flight. Naming it always would double
        the length of every line for the common case of one drop.

        Called from the watcher's worker thread; the ticker hops to the
        main loop itself."""
        if self._import_ticker is None:
            self._import_ticker = status_ticker.StatusTicker(
                show=lambda text: GLib.idle_add(self.status.set_text, text),
                schedule=lambda delay_ms, fn: GLib.timeout_add(delay_ms, fn))
        active = len(self._import_window_names)
        if active > 1:
            message = "{}: {}".format(basename, message)
        self._import_ticker.post(message)

    def _on_close_request(self, _win):
        # Stop the daemon-friendly bits cleanly so they don't keep
        # writing to the SQLite handle as the window tears down.
        try:
            self._cit_stop.set()
        except Exception:
            pass
        try:
            self._asc_stop.set()
        except Exception:
            pass
        try:
            self._feed_stop.set()
        except Exception:
            pass
        try:
            self._lic_stop.set()
        except Exception:
            pass
        try:
            self._gtr_stop.set()
        except Exception:
            pass
        try:
            self._bib_live_stop_timer()
        except Exception:
            pass
        try:
            self.library_watcher.stop()
        except Exception:
            pass
        return False  # let the close proceed

    # --- Authors popover ----------------------------------------------

    def _open_abstract_popover(self, anchor_widget, row):
        """A small popover showing the OpenAlex-reconstructed abstract.
        Header carries the paper's title (so the popover remains
        readable when it's visually detached from the card); body is a
        scrolled, selectable label so users can copy text out.
        Keyboard: Esc dismisses (popover default)."""
        text = row["abstract"] or ""
        title = row["title"] or "(untitled)"

        pop = Gtk.Popover()
        pop.set_parent(anchor_widget)
        pop.set_has_arrow(True)
        pop.set_size_request(560, 380)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        header = Gtk.Label(xalign=0.0)
        header.set_wrap(True)
        header.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        header.set_max_width_chars(70)
        header.set_markup(
            "<small><span alpha='65%'>Abstract  ·  "
            "<i>OpenAlex</i></span></small>\n<b>{}</b>".format(
                safe_pango_markup(title)))
        outer.append(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER,
                            Gtk.PolicyType.AUTOMATIC)
        body = Gtk.Label(xalign=0.0)
        body.set_wrap(True)
        body.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        body.set_max_width_chars(70)
        body.set_selectable(True)
        body.set_text(text)
        body.set_margin_start(2)
        body.set_margin_end(2)
        body.set_margin_top(4)
        body.set_margin_bottom(4)
        scrolled.set_child(body)
        outer.append(scrolled)

        pop.set_child(outer)
        pop.popup()
        # Selectable GtkLabels auto-select-all on focus, so the body
        # arrives pre-selected when the popover opens. Clear it once
        # after the popup; the label stays selectable for on-demand
        # copy-paste.
        GLib.idle_add(lambda: (body.select_region(0, 0), False)[1])

    # --- Popover cache (cited-by / references) ----------------------

    def _write_sidecar_cache(self, sc_path, updates):
        """Read the sidecar, merge `updates` into it, and write it
        back. Watcher events on this path are suppressed for a few
        seconds so the cache write doesn't drive a card-list reload."""
        if not sc_path:
            return
        try:
            rec = sidecar.read(sc_path)
        except Exception:
            return
        rec.update(updates)
        w = getattr(self, "library_watcher", None)
        if w is not None:
            try:
                w.suppress(sc_path, 5)
            except Exception:
                pass
        try:
            sidecar.write(sc_path, rec)
        except Exception as e:
            print("cache write failed:", e)

    def _cache_age_str(self, fetched_iso):
        """Render '(cached, fetched X ago)' for a popover header. Returns
        '' when fetched_iso isn't parseable."""
        if not fetched_iso:
            return ""
        try:
            from datetime import datetime
            ts = datetime.fromisoformat(fetched_iso)
            delta = datetime.now(ts.tzinfo) - ts
            secs = int(delta.total_seconds())
        except Exception:
            return ""
        if secs < 60:
            ago = "just now"
        elif secs < 3600:
            ago = "{}m ago".format(secs // 60)
        elif secs < 86400:
            ago = "{}h ago".format(secs // 3600)
        elif secs < 86400 * 30:
            ago = "{}d ago".format(secs // 86400)
        else:
            ago = ts.date().isoformat()
        return ago

    def _make_popover_header(self, title_markup, on_refresh):
        """Build the (title + refresh button) row used by the cached
        popovers. Returns (box, refresh_btn). `on_refresh` is the
        callback invoked when the refresh button is clicked."""
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label()
        title.set_markup(title_markup)
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)
        hbox.append(title)
        refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        refresh_btn.set_tooltip_text("Refresh from OpenAlex")
        refresh_btn.add_css_class("flat")
        refresh_btn.connect("clicked", lambda _b: on_refresh())
        hbox.append(refresh_btn)
        return hbox, refresh_btn

    def _open_references_popover(self, anchor_widget, row):
        """Show the references *of* this paper (the things it cites).

        Primary source is OpenAlex's `referenced_works` (gives us
        structured metadata: title, authors, year, journal, citation
        count, in-library detection by DOI). When OpenAlex has no
        record of this paper, we fall back to parsing the PDF's
        bibliography directly — fewer fields but always available
        offline. Lists are cached per-paper in the sidecar so the
        popover opens instantly on revisit."""
        pop = Gtk.Popover()
        pop.set_parent(anchor_widget)
        pop.set_has_arrow(True)
        pop.set_size_request(620, 540)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        sc_path = row["sidecar_path"]
        doi = row["doi"]
        pdf_path = row["pdf_path"]
        if sidecar.is_ghost_path(pdf_path) or not os.path.exists(pdf_path):
            pdf_path = None

        state = {"loading": False}

        def _do_refresh():
            if state["loading"]:
                return
            state["loading"] = True
            status.set_text("Refreshing…")
            self._clear_box(list_box)
            threading.Thread(target=lambda: _fetch(force=True),
                             daemon=True).start()

        header, refresh_btn = self._make_popover_header(
            "<b>References</b>", _do_refresh)
        outer.append(header)

        status = Gtk.Label(label="")
        status.set_halign(Gtk.Align.START)
        outer.append(status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        scrolled.set_child(list_box)
        outer.append(scrolled)

        pop.set_child(outer)
        pop.popup()

        # Define _fetch *before* the cache check. The cache-hit path
        # below returns early without spawning the thread, but the
        # refresh button (already wired via _do_refresh closure) needs
        # _fetch in scope to do its job when the user clicks it.
        def _fetch(force=False):
            refs = []
            pdf_refs = []
            refs_source = None
            fetched_iso = None
            try:
                try:
                    refs, refs_source = (
                        metrics.fetch_references(doi=doi, limit=50)
                        or ([], None))
                except Exception as e:
                    print("fetch_references failed:", e)
                    refs = []
                    refs_source = None
                if not refs and pdf_path:
                    try:
                        pdf_refs = references_pdf.parse_bibliography(pdf_path)
                    except Exception:
                        pdf_refs = []
                if refs or pdf_refs:
                    fetched_iso = self._now_iso()
                    self._write_sidecar_cache(sc_path, {
                        "references_cache": {
                            "refs": refs,
                            "refs_pdf": pdf_refs,
                            "source": (refs_source if refs else "pdf"),
                            "fetched": fetched_iso,
                        }
                    })
            finally:
                state["loading"] = False
            GLib.idle_add(self._after_refs_fetch,
                          status, list_box, refresh_btn,
                          refs, pdf_refs, fetched_iso, refs_source)

        # Try cache first.
        try:
            rec = sidecar.read(sc_path)
        except Exception:
            rec = None
        cache = (rec or {}).get("references_cache") if rec else None
        if cache and (cache.get("refs") or cache.get("refs_pdf")):
            self._render_references(
                status, list_box,
                cache.get("refs") or [],
                cache.get("refs_pdf") or [],
                from_cache=True,
                fetched_iso=cache.get("fetched"),
                refs_source=cache.get("source"))
            return

        # No cache — fetch.
        status.set_text("Loading…")
        refresh_btn.set_sensitive(False)
        threading.Thread(target=_fetch, daemon=True).start()

    def _after_refs_fetch(self, status, list_box, refresh_btn,
                          refs, pdf_refs, fetched_iso, refs_source=None):
        refresh_btn.set_sensitive(True)
        self._render_references(status, list_box, refs, pdf_refs,
                                from_cache=False, fetched_iso=fetched_iso,
                                refs_source=refs_source)
        return False

    def _render_references(self, status, list_box, refs, pdf_refs,
                           from_cache=False, fetched_iso=None,
                           refs_source=None):
        suffix = ""
        if from_cache and fetched_iso:
            ago = self._cache_age_str(fetched_iso)
            if ago:
                suffix = " · cached {}".format(ago)
        if refs:
            # `fetch_references` falls back from OpenAlex's
            # `referenced_works` to CrossRef's publisher-deposited
            # `reference` field. Either way the rows render the
            # same; the source label tells the user which one
            # populated the list.
            src_label = {
                "openalex": "OpenAlex",
                "crossref": "CrossRef",
            }.get(refs_source or "", "external metadata")
            status.set_markup(
                "<small><span alpha='75%'>{} references "
                "({}, in publication order{})</span></small>".format(
                    len(refs), src_label, suffix))
            existing = self._existing_dois_set()
            for r in refs:
                list_box.append(
                    self._build_related_row(
                        r, existing,
                        prefer_date=False, show_citations=True))
            return
        if pdf_refs:
            status.set_markup(
                "<small><span alpha='75%'>{} references "
                "(parsed from PDF; OpenAlex and CrossRef had no record{})"
                "</span></small>".format(len(pdf_refs), suffix))
            existing = self._existing_dois_set()
            for r in pdf_refs:
                list_box.append(self._build_pdf_ref_row(r, existing))
            return
        status.set_text("No references found.")

    def _clear_box(self, box):
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _now_iso(self):
        from datetime import datetime
        return datetime.now().astimezone().isoformat(timespec="seconds")

    def _build_pdf_ref_row(self, r, existing_dois):
        """Render a bibliography entry parsed straight from the PDF.
        Shape is `{n, text, doi, ?key, ?surname, ?year, ?suffix}`:
        a chip on the left (numbered as `[N]`, or author-year as
        `(Surname, YYYY)`), the entry text wrapped in the middle,
        and a DOI button + in-library marker on the right when a
        DOI was extracted."""
        frame = Gtk.Frame()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        # Author-year entries get a `(Sheldrick, 2008)`-shape chip so
        # the user can match it against the citations they see in the
        # body text. Numbered entries keep the `[N]` chip. Width
        # widened for the longer label (numbered chips remain compact
        # within it).
        if r.get("surname") and r.get("year"):
            chip_text = "({}, {}{})".format(
                r["surname"], r["year"], r.get("suffix") or "")
            chip_chars = 18
        else:
            chip_text = "[{}]".format(r["n"])
            chip_chars = 5
        n_lbl = Gtk.Label()
        n_lbl.set_markup(
            "<small><span alpha='65%'>{}</span></small>".format(
                GLib.markup_escape_text(chip_text)))
        n_lbl.set_valign(Gtk.Align.START)
        n_lbl.set_xalign(0.0)
        n_lbl.set_width_chars(chip_chars)
        box.append(n_lbl)

        text_lbl = Gtk.Label(xalign=0.0)
        text_lbl.set_wrap(True)
        text_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        text_lbl.set_max_width_chars(70)
        text_lbl.set_hexpand(True)
        text_lbl.set_selectable(True)
        text_lbl.set_text(r.get("text") or "")
        box.append(text_lbl)

        doi = (r.get("doi") or "").lower()
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        right.set_valign(Gtk.Align.START)
        if doi and doi in existing_dois:
            in_lib = Gtk.Label()
            in_lib.set_markup(
                '<span foreground="#33aa33" weight="bold">'
                '<small>✓ in library</small></span>')
            in_lib.set_tooltip_text("Already in your library — "
                                    "click to filter")
            in_lib_btn = Gtk.Button()
            in_lib_btn.add_css_class("flat")
            in_lib_btn.set_child(in_lib)
            in_lib_btn.connect(
                "clicked",
                lambda _b, d=doi: self._navigate_to_doi(d))
            right.append(in_lib_btn)
        if doi:
            doi_btn = Gtk.Button(label="DOI")
            doi_btn.add_css_class("flat")
            doi_btn.set_tooltip_text("https://doi.org/" + doi)
            doi_btn.connect(
                "clicked",
                lambda _b, d=doi: self._open_uri_external(
                    "https://doi.org/" + d))
            right.append(doi_btn)
        box.append(right)

        frame.set_child(box)
        return frame

    def _open_cited_by_popover(self, anchor_widget, row):
        """Show two short lists in one popover: the most recent papers
        that cite this paper, and the most-cited ones. Both come from
        OpenAlex via `cites:` filter queries (one HTTP each). Cached
        per-paper in the sidecar so revisits don't re-query."""
        pop = Gtk.Popover()
        pop.set_parent(anchor_widget)
        pop.set_has_arrow(True)
        pop.set_size_request(620, 540)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        cb = row["citations"] if "citations" in row.keys() else None
        # <small> doesn't accept alpha in Pango markup; only <span>
        # does. Wrap both attributes with a single <span>.
        suffix = ("  <span size='small' alpha='65%'>({} total)</span>"
                  .format(cb) if cb else "")
        title_markup = ("<b>Cited by</b>" + suffix +
                        "  <span size='small' alpha='65%'>(OpenAlex)</span>")

        sc_path = row["sidecar_path"]
        doi = row["doi"]
        state = {"loading": False}

        def _do_refresh():
            if state["loading"]:
                return
            state["loading"] = True
            status.set_text("Refreshing…")
            self._clear_box(list_box)
            threading.Thread(target=lambda: _fetch(force=True),
                             daemon=True).start()

        header, refresh_btn = self._make_popover_header(
            title_markup, _do_refresh)
        outer.append(header)

        status = Gtk.Label(label="")
        status.set_halign(Gtk.Align.START)
        outer.append(status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        scrolled.set_child(list_box)
        outer.append(scrolled)

        pop.set_child(outer)
        pop.popup()

        # Define _fetch *before* the cache check. The cache-hit path
        # below returns early without spawning the thread, but the
        # refresh button (already wired via _do_refresh closure) needs
        # _fetch in scope to do its job when the user clicks it.
        def _fetch(force=False):
            recent = []
            cited = []
            fetched_iso = None
            try:
                try:
                    recent = metrics.fetch_cited_by(
                        doi=doi, sort="recent", limit=10) or []
                except Exception as e:
                    print("fetch_cited_by(recent) failed:", e)
                try:
                    cited = metrics.fetch_cited_by(
                        doi=doi, sort="cited", limit=5) or []
                except Exception as e:
                    print("fetch_cited_by(cited) failed:", e)
                if recent or cited:
                    fetched_iso = self._now_iso()
                    self._write_sidecar_cache(sc_path, {
                        "cited_by_cache": {
                            "recent": recent,
                            "cited": cited,
                            "fetched": fetched_iso,
                        }
                    })
            finally:
                state["loading"] = False
            GLib.idle_add(self._after_cited_by_fetch,
                          status, list_box, refresh_btn,
                          recent, cited, fetched_iso)

        # Try cache first.
        try:
            rec = sidecar.read(sc_path)
        except Exception:
            rec = None
        cache = (rec or {}).get("cited_by_cache") if rec else None
        if cache and (cache.get("recent") or cache.get("cited")):
            self._render_cited_by(
                status, list_box,
                cache.get("recent") or [],
                cache.get("cited") or [],
                from_cache=True,
                fetched_iso=cache.get("fetched"))
            return

        status.set_text("Loading…")
        refresh_btn.set_sensitive(False)
        threading.Thread(target=_fetch, daemon=True).start()

    def _after_cited_by_fetch(self, status, list_box, refresh_btn,
                              recent, cited, fetched_iso):
        refresh_btn.set_sensitive(True)
        self._render_cited_by(status, list_box, recent, cited,
                              from_cache=False, fetched_iso=fetched_iso)
        return False

    def _render_cited_by(self, status, list_box, recent, cited,
                         from_cache=False, fetched_iso=None):
        if not recent and not cited:
            status.set_text("No citing papers found.")
            return
        if from_cache and fetched_iso:
            ago = self._cache_age_str(fetched_iso)
            if ago:
                status.set_markup(
                    "<small><span alpha='65%'>cached {}</span></small>".format(ago))
            else:
                status.set_visible(False)
        else:
            status.set_visible(False)
        existing = self._existing_dois_set()

        def _section_header(text):
            lbl = Gtk.Label(xalign=0.0)
            lbl.set_markup(
                "<b>{}</b>".format(GLib.markup_escape_text(text)))
            lbl.set_margin_top(4)
            return lbl

        if recent:
            list_box.append(
                _section_header("Most recent ({})".format(len(recent))))
            for w in recent:
                list_box.append(
                    self._build_related_row(
                        w, existing,
                        prefer_date=True, show_citations=True))
        if cited:
            hdr = _section_header("Most cited ({})".format(len(cited)))
            hdr.set_margin_top(12)
            list_box.append(hdr)
            for w in cited:
                list_box.append(
                    self._build_related_row(
                        w, existing,
                        prefer_date=False, show_citations=True))

    def _open_related_popover(self, anchor_widget, row):
        """Show OpenAlex's related_works for this paper. Fetches in a
        background thread so the UI doesn't freeze."""
        pop = Gtk.Popover()
        pop.set_parent(anchor_widget)
        pop.set_has_arrow(True)
        pop.set_size_request(560, 500)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_start(10)
        outer.set_margin_end(10)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        header = Gtk.Label()
        header.set_markup(
            "<b>Related works</b>  "
            "<span size='small' alpha='65%'>(OpenAlex similarity)</span>")
        header.set_halign(Gtk.Align.START)
        outer.append(header)

        status = Gtk.Label(label="Loading…")
        status.set_halign(Gtk.Align.START)
        outer.append(status)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        scrolled.set_child(list_box)
        outer.append(scrolled)

        pop.set_child(outer)
        pop.popup()

        doi = row["doi"]

        def _fetch():
            rels = metrics.fetch_related_works(doi=doi, limit=12)
            GLib.idle_add(self._fill_related_popover,
                          status, list_box, rels)

        threading.Thread(target=_fetch, daemon=True).start()

    def _fill_related_popover(self, status, list_box, rels):
        if not rels:
            status.set_text("No related works found.")
            return False
        status.set_text("{} works".format(len(rels)))
        existing = self._existing_dois_set()
        for r in rels:
            list_box.append(self._build_related_row(r, existing))
        return False

    def _existing_dois_set(self):
        out = set()
        try:
            cur = self.conn.execute(
                "SELECT doi FROM papers "
                "WHERE doi IS NOT NULL AND doi <> ''")
            for row in cur:
                d = (row[0] or "").lower()
                if d:
                    out.add(d)
        except Exception:
            pass
        return out

    def _build_related_row(self, r, existing_dois,
                           prefer_date=False, show_citations=False):
        """One OpenAlex-result row used by both the Related-works
        and Cited-by popovers: title (bold) on top; first author →
        last author · date · journal · cited Nx underneath; DOI button
        and in-library chip to the right.

        `prefer_date`: when True and `r["publication_date"]` is set,
        show the full date (`2024-09-12`) rather than just the year.
        `show_citations`: when True, append `cited Nx` to the meta
        line if `r["citations"]` > 0."""
        frame = Gtk.Frame()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info.set_hexpand(True)

        title_lbl = Gtk.Label(xalign=0.0)
        title_lbl.set_wrap(True)
        title_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title_lbl.set_max_width_chars(70)
        # Match the main-window card title styling (theme-aware tint).
        title_lbl.set_markup("<span foreground='{}'><b>{}</b></span>".format(
            _title_color(self),
            safe_pango_markup(r.get("title") or "(untitled)")))
        info.append(title_lbl)

        # The author part of the meta line is kept separate so it can
        # be made the click target: a search result is often a way of
        # finding a *person*, and without this the only route to an
        # author's page runs through importing a paper nobody wanted.
        # It stays inside the one meta line rather than taking a line
        # of its own, because a line per row is a row fewer on screen
        # both here and in the popovers this builds.
        author_bit = None
        fa = r.get("first_author")
        la = r.get("last_author")
        if fa and la and fa != la:
            author_bit = "{} → {}".format(fa, la)
        elif fa:
            author_bit = fa
        meta_bits = []
        if prefer_date and r.get("publication_date"):
            meta_bits.append(r["publication_date"])
        elif r.get("year"):
            meta_bits.append(str(r["year"]))
        if r.get("journal"):
            meta_bits.append(r["journal"])
        if show_citations and r.get("citations"):
            meta_bits.append("cited {}×".format(r["citations"]))
        # Only authorships we could actually open a page for. A name
        # with no identifier behind it would underline as a link and
        # then refuse, which is worse than printing it plainly.
        authorships = [a for a in (r.get("authorships") or [])
                       if a.get("openalex_id") or a.get("orcid")]
        if author_bit or meta_bits:
            parts = []
            if author_bit:
                if authorships:
                    parts.append(
                        "<span underline='single'>{}</span>".format(
                            GLib.markup_escape_text(author_bit)))
                else:
                    parts.append(GLib.markup_escape_text(author_bit))
            parts.extend(GLib.markup_escape_text(b) for b in meta_bits)
            text = "  ·  ".join(parts)
            if authorships:
                # "first → last" hides the middle of the list, so say
                # how many are behind the caret rather than let the
                # popover be a surprise.
                text += GLib.markup_escape_text(
                    "   ({} authors)  ▾".format(len(authorships))
                    if len(authorships) > 2 else "  ▾")
            meta = Gtk.Label(xalign=0.0)
            meta.set_wrap(True)
            meta.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            meta.set_max_width_chars(70)
            meta.set_markup(
                "<small><span alpha='75%'>{}</span></small>".format(text))
            if authorships:
                _install_inline_link_css()
                auth_btn = Gtk.Button()
                auth_btn.add_css_class("flat")
                auth_btn.add_css_class(_INLINE_LINK_CLASS)
                auth_btn.set_has_frame(False)
                auth_btn.set_halign(Gtk.Align.START)
                auth_btn.set_tooltip_text(
                    "Full author list — each name opens that author's "
                    "page")
                auth_btn.set_child(meta)
                auth_btn.connect(
                    "clicked",
                    lambda b, a=authorships:
                        self._open_authors_popover_for(b, a))
                info.append(auth_btn)
            else:
                info.append(meta)
        box.append(info)

        # Right side: in-library tag (when applicable), OA chip
        # (when known to be Open Access), DOI button.
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        right.set_valign(Gtk.Align.CENTER)

        # Open-access chip — the same one the cards use, so a paper
        # reads the same in a popover as it does in the library.
        # Cited-by and Related works now fetch `open_access` with the
        # rest of the row (one request, two more fields); References
        # does not yet, so its rows stay bare. The status is the
        # useful part: Gold/Hybrid mean the publisher's own copy is
        # free, Green only that a repository holds one — often the
        # accepted manuscript, not the version of record.
        oa_chip = make_oa_chip(r.get("is_oa"), r.get("oa_status"))
        if oa_chip is not None:
            if r.get("oa_url"):
                oa_chip.get_child().set_tooltip_text(
                    "Open access ({}) — {}".format(
                        r.get("oa_status") or "status unknown",
                        r["oa_url"]))
            oa_chip.set_halign(Gtk.Align.END)
            right.append(oa_chip)

        doi = (r.get("doi") or "").lower()
        if doi and doi in existing_dois:
            in_lib = Gtk.Label()
            in_lib.set_markup(
                '<span foreground="#33aa33" weight="bold">'
                '<small>✓ in library</small></span>')
            in_lib.set_tooltip_text("Already in your library — "
                                    "click to filter")
            in_lib_btn = Gtk.Button()
            in_lib_btn.add_css_class("flat")
            in_lib_btn.set_child(in_lib)
            in_lib_btn.connect(
                "clicked",
                lambda _b, d=doi: self._navigate_to_doi(d))
            right.append(in_lib_btn)
        if r.get("doi"):
            doi_btn = Gtk.Button(label="DOI")
            doi_btn.add_css_class("flat")
            doi_btn.set_tooltip_text("https://doi.org/" + r["doi"])
            doi_btn.connect(
                "clicked",
                lambda _b, d=r["doi"]:
                    self._open_uri_external("https://doi.org/" + d))
            right.append(doi_btn)
        box.append(right)

        frame.set_child(box)
        return frame

    def _open_authors_popover(self, anchor_widget, row):
        """Show a popover anchored to the card's author line, listing
        every author with click-to-filter and (when ORCID known) a
        'find more by this author' button."""
        try:
            authorships = json.loads(row["authorships_json"] or "[]")
        except (TypeError, ValueError):
            authorships = []
        try:
            flat = json.loads(row["authors_json"] or "[]")
        except (TypeError, ValueError):
            flat = []
        # Authors present only in the flat (usually PDF-extracted)
        # list get shown too, marked "scraped": OpenAlex records are
        # sometimes truncated (one author on a five-author paper), and
        # silently dropping the scraped names would hide real people.
        # Surname matching, not full-name: "Julie Thompson" (OpenAlex)
        # and "Julie D. Thompson" (extracted) are the same person.
        def _surname(n):
            parts = (n or "").strip().split()
            return parts[-1].casefold() if parts else ""
        known = {_surname(a.get("name")) for a in authorships}
        for n in flat:
            if _surname(n) and _surname(n) not in known:
                authorships.append({"name": n, "scraped": True})

        self._open_authors_popover_for(anchor_widget, authorships)

    def _open_authors_popover_for(self, anchor_widget, authorships):
        """The same popover over a plain list of authorship dicts.

        Split out from `_open_authors_popover`, which reads a library
        row, because the rows in the Discover window and in the
        Related-works and Cited-by popovers have authorships and no
        database row behind them — and the right answer there is this
        popover, not a different one: same gesture, same list, same
        destination. Everything below was already generic over the
        list; only the reading of `authorships_json` was not."""
        pop = Gtk.Popover()
        pop.set_parent(anchor_widget)
        pop.set_has_arrow(True)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.set_margin_start(12)
        outer.set_margin_end(12)
        outer.set_margin_top(10)
        outer.set_margin_bottom(10)

        title = Gtk.Label()
        title.set_markup("<b>Authors</b>  <small>({})</small>".format(len(authorships)))
        title.set_halign(Gtk.Align.START)
        outer.append(title)

        if any(a.get("scraped") for a in authorships):
            legend = Gtk.Label()
            legend.set_markup(
                "<small><i><span alpha='65%'>greyed: as printed in "
                "the PDF — no OpenAlex authorship record"
                "</span></i></small>")
            legend.set_halign(Gtk.Align.START)
            outer.append(legend)

        if not authorships:
            empty = Gtk.Label(label="(no authors)")
            empty.set_halign(Gtk.Align.START)
            outer.append(empty)
        else:
            grid = Gtk.Grid()
            grid.set_column_spacing(8)
            grid.set_row_spacing(2)
            for i, a in enumerate(authorships):
                self._build_author_row(grid, i, a, pop)
            # Author lists can run to tens or even hundreds of names
            # (consortium papers). A popover taller than the screen
            # silently fails to display on macOS Gtk4, so cap the height
            # and let the user scroll inside.
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER,
                                Gtk.PolicyType.AUTOMATIC)
            scroller.set_propagate_natural_height(True)
            scroller.set_propagate_natural_width(True)
            scroller.set_max_content_height(500)
            scroller.set_min_content_width(320)
            scroller.set_child(grid)
            outer.append(scroller)

        pop.set_child(outer)
        pop.popup()

    # Scaled author photos, keyed by trail key. The popover is
    # rebuilt on every open and the same authors recur across cards,
    # so decoding a 512px PNG each time would be paid repeatedly for
    # an image drawn at 22px.
    _AVATAR_PX = 22
    _avatar_textures = {}

    def _author_avatar(self, authorship):
        """A small photo for authors who have one, blank space for
        everyone else.

        Deliberately not `Adw.Avatar`: its initials disc would give
        every author a mark, and the value here is that most rows
        have nothing. A photo exists only because someone went and
        found one, so it means "I care about this person" — in a
        fifty-name list that makes it a scanning aid, and sparseness
        is the whole point. The column keeps its width either way so
        the names stay aligned."""
        holder = Gtk.Box()
        holder.set_size_request(self._AVATAR_PX, -1)
        holder.set_valign(Gtk.Align.START)
        holder.set_margin_end(6)

        key = index.author_trail_key(authorship)
        if not key:
            return holder          # no identifier: never has a photo
        texture = self._avatar_textures.get(key)
        if texture is None:
            path = author_image.image_path(authorship)
            if not path or not os.path.isfile(path):
                return holder
            try:
                texture = Gdk.Texture.new_from_filename(path)
            except Exception:
                return holder
            self._avatar_textures[key] = texture

        # Adw.Avatar for the platform's round crop — no CSS provider
        # needed, and its initials fallback can never fire because
        # this branch is only reached when a photo exists.
        pic = Adw.Avatar(size=self._AVATAR_PX, show_initials=False)
        pic.set_custom_image(texture)
        pic.set_tooltip_text(
            "{} — you have a photo for this author".format(
                authorship.get("name") or "This author"))
        holder.append(pic)
        return holder

    def _build_author_row(self, grid, idx, authorship, popover):
        name = authorship.get("name") or "(unknown)"
        position = (authorship.get("position") or "").lower()
        orcid = authorship.get("orcid")
        institution = authorship.get("institution")

        # Each author occupies two grid rows: the first carries the name
        # button + position label + filter button; the second carries
        # the institution underneath. This keeps each author's
        # affiliation visually attached to that author.
        name_row = idx * 2
        inst_row = idx * 2 + 1

        # Name button: click → this author in the Authors window
        # (the graceful no-identifier message inside
        # _find_more_by_author covers scraped/unmatched names).
        name_btn = Gtk.Button(label=name)
        name_btn.add_css_class("flat")
        name_btn.set_halign(Gtk.Align.START)
        name_btn.set_hexpand(True)
        tip = "Show this author in the Authors window"
        if orcid:
            tip += "\nORCID: " + orcid
        name_btn.set_tooltip_text(tip)
        if authorship.get("scraped"):
            # Scraped-only name: greyed italic, and an honest tooltip.
            lbl = Gtk.Label()
            lbl.set_markup("<i><span alpha='55%'>{}</span></i>".format(
                GLib.markup_escape_text(name)))
            name_btn.set_child(lbl)
            name_btn.set_tooltip_text(
                "As printed in the PDF — not (yet) matched to an "
                "OpenAlex authorship record.")
        name_btn.connect(
            "clicked",
            lambda _b, a=authorship: self._find_more_by_author(a, popover))
        grid.attach(self._author_avatar(authorship), 0, name_row, 1, 2)
        grid.attach(name_btn, 1, name_row, 1, 1)

        # Position marker (subtle): "first" / "last" only.
        if position in ("first", "last"):
            pos_lbl = Gtk.Label()
            pos_lbl.set_markup("<small><i>{}</i></small>".format(position))
            pos_lbl.set_halign(Gtk.Align.START)
            grid.attach(pos_lbl, 2, name_row, 1, 1)

        # Filter button: click → set search to the surname, FTS picks
        # up. Works for every author, matched or not.
        filter_btn = Gtk.Button.new_from_icon_name("view-filter-symbolic")
        filter_btn.set_tooltip_text("Filter library by this author")
        filter_btn.add_css_class("flat")
        # Keep the icon clear of the popover's scrollbar — without
        # this it overlaps and the click target shrinks.
        filter_btn.set_margin_end(10)
        filter_btn.connect(
            "clicked",
            lambda _b, n=name: self._filter_by_author(n, popover))
        grid.attach(filter_btn, 3, name_row, 1, 1)

        # Institution directly under the name, in small grey text.
        if institution:
            inst_lbl = Gtk.Label()
            inst_lbl.set_markup(
                "<small><span foreground='#888888'>{}</span></small>".format(
                    GLib.markup_escape_text(institution)))
            inst_lbl.set_halign(Gtk.Align.START)
            inst_lbl.set_margin_start(12)
            inst_lbl.set_margin_bottom(2)
            grid.attach(inst_lbl, 1, inst_row, 3, 1)

    def _filter_by_author(self, name, popover):
        # Use the surname (last whitespace-separated token); FTS prefix
        # matching means partial surnames still match.
        parts = (name or "").strip().split()
        query = parts[-1] if parts else (name or "")
        # Reveal the search bar so the active filter is visible (and
        # clearable) rather than silently narrowing the list.
        self.search_bar.set_search_mode(True)
        self._set_search_query(query)
        if popover is not None:
            popover.popdown()

    def _find_more_by_author(self, authorship, popover):
        if popover is not None:
            popover.popdown()
        if not (authorship.get("orcid") or authorship.get("openalex_id")):
            self.status.set_text(
                "No ORCID / OpenAlex ID for {}".format(
                    authorship.get("name") or "this author"))
            return
        author_works.open_window(self, self.conn, authorship)

    # --- Mark labels (user-assigned meanings for the four colours) ---

    _MARK_FALLBACK_NAMES = {
        "red": "Red", "orange": "Orange", "green": "Green", "cyan": "Cyan",
    }

    def _build_mark_filter_dd(self):
        """Build the toolbar's mark-filter dropdown using the current
        self.mark_labels for display strings."""
        items = [("All marks", None)]
        for c in ("red", "orange", "green", "cyan"):
            items.append((
                marks_config.display_for(c, self._MARK_FALLBACK_NAMES[c],
                                         self.mark_labels),
                _MARK_COLORS[c],
            ))
        items.append(("Unmarked", None))
        dd = make_mark_dropdown(items)
        dd.set_tooltip_text("Filter by Mark")
        dd.connect("notify::selected", self._on_mark_filter_changed)
        return dd

    # --- Sort dropdown + direction toggle ------------------------------

    def _build_sort_key_dd(self):
        sl = Gtk.StringList()
        for _key, label in self._SORT_KEY_VALUES:
            sl.append(label)
        dd = Gtk.DropDown(model=sl)
        # Restore the last-used sort key from the prefs file
        # (default: added_date / index 0). Set BEFORE connect so
        # the restore doesn't fire a spurious notify::selected and
        # trigger a no-op reload.
        stored = prefs.load().get("sort_key")
        stored_idx = 0
        if stored:
            for i, (k, _label) in enumerate(self._SORT_KEY_VALUES):
                if k == stored:
                    stored_idx = i
                    break
        dd.set_selected(stored_idx)
        dd.set_tooltip_text("Sort by")
        dd.connect("notify::selected", self._on_sort_changed)
        return dd

    def _build_sort_dir_btn(self):
        btn = Gtk.ToggleButton()
        # Active = DESC (matches the icon). Restore from prefs;
        # default DESC keeps newly-imported papers at row 0.
        stored = prefs.load().get("sort_direction")
        is_desc = (stored != "ASC")  # treat anything not 'ASC' as DESC
        btn.set_active(is_desc)
        btn.set_icon_name(
            "view-sort-descending-symbolic" if is_desc
            else "view-sort-ascending-symbolic")
        btn.set_tooltip_text(
            "Descending (click for ascending)" if is_desc
            else "Ascending (click for descending)")
        btn.connect("toggled", self._on_sort_dir_toggled)
        return btn

    def _current_sort(self):
        idx = self.sort_key_dd.get_selected()
        if idx < 0 or idx >= len(self._SORT_KEY_VALUES):
            idx = 0
        key = self._SORT_KEY_VALUES[idx][0]
        direction = "DESC" if self.sort_dir_btn.get_active() else "ASC"
        return key, direction

    def _persist_sort_choice(self):
        """Stash the current sort key + direction into the prefs
        file. Best-effort — failure to write doesn't matter for
        this session, the choice is already in-memory."""
        key, direction = self._current_sort()
        try:
            data = prefs.load()
            data["sort_key"] = key
            data["sort_direction"] = direction
            prefs.save(data)
        except Exception as e:
            print("prefs: could not persist sort choice:", e)

    def _on_sort_changed(self, _dd, _pspec):
        self._persist_sort_choice()
        self._reload(self.search.get_text() or None)

    def _on_sort_dir_toggled(self, btn):
        if btn.get_active():
            btn.set_icon_name("view-sort-descending-symbolic")
            btn.set_tooltip_text("Descending (click for ascending)")
        else:
            btn.set_icon_name("view-sort-ascending-symbolic")
            btn.set_tooltip_text("Ascending (click for descending)")
        self._persist_sort_choice()
        self._reload(self.search.get_text() or None)

    def _refresh_mark_filter_dd(self):
        """Rebuild the dropdown after labels change. Lives in the
        HeaderBar's pack_end stack — we swap the widget in place by
        unparenting/re-packing."""
        old = self.mark_filter_dd
        selected = old.get_selected()
        new_dd = self._build_mark_filter_dd()
        new_dd.set_selected(selected)
        parent = old.get_parent()
        if parent is not None and hasattr(parent, "remove"):
            parent.remove(old)
        if parent is not None and isinstance(parent, Adw.HeaderBar):
            parent.pack_end(new_dd)
            # The new widget appears at the rightmost end; we want it
            # to sit where the old one did. The simplest fix: also
            # repack the rightmost siblings so the order is restored.
            # In practice this dropdown sits between the search toggle
            # and the hamburger menu, both of which were packed earlier
            # — so a fresh pack_end places `new_dd` to the LEFT of the
            # already-packed siblings. That visually re-creates the
            # original ordering. (Adw.HeaderBar has no insert-at-index.)
        self.mark_filter_dd = new_dd

    def _open_discover(self, _btn):
        discover.open_window(self, self.conn)

    def _open_subscriptions(self, _btn):
        feed_window.open_window(self, self.conn)

    def _open_log(self, _btn):
        """Help → Show Log. The file is written by `applog` from the
        first line of `main`; this is the half the user can reach."""
        log_window.open_window(self)

    def _open_authors(self, _btn):
        author_works.open_trail_window(self, self.conn)

    # ---- First run -------------------------------------------------

    def _build_welcome_page(self):
        """The first thing a new user sees: where should the library
        live?

        One folder, not "catalogues" — someone on their first run does
        not know what a catalogue is, and Preferences is where the
        second one comes from. One click for the person who doesn't
        care (the default is the suggested action), a real choice for
        the person who does.

        Under Flatpak the choice is more than a preference: it is what
        the sandbox will let the application open. So the sandbox's
        own account of what it can reach goes on the page, rather than
        being discovered later as a file that "isn't there"."""
        page = Adw.StatusPage()
        page.set_icon_name("io.github.pemsley.Alexandria")
        page.set_title("Welcome to Alexandria")

        # Adw.StatusPage's description label renders Pango, so the
        # folder can be set in <tt> — in the middle of a sentence a
        # path reads as prose, and in a monospace face it reads as a
        # thing on disk.
        default_root = self.library_root
        body = ("Alexandria keeps your PDFs in your own folder, "
                "with a JSON file of metadata next to each one."
                "\n\n"
                "Suggested folder:\n{}".format(
                    sandbox.as_path_markup(default_root)))
        summary = sandbox.access_summary(markup=True)
        if summary:
            body += "\n\n" + summary
        page.set_description(body)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        buttons.set_halign(Gtk.Align.CENTER)

        use_btn = Gtk.Button(label="Use This Folder")
        use_btn.add_css_class("suggested-action")
        use_btn.add_css_class("pill")
        use_btn.connect("clicked", self._on_welcome_use_default)
        buttons.append(use_btn)

        other_btn = Gtk.Button(label="Choose Another Folder…")
        other_btn.add_css_class("pill")
        other_btn.connect("clicked", self._on_welcome_choose_other)
        buttons.append(other_btn)

        page.set_child(buttons)
        return page

    def _on_welcome_use_default(self, _btn):
        # The default root is already this catalogue's, so there is
        # nothing to move — just make it and get out of the way.
        try:
            os.makedirs(self.library_root, exist_ok=True)
        except OSError as exc:
            self.status.set_text("Could not create {}: {}".format(
                self.library_root, exc))
            return
        self._finish_welcome()

    def _on_welcome_choose_other(self, _btn):
        fd = Gtk.FileDialog()
        fd.set_title("Choose PDF Folder")
        # Under Flatpak this runs the FileChooser portal, which grants
        # access to whatever is picked — including folders the
        # manifest never named.
        fd.set_initial_folder(Gio.File.new_for_path(
            os.path.dirname(self.library_root) or self.library_root))

        def _chosen(dialog, result):
            try:
                folder = dialog.select_folder_finish(result)
            except GLib.Error:
                return              # cancelled: the page stays
            if folder is None:
                return
            if self._apply_library_root(folder.get_path()):
                self._finish_welcome()

        fd.select_folder(self, None, _chosen)

    def _finish_welcome(self):
        """Answered. Record it and show the library."""
        try:
            prefs.mark_library_root_chosen()
        except Exception as exc:
            # Not fatal: the worst case is being asked again next
            # launch, which is better than refusing to start.
            print("[prefs] could not record the library choice:", exc,
                  file=sys.stderr)
        self._content_stack.set_visible_child_name("library")
        self._reload(None)

    def _apply_library_root(self, new_path):
        """Point this catalogue at `new_path`: save it, create it,
        move the watcher over, reload. Returns True on success.

        Shared by Preferences → PDF Folder and by the first-run
        welcome page, which are the same operation asked at two
        different moments."""
        if not new_path:
            return False
        # Update the current catalogue's library_root in the saved
        # list, and the legacy top-level key (so pre-catalogue config
        # consumers still find it).
        self.library_root = new_path
        self.catalogue["library_root"] = new_path
        data = prefs.load()
        data["library_root"] = new_path
        cats = list(prefs.get_catalogues())
        for c in cats:
            if c["name"] == self.catalogue["name"]:
                c["library_root"] = new_path
        data["catalogues"] = cats
        try:
            prefs.save(data)
        except Exception as exc:
            self.status.set_text("Saving preferences failed: " + str(exc))
            return False
        try:
            os.makedirs(new_path, exist_ok=True)
        except OSError as exc:
            # Under a sandbox this is where an ungranted folder shows
            # up, and "permission denied" alone does not explain why.
            self.status.set_text("Could not use that folder: {}{}".format(
                exc, "" if sandbox.can_access(new_path)
                else " — " + sandbox.access_summary()))
            return False
        try:
            self.library_watcher.stop()
        except Exception:
            pass
        self.library_watcher = watcher_mod.LibraryWatcher(
            self._db_path, self.library_root,
            on_change_cb=self._on_watcher_change,
            on_import_start_cb=self._on_import_start,
            on_import_progress_cb=self._on_import_progress,
            on_sidecar_rejected_cb=self._on_sidecar_rejected,
            skip_roots=self._other_catalogue_roots())
        self.library_watcher.start()
        self._reload(self.search.get_text() or None)
        return True

    def _open_preferences(self, _btn):
        dlg = Adw.PreferencesDialog()
        dlg.set_title("Preferences")

        page = Adw.PreferencesPage()
        dlg.add(page)

        # ── Library ──────────────────────────────────────────────────────
        lib_group = Adw.PreferencesGroup()
        lib_group.set_title("Library")
        lib_group.set_description("Where your PDF files are stored")
        page.add(lib_group)

        lib_row = Adw.ActionRow()
        lib_row.set_title("PDF Folder")
        lib_row.set_subtitle(self.library_root)
        lib_row.set_subtitle_selectable(True)
        choose_btn = Gtk.Button(label="Choose…")
        choose_btn.set_valign(Gtk.Align.CENTER)
        choose_btn.add_css_class("flat")
        lib_row.add_suffix(choose_btn)
        lib_row.set_activatable_widget(choose_btn)
        lib_group.add(lib_row)

        def _on_lib_folder_chosen(fd, result):
            try:
                folder = fd.select_folder_finish(result)
            except GLib.Error:
                return
            if folder is None:
                return
            new_path = folder.get_path()
            if not new_path:
                return
            if self._apply_library_root(new_path):
                lib_row.set_subtitle(new_path)

        def _on_choose_lib(_b):
            fd = Gtk.FileDialog()
            fd.set_title("Choose PDF Folder")
            fd.set_initial_folder(Gio.File.new_for_path(self.library_root))
            fd.select_folder(self, None, _on_lib_folder_chosen)

        choose_btn.connect("clicked", _on_choose_lib)

        # ── Mark labels ──────────────────────────────────────────────────
        marks_group = Adw.PreferencesGroup()
        marks_group.set_title("Mark Labels")
        marks_group.set_description(
            "Give each mark colour a meaning, "
            "e.g. “Must Read” or “My papers”. "
            "Leave blank to show the colour name only.")
        # ── Online services ───────────────────────────────────────────
        net_group = Adw.PreferencesGroup()
        net_group.set_title("Online services")
        net_group.set_description(
            "OpenAlex and CrossRef ask for a contact address so they "
            "can get in touch about unusual traffic, and give politer "
            "rate limits to requests that carry one. Unpaywall "
            "requires one — without it, Alexandria will not look "
            "there for open-access PDFs.\n"
            "An OpenAlex API key is free from "
            "openalex.org/settings/api. It gives you a private daily "
            "budget; without one you draw on the pool that every "
            "unkeyed copy shares, which runs out.")
        email_row = Adw.EntryRow()
        email_row.set_title("Contact email")
        email_row.set_text(prefs.get_contact_email())

        def _save_email(row, *_a):
            prefs.set_contact_email(row.get_text())
            # Rebind what the API modules captured at import time.
            metrics.OPENALEX_MAILTO = identity.contact_email()
            metrics.OPENALEX_UA = identity.user_agent()
            metrics.CROSSREF_UA = identity.user_agent()
            metrics.EUROPEPMC_UA = identity.user_agent()

        email_row.connect("apply", _save_email)
        email_row.connect("changed", _save_email)
        net_group.add(email_row)

        # Masked, as the platform masks a secret — with the caveat
        # that it is stored in config.json as plain text either way,
        # so this is shoulder-surfing cover and nothing more.
        key_row = Adw.PasswordEntryRow()
        key_row.set_title("OpenAlex API key")
        key_row.set_text(prefs.get_openalex_api_key())

        def _save_key(row, *_a):
            key = (row.get_text() or "").strip()
            prefs.set_openalex_api_key(key)
            # Takes effect at once rather than at the next start, and
            # `metrics` also releases the breaker an auth failure
            # tripped — so a key pasted in response to "OpenAlex
            # rejected our key" is tried straight away.
            metrics.set_openalex_api_key(key)

        if os.environ.get("ALEXANDRIA_OPENALEX_API_KEY"):
            # The env var wins inside `metrics`, so anything typed
            # here would be saved and then ignored. Say so instead of
            # offering a box that does nothing.
            key_row.set_sensitive(False)
            key_row.set_tooltip_text(
                "Overridden by the ALEXANDRIA_OPENALEX_API_KEY "
                "environment variable, which takes precedence.")
        else:
            key_row.connect("apply", _save_key)
            key_row.connect("changed", _save_key)
        net_group.add(key_row)
        page.add(net_group)

        page.add(marks_group)

        mark_entries = {}
        for color in ("red", "orange", "green", "cyan"):
            row = Adw.EntryRow()
            row.set_title(self._MARK_FALLBACK_NAMES[color])
            row.set_text(self.mark_labels.get(color, "") or "")
            dot = Gtk.Label()
            dot.set_markup(
                '<span foreground="{}"><b>●</b></span>'.format(
                    _MARK_COLORS[color]))
            row.add_prefix(dot)
            marks_group.add(row)
            mark_entries[color] = row

        # ── Live BibTeX ──────────────────────────────────────────────
        bib_group = Adw.PreferencesGroup()
        bib_group.set_title("Live BibTeX")
        bib_group.set_description(
            "Keep a .bib file in step with your library, so a LaTeX "
            "document can cite straight from it without an export "
            "first. Alexandria rewrites the whole file whenever a "
            "paper is added, edited or removed — so anything you type "
            "into it yourself will be lost.")
        page.add(bib_group)

        bib_row = Adw.ActionRow()
        bib_row.set_title("BibTeX file")
        bib_row.set_subtitle_selectable(True)

        def _show_bib_path():
            path = bibtex_live.get_path()
            bib_row.set_subtitle(path or "Off — no file chosen")

        _show_bib_path()

        bib_clear_btn = Gtk.Button(label="Turn off")
        bib_clear_btn.set_valign(Gtk.Align.CENTER)
        bib_clear_btn.add_css_class("flat")
        bib_clear_btn.set_visible(bool(bibtex_live.get_path()))
        bib_choose_btn = Gtk.Button(label="Choose…")
        bib_choose_btn.set_valign(Gtk.Align.CENTER)
        bib_choose_btn.add_css_class("flat")
        bib_row.add_suffix(bib_clear_btn)
        bib_row.add_suffix(bib_choose_btn)
        bib_row.set_activatable_widget(bib_choose_btn)
        bib_group.add(bib_row)

        def _adopt_bib_path(path):
            bibtex_live.set_path(path)
            _show_bib_path()
            bib_clear_btn.set_visible(True)
            self._bib_live_start_timer()
            # Write it now rather than at the next import: the point
            # of choosing the file is to have a usable bibliography,
            # and an empty one until the next paper arrives would look
            # like the setting had not taken.
            #
            # `allow_foreign`: getting here past the dialog below is
            # the user saying yes to replacing whatever is in the
            # file, and this is the write they said yes to. Every
            # later one finds our own header and needs no permission.
            self._start_bib_live_sync(allow_foreign=True)

        def _on_bib_file_chosen(fd, result):
            try:
                f = fd.save_finish(result)
            except GLib.Error:
                return
            if f is None:
                return
            path = f.get_path()
            if not path:
                return
            if not path.lower().endswith(".bib"):
                path += ".bib"
            if bibtex_live.is_foreign(path):
                # Somebody's hand-written bibliography. The first
                # sync would destroy it, so make that a decision
                # rather than a surprise.
                confirm = Adw.AlertDialog()
                confirm.set_heading("Overwrite this file?")
                confirm.set_body(
                    "{} already has BibTeX in it that Alexandria did "
                    "not write. Choosing it means that content is "
                    "replaced by your library, now and every time the "
                    "library changes.".format(os.path.basename(path)))
                confirm.add_response("cancel", "Cancel")
                confirm.add_response("overwrite", "Overwrite")
                confirm.set_response_appearance(
                    "overwrite", Adw.ResponseAppearance.DESTRUCTIVE)
                confirm.set_default_response("cancel")
                confirm.set_close_response("cancel")
                confirm.connect(
                    "response",
                    lambda _d, resp: (_adopt_bib_path(path)
                                      if resp == "overwrite" else None))
                confirm.present(dlg)
                return
            _adopt_bib_path(path)

        def _on_choose_bib(_b):
            fd = Gtk.FileDialog()
            fd.set_title("Choose BibTeX file to keep up to date")
            current = bibtex_live.get_path()
            if current:
                fd.set_initial_name(os.path.basename(current))
                folder = os.path.dirname(current)
                if folder and os.path.isdir(folder):
                    fd.set_initial_folder(Gio.File.new_for_path(folder))
            else:
                fd.set_initial_name("library.bib")
            bib_filter = Gtk.FileFilter()
            bib_filter.set_name("BibTeX (*.bib)")
            bib_filter.add_pattern("*.bib")
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(bib_filter)
            fd.set_filters(filters)
            fd.set_default_filter(bib_filter)
            # `save`, not `open`: the usual case is naming a .bib
            # that does not exist yet, next to a .tex that does.
            fd.save(self, None, _on_bib_file_chosen)

        def _on_clear_bib(_b):
            # The file itself stays — it is in the user's project and
            # their LaTeX may still be citing it. We only stop
            # rewriting it.
            bibtex_live.set_path("")
            _show_bib_path()
            bib_clear_btn.set_visible(False)
            self._bib_live_stop_timer()
            # So a complaint about the old file does not outlive it.
            self._bib_live_last_error = None

        bib_choose_btn.connect("clicked", _on_choose_bib)
        bib_clear_btn.connect("clicked", _on_clear_bib)

        # ── Annotations ─────────────────────────────────────────────
        ann_group = Adw.PreferencesGroup()
        ann_group.set_title("Annotations")
        ann_group.set_description(
            "Display name shown on the highlights / comments you "
            "make. Existing comments aren't rewritten — only new "
            "ones use this name. Leave blank to fall back to your "
            "OS username.")
        page.add(ann_group)

        ann_row = Adw.EntryRow()
        ann_row.set_title("Comment author")
        ann_row.set_text((prefs.load().get("comment_author") or ""))
        ann_group.add(ann_row)

        def _on_dialog_closed(_d):
            new_labels = {c: mark_entries[c].get_text().strip()
                          for c in ("red", "orange", "green", "cyan")}
            if new_labels != self.mark_labels:
                try:
                    marks_config.save(new_labels)
                except Exception as exc:
                    self.status.set_text(
                        "Saving mark labels failed: " + str(exc))
                else:
                    self.mark_labels = new_labels
                    self._refresh_mark_filter_dd()
                    self._reload(self.search.get_text() or None)

            new_author = ann_row.get_text().strip()
            data = prefs.load()
            old_author = (data.get("comment_author") or "").strip()
            if new_author != old_author:
                if new_author:
                    data["comment_author"] = new_author
                else:
                    data.pop("comment_author", None)
                try:
                    prefs.save(data)
                except Exception as exc:
                    self.status.set_text(
                        "Saving comment-author preference failed: "
                        + str(exc))

        dlg.connect("closed", _on_dialog_closed)
        dlg.present(self)


def _show_db_error_and_quit(app, err):
    """Friendly replacement for the bare sqlite3 traceback when
    `index.open_db()` fails (most often: a stale process is still
    holding the WAL lock). Shows a Gtk.AlertDialog and quits the
    app cleanly when the user dismisses it."""
    import sqlite3 as _sql
    body = (
        "Alexandria can't open its database at:\n"
        "{}\n\n"
        "(The filename contains a 4-character host hash so each "
        "machine has its own private SQLite cache — see "
        "docs/design/database-and-nfs.md.)\n\n"
        "Another Alexandria process on this host may still be "
        "running, or a previous session didn't shut down cleanly "
        "and is still holding the database lock.\n\n"
        "Try closing other Alexandria windows. If that doesn't help, "
        "run this in a terminal and try again:\n"
        "    pkill -f alexandria-browse\n\n"
        "(SQLite said: {})"
    ).format(index.DEFAULT_DB_PATH, err)
    # Mirror to stderr too — terminal users see it without waiting
    # for the dialog dismissal.
    print("Alexandria: cannot open the library database.\n" + body,
          file=sys.stderr)

    dlg = Gtk.AlertDialog()
    dlg.set_modal(True)
    dlg.set_message("Cannot open the library database")
    dlg.set_detail(body)
    dlg.set_buttons(["Quit"])
    dlg.set_default_button(0)
    dlg.set_cancel_button(0)

    def _on_response(d, result):
        try:
            d.choose_finish(result)
        except GLib.Error:
            pass
        app.quit()

    dlg.choose(None, None, _on_response)


def main(argv=None):
    if argv is None:
        argv = sys.argv

    # --light pins the app to light mode (e.g. for screen recording)
    # regardless of the desktop colour-scheme preference.
    force_light = "--light" in argv[1:]

    # Before anything else prints: everything on stdout and stderr is
    # teed into a log file the user can be asked for. Launched from a
    # desktop icon, or from Flathub, the terminal they would otherwise
    # need does not exist.
    applog.start_file_logging()

    # Before anything reads preferences: put a starter config.json on
    # disk if there is none, so the settings that matter are visible to
    # someone who has never opened Preferences. See
    # prefs.ensure_config_file — a first run otherwise leaves no config
    # file at all.
    try:
        if prefs.ensure_config_file():
            print("[prefs] wrote a starter config at {}".format(
                prefs.DEFAULT_PATH))
    except Exception as e:
        print("[prefs] could not write a starter config:", e,
              file=sys.stderr)

    # Authenticate OpenAlex with the user's free API key (from prefs;
    # the env var, if set, wins inside metrics). Without a key OpenAlex
    # throttles hard against the shared common quota — the source of the
    # "used up your OpenAlex allowance" reference-popover message.
    metrics.set_openalex_api_key(prefs.get_openalex_api_key())

    # Author photos used to live inside each library, so switching
    # catalogue appeared to lose them. Move any that are still there
    # into the one shared store. Cheap and idempotent: after the
    # first run there are no per-library directories left to look in.
    try:
        n = author_image.migrate_into_shared_store(
            [c.get("library_root") for c in prefs.get_catalogues()])
        if n:
            print("[author-images] moved {} photo(s) into {}".format(
                n, author_image.images_dir()))
    except Exception as e:
        print("[author-images] migration skipped:", e, file=sys.stderr)

    # Adw.Application initialises libadwaita (theme + dark/light follow
    # the system) and gives us native HeaderBar / Toast support.
    app = Adw.Application(application_id="io.github.pemsley.Alexandria")

    # SQLite cleanup matters here: WAL-mode databases need a
    # graceful close to flip the WAL pointer; otherwise the next
    # launch sees a dirty WAL and (depending on the OS/filesystem)
    # can fail to acquire its lock — the "disk I/O error on
    # launch" symptom documented in the Watcher BACKLOG entry.
    # Each BrowserWindow owns its own conn now (one per catalogue)
    # and closes it via a `close-request` hook; `on_shutdown` is
    # the belt-and-braces fallback for windows that bypassed it.

    def on_activate(app):
        # Follow the system light/dark preference unless --light was
        # given. The card/title colours adapt at render time via
        # Adw.StyleManager.get_dark() (see _title_color / _is_dark),
        # so whichever scheme wins here is honoured throughout.
        if force_light:
            Adw.StyleManager.get_default().set_color_scheme(
                Adw.ColorScheme.FORCE_LIGHT)

        # Register the in-tree `icons/` directory so windows can
        # `set_icon_name("io.github.pemsley.Alexandria")` and pick
        # up our SVG without requiring the user to install it into
        # ~/.local/share/icons. The icon-theme search path expects
        # the standard `<dir>/hicolor/scalable/apps/<name>.svg`
        # layout, which we provide at `icons/hicolor/...`.
        try:
            display = Gdk.Display.get_default()
            if display is not None:
                theme = Gtk.IconTheme.get_for_display(display)
                here = os.path.dirname(os.path.abspath(__file__))
                # Two trees. `../icons` is the source-tree app
                # icon, installed system-wide by the Makefile and
                # *not* package data. `./icons` ships inside the
                # package (see pyproject's package-data) and holds our
                # own symbolic action icons — including
                # edit-rename-symbolic and view-filter-symbolic, which
                # no Adwaita version provides, so the Rename and
                # filter-by-author buttons render as broken squares
                # without it. Registering it here rather than relying
                # on viewer._ensure_bundled_icons: the card buttons
                # need them before any viewer has been opened.
                for rel in (("..", "icons"), ("icons",)):
                    icon_dir = os.path.realpath(os.path.join(here, *rel))
                    if os.path.isdir(icon_dir):
                        theme.add_search_path(icon_dir)
        except Exception as e:
            print("[icon] theme search-path register failed:", e)

        # Open the catalogue the user last had selected. Each
        # BrowserWindow opens its own per-catalogue DB connection
        # and runs the once-per-library migrations inside its
        # constructor (both migrations are idempotent — cheap on
        # already-upgraded libraries). DB open is deferred until
        # after the Adw.Application is up so a failure (typically
        # a stale-lock condition) can surface as a Gtk.AlertDialog
        # rather than a raw sqlite3 traceback.
        try:
            catalogue = prefs.get_catalogue(
                prefs.get_current_catalogue_name())
            win = BrowserWindow(app, catalogue)
        except sqlite3.OperationalError as e:
            _show_db_error_and_quit(app, str(e))
            return
        win.present()

    def on_shutdown(_app):
        # Fires after the last window is destroyed and the main loop
        # is exiting. Each BrowserWindow normally closes its own
        # conn on `close-request`; this is the belt-and-braces pass
        # for windows that bypass that path (e.g. a force-kill).
        # WAL checkpoint before close pushes committed pages into
        # the main DB so the WAL can be safely truncated.
        for win in app.get_windows():
            conn = getattr(win, "conn", None)
            if conn is None:
                continue
            try:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
                conn.close()
            except Exception as e:
                print("shutdown: window conn close failed:", e)

    app.connect("activate", on_activate)
    app.connect("shutdown", on_shutdown)
    return app.run(None)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
