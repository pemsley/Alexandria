"""Extract a paper's bibliography from its PDF using poppler-glib.

v1 scope: numbered references only ([N] or N. style). Returns a list
of {n, text, doi} dicts; the viewer can hit-test [N] markers in the
body and look up the matching entry. Author-year styles ("Smith,
2020") are deliberately out of scope — they're a much messier
problem and best layered on top once the numbered case is solid.

In-text citations like "[9-12]" or "[1, 3, 5-7]" are split into
individual entry numbers by `expand_citation_token`; the
bibliography itself only contains one entry per number, so the
range expansion lives at the lookup layer, not here.
"""

import re

import gi
gi.require_version("Poppler", "0.18")
from gi.repository import Gio, Poppler


# Headers we accept as the start of the bibliography, case-insensitive.
# Each is matched as a stand-alone line (after stripping); section
# numbers like "5. References" are tolerated.
_BIB_HEADERS = (
    "references",
    "bibliography",
    "literature cited",
    "works cited",
    "reference list",
)
_HEADER_RE = re.compile(
    r"^\s*(?:\d+[\.\)]?\s+)?(" + "|".join(_BIB_HEADERS) + r")\s*$",
    re.IGNORECASE)

# The same headers, but run together with the first entry on one
# line: Elsevier's two-column layout yields "REFERENCES14. Cawez, F.,
# …" because the heading and the entry share a y-band. Requiring a
# numbered marker immediately after keeps this from firing on prose
# ("references therein"), and the caller strips the heading so the
# entry underneath is parsed normally.
_HEADER_GLUED_RE = re.compile(
    r"^\s*(?:" + "|".join(_BIB_HEADERS) + r")(?=\d+[\.\)]\s)",
    re.IGNORECASE)

# Sections that legitimately follow the bibliography — stop parsing
# when we see one (so we don't slurp supplementary material).
_END_HEADERS = (
    "appendix",
    "supplementary",
    "supporting information",
    "acknowledgments",
    "acknowledgements",
    "publisher's note",
    "publisher’s note",
    "competing interests",
    "author contributions",
    "data availability",
    "ethics declarations",
)
_END_HEADER_RE = re.compile(
    r"^\s*(?:\d+[\.\)]?\s+)?(" + "|".join(_END_HEADERS) + r")\b",
    re.IGNORECASE)

# Headings that end the list only when they are the whole line: a
# submitted manuscript puts its figure legends and tables after the
# reference list, and "Funding" or "Tables" can open a line of an entry.
_END_HEADING_LINES = (
    r"figure\s+legends",
    r"figure\s+captions",
    r"legends\s+to\s+figures",
    r"figures",
    r"tables",
    r"extended\s+data",
    r"supplementary\s+(?:information|materials?|data|figures|tables)",
    r"supporting\s+information",
    r"appendix",
    r"acknowledg(?:e)?ments",
    r"author\s+contributions",
    r"competing\s+interests",
    r"data\s+availability",
    r"funding",
)
_END_HEADING_LINE_RE = re.compile(
    r"^\s*(?:\d+[\.\)]?\s+)?(?:" + "|".join(_END_HEADING_LINES)
    + r")\s*[.:]?\s*$",
    re.IGNORECASE)

# A figure or table caption at the start of a line: "Figure 1.",
# "Fig. 2:", "Figure S3 |", "Table 1 Data ...", "Extended Data Fig. 4".
# It ends the list only in a line-numbered manuscript, whose legends and
# tables follow the list: in a published paper a float can sit on a
# page of the list, and the references go on after it.
_CAPTION_LINE_RE = re.compile(
    r"^\s*(?:extended\s+data\s+)?(?:fig(?:ure)?\.?|table)\s*S?\d+[a-z]?\b",
    re.IGNORECASE)


def _is_end_heading(text):
    """True when the line `text` is a heading of what follows a
    reference list (in any document)."""
    return bool(_END_HEADER_RE.match(text)
                or _END_HEADING_LINE_RE.match(text))


def _list_goes_on(lines, j, edges):
    """True when a reference marker continuing the list comes after
    line `j` of `lines` (before any end heading): the next number after
    the last one before `j`, or, in a list with no numbers, an
    author-year entry at a column edge. So a reference whose wrapped
    line happens to start "Table 2 of ..." does not end the list."""
    last = None
    for rec in lines[:j]:
        m = _ENTRY_RE.match(rec[1])
        if m:
            last = int(m.group(1) or m.group(2))
    for rec in lines[j + 1:]:
        if _is_end_heading(rec[1]):
            return False
        if last is not None:
            m = _ENTRY_RE.match(rec[1])
            if m and int(m.group(1) or m.group(2)) == last + 1:
                return True
        elif (_AUTHOR_YEAR_ENTRY_RE.match(rec[1])
              and any(abs(rec[2] - e) <= 10.0 for e in edges)):
            return True
    return False


# A reference that runs on past this is not a reference: whatever was
# taken for its continuation (an unheaded section after the list) is
# dropped, not attached. The line cap applies to line-numbered
# manuscripts only: in a two-column published paper a reference with a
# hundred authors runs to 15 short lines and is still one reference.
_ENTRY_MAX_LINES = 12
_ENTRY_MAX_CHARS = 1200

# A vertical gap this many times the list's usual line pitch is a blank
# line: a wrapped DOI is never joined across one.
_BLANK_LINE_PITCHES = 1.6

# Poppler y (points from the page top) above which a line at the top
# of a page is taken for a running header.
_HEADER_BAND_Y = 50.0

# Running headers / footers that survive into the text stream and
# would otherwise attach as continuation lines to the previous
# bibliography entry. We drop these outright before walking entries.
_NOISE_RE = re.compile(
    r"^\s*(?:"
    r"page\s+\d+\s+of\s+\d+"            # "Page 17 of 17"
    r"|\(\d{4}\)\s+\d+\s*:\s*\d+"       # Springer running head "(2024) 16:32"
    r")\s*$",
    re.IGNORECASE)

# Bibliography entry markers: bracketed ([12]) or dotted/parenthesised
# (12. or 12)) numerals at line start. Hanging-indent layouts often
# render the marker on its own visual line ("12." with nothing after),
# so the body part is allowed to be empty.
_ENTRY_RE = re.compile(r"^\s*(?:\[(\d{1,3})\]|(\d{1,3})[\.\)])\s*(.*)$")

# Author-year entry marker: `<Surname>, <I>.` at line start, where the
# surname can be multi-word ("La Fortelle"), hyphenated ("Sheldrick-
# Smith") or carry diacritics ("Müller"), and is followed by a comma
# and an upper-case initial with its trailing period.
#
# This regex is the *gate* — it only decides "is this line the start
# of a new bibliography entry?". Surname/year extraction happens in a
# second pass on the joined entry text.
_AUTHOR_YEAR_ENTRY_RE = re.compile(
    r"^\s*"
    # Multi-word capitalised surname. Allows "La Fortelle", "van der
    # Berg", "de la Cruz" etc. — particles must be lowercase so we
    # don't accidentally match things like "Materials and Methods".
    r"[A-Z][a-zA-ZÀ-ſ''\-]+"
    r"(?:\s+(?:[a-z][a-zA-ZÀ-ſ''\-]+|[A-Z][a-zA-ZÀ-ſ''\-]+))*"
    r"\s*,\s+"
    # Initial: at least one uppercase letter with trailing period.
    r"[A-Z]\.")

# Surname / year extraction from the joined entry text. The surname
# is everything up to (but not including) the first comma; the year
# is the first 4-digit `(YYYY[a-z]?)` parenthesised in the entry.
_AUTHOR_YEAR_SURNAME_RE = re.compile(
    r"^\s*([A-Z][a-zA-ZÀ-ſ''\- ]+?)\s*,")
_AUTHOR_YEAR_YEAR_RE = re.compile(r"\((\d{4})([a-z])?\)")

_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)

def _open_doc(pdf_path):
    gfile = Gio.File.new_for_path(pdf_path)
    return Poppler.Document.new_from_gfile(gfile, None, None)


def _page_raw(page):
    """One page's visual lines, as `(char_lines, None)` when poppler's
    text layout aligns with its text (each line a list of (char, rect),
    coordinates in PDF points from the page top), else
    `(None, [(text, x1, y1, x2, y2), ...])` positionless fallback lines.

    Uses get_text_layout() so column-aware reading order can be
    reconstructed."""
    text = page.get_text() or ""
    res = page.get_text_layout()
    if isinstance(res, tuple):
        ok, rects = res
    else:
        rects = res
        ok = rects is not None
    if not ok or rects is None:
        return None, _fallback_lines(text)
    if len(rects) == len(text):
        return _zip_into_lines(text, rects, split_on_newline=True), None
    no_nl = text.replace("\n", "")
    if len(rects) == len(no_nl):
        return _zip_into_lines(no_nl, rects, split_on_newline=False), None
    return None, _fallback_lines(text)


def _fallback_lines(text):
    return [(line, 0.0, float(i), 0.0, float(i + 1))
            for i, line in enumerate(text.splitlines())]


def _zip_into_lines(text, rects, split_on_newline):
    """Group character/rect pairs into lines. When poppler emits
    explicit '\\n' characters we split on those; otherwise we split
    on a vertical jump in the y-coordinate.

    We *also* split on a large y-jump even in newline mode, because
    poppler occasionally elides the newline between the bottom of
    one column and the top of the next on the same page. Without
    this fallback those two physical lines fuse, the merged line's
    y is reported as the minimum (top of the second column), and
    the parser attributes the second column's leading text to a
    spatially-distant entry — the PNAS bibliography hits this on
    the col-0-to-col-1 wrap."""
    BIG_Y_JUMP = 30.0  # bigger than normal line spacing (~8-15pt)
    pending = []
    cur = []
    last_y = None
    for ch, r in zip(text, rects):
        if split_on_newline and ch == "\n":
            pending.append(cur)
            cur = []
            last_y = None
            continue
        if last_y is not None:
            small_jump = abs(r.y1 - last_y) > 4.0
            if (not split_on_newline) and small_jump:
                pending.append(cur)
                cur = []
            elif split_on_newline and abs(r.y1 - last_y) > BIG_Y_JUMP:
                pending.append(cur)
                cur = []
        cur.append((ch, r))
        last_y = r.y1
    pending.append(cur)
    return pending


# Zero-width characters that some publishers (Springer in particular)
# inject between every glyph of a hyperlinked DOI as wrap hints. They
# don't render visibly but break our DOI regex.
_ZERO_WIDTH = "".join(["​", "‌", "‍", "﻿", "­"])
_ZERO_WIDTH_TRANS = str.maketrans("", "", _ZERO_WIDTH)


# Peer-review manuscripts carry a running line number in the margin
# (LaTeX lineno, Word/LibreOffice line numbering). At double spacing
# poppler fuses it onto the start of the line's text ("32References",
# "73[17] Smith") and leaves it as a line of its own on blank lines; at
# single or 1.5 spacing every number is a line of its own.
_MARGIN_MIN_LINES = 3
_MARGIN_MIN_SHARE = 0.6


def _leading_number(chars):
    """Length of a leading 1-4 digit run that looks like a margin
    number: the line is only that run (trailing spaces aside), or the
    next glyph follows it with no space character (a real "1
    Introduction" has one)."""
    n = 0
    while (n < len(chars) and n < 5 and chars[n][0].isdigit()
           and (n == 0 or chars[n][1].x1 - chars[n - 1][1].x2 < 2.0)):
        n += 1
    if n == 0 or n > 4:
        return 0
    if all(ch.isspace() for ch, _ in chars[n:]):
        return n
    nxt = chars[n]
    if nxt[0].isspace() or nxt[0] in ".)]":
        return 0
    return n


def _has_text_after(chars, n):
    """True when `chars` holds a non-space glyph after its first `n`."""
    return any(not ch.isspace() for ch, _ in chars[n:])


def _margin_edges(chars, n):
    return (("x2", round(chars[n - 1][1].x2 * 2) / 2),
            ("x1", round(chars[0][1].x1 * 2) / 2))


def _margin_column(pages):
    """The edge (right or left, rounded) shared by the margin line
    numbers of the document, or None.

    `pages` is a list of per-page char-line lists. A page votes for an
    edge when it has a margin number (see `_leading_number`: fused onto
    a line or standing alone) ending or starting there for most of its
    text lines: line numbers form a column down the page, while chance
    digits at the start of a line (table rows, axis labels) do not.
    The share is measured against the lines that carry text, not
    against every line: at single spacing each number is a line of its
    own, so counting those (and empty lines) would halve the share. The
    decision is made once for the document, so a short last page or a
    page of unnumbered floats is stripped too."""
    wins = {}
    for char_lines in pages:
        votes = {}
        text_lines = 0
        for chars in char_lines:
            n = _leading_number(chars)
            if n:
                for key in _margin_edges(chars, n):
                    votes[key] = votes.get(key, 0) + 1
            if _has_text_after(chars, n):
                text_lines += 1
        need = max(_MARGIN_MIN_LINES, _MARGIN_MIN_SHARE * text_lines)
        for key, count in votes.items():
            if count >= need:
                wins[key] = wins.get(key, 0) + 1
    if not wins:
        return None
    return max(wins, key=wins.get)


def _strip_margin_numbers(char_lines, column):
    """`char_lines` without the line numbers on the `column` edge."""
    out = []
    for chars in char_lines:
        n = _leading_number(chars)
        if n and column in _margin_edges(chars, n):
            chars = chars[n:]
        if chars:
            out.append(chars)
    return out


def _flush_line(chars, out):
    if not chars:
        return
    line_text = "".join(ch for ch, _ in chars)
    line_text = line_text.translate(_ZERO_WIDTH_TRANS).rstrip()
    if not line_text.strip():
        return
    xs1 = [r.x1 for _, r in chars]
    ys1 = [r.y1 for _, r in chars]
    xs2 = [r.x2 for _, r in chars]
    ys2 = [r.y2 for _, r in chars]
    out.append((line_text, min(xs1), min(ys1), max(xs2), max(ys2)))


def _doc_lines(doc, numbered=None):
    """[(page_idx, text, x1, y1, x2, y2), ...] across all pages.
    Appends True to `numbered` (when given) if the document carries
    margin line numbers, which are dropped."""
    raw = [_page_raw(doc.get_page(pi)) for pi in range(doc.get_n_pages())]
    column = _margin_column([c for c, _ in raw if c is not None])
    if column is not None and numbered is not None:
        numbered.append(True)
    out = []
    for pi, (char_lines, fallback) in enumerate(raw):
        if char_lines is None:
            lines = fallback
        else:
            if column is not None:
                char_lines = _strip_margin_numbers(char_lines, column)
            lines = []
            for chars in char_lines:
                _flush_line(chars, lines)
        for line in lines:
            out.append((pi,) + line)
    return out


def _column_edges(lines):
    """Cluster line-x1 values to recover column left edges.

    Bins x-coordinates to 10pt buckets, keeps the well-populated
    bins, and groups them into clusters separated by gaps > 80pt.
    Returns the leftmost bin of each cluster — one entry for a
    single-column paper, two for a double-column paper, three or
    more when there's also a sidebar / page-side label column.

    Hanging-indent continuations sit ~10–20pt right of their marker
    line, so they fall in the same cluster as the marker and don't
    inflate the edge count. The 80pt gap threshold is large enough
    to clear that, small enough to detect any real gutter."""
    if not lines:
        return []
    if len(lines) < 5:
        return [min(rec[2] for rec in lines)]
    bins = {}
    for rec in lines:
        key = int(rec[2] // 10) * 10
        bins[key] = bins.get(key, 0) + 1
    threshold = max(3, int(len(lines) * 0.03))
    popular = sorted(k for k, c in bins.items() if c >= threshold)
    if not popular:
        return [min(rec[2] for rec in lines)]
    edges = [popular[0]]
    for i in range(1, len(popular)):
        # Compare against the immediately-previous bin so a wide
        # cluster (40, 50, 60, 80, 100, 150) stays one cluster —
        # comparing against edges[-1] would let small in-cluster
        # gaps eventually exceed 80pt and spuriously split.
        if popular[i] - popular[i - 1] > 80:
            edges.append(popular[i])
    return edges


def _column_index(x, edges):
    if len(edges) <= 1:
        return 0
    return min(range(len(edges)), key=lambda i: abs(x - edges[i]))


def _sort_reading_order(lines, edges, row_tol=3.0):
    """Reading order: per page, per column, top-to-bottom then
    left-to-right.

    Lines are grouped into visual rows (y within `row_tol` points of the
    row's first line) and ordered left-to-right *within* a row. This
    keeps a hanging-indent marker ("16.") ahead of the first body line of
    its entry even when the marker's baseline is a fraction of a point off
    from the text it labels — as happens in tight two-column reference
    lists. A plain sort by y alone lets a 0.1pt jitter place the body
    line before its own marker, which splits the entry: the body attaches
    to the previous reference and the marker opens an entry holding only
    the wrapped tail."""
    keyed = sorted(
        lines,
        key=lambda rec: (rec[0], _column_index(rec[2], edges), rec[3], rec[2]),
    )
    out = []
    row = []
    row_key = None      # (page, col, anchor_y)
    for rec in keyed:
        pg, col, y = rec[0], _column_index(rec[2], edges), rec[3]
        if (row_key is not None and row_key[0] == pg and row_key[1] == col
                and abs(y - row_key[2]) <= row_tol):
            row.append(rec)
        else:
            if row:
                row.sort(key=lambda r: r[2])   # left-to-right within row
                out.extend(row)
            row = [rec]
            row_key = (pg, col, y)
    if row:
        row.sort(key=lambda r: r[2])
        out.extend(row)
    return out


# The text so far ends inside a DOI (possibly cut at a line end).
_DOI_AT_END_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]*$", re.IGNORECASE)
_DOI_CHARS_RE = re.compile(r"[-._;()/:A-Z0-9]+", re.IGNORECASE)


def _is_doi_tail(line):
    """True when `line` starts with what can be the rest of a DOI cut at
    the previous line's end: DOI characters holding a digit, or a
    `./_-` before their last character. A plain word ("Figure",
    "PMID:", "Notes") or an initial ("J.") is never a DOI tail."""
    m = _DOI_CHARS_RE.match(line)
    if not m:
        return False
    token = m.group(0)
    return (any(ch.isdigit() for ch in token)
            or any(ch in "./_-" for ch in token[:-1]))


def _join_entry_lines(lines):
    """Join an entry's lines, `[(text, blank_before), ...]`, into one
    string. A DOI cut at a line end is glued to its tail on the next
    line; never across a blank line, and never onto a plain word. A
    word hyphenated at a line end is rejoined."""
    text = ""
    for line, blank_before in lines:
        if not text:
            text = line
        elif (not blank_before and _DOI_AT_END_RE.search(text)
              and _is_doi_tail(line)):
            text += line
        else:
            text += " " + line
    return re.sub(r"(\w)-\s+(\w)", r"\1\2", text)


def _cap_entry(text):
    """`text` cut to `_ENTRY_MAX_CHARS`, at a space so that no DOI or
    word is left half there."""
    if len(text) <= _ENTRY_MAX_CHARS:
        return text
    cut = text[:_ENTRY_MAX_CHARS]
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).rstrip()


def _line_pitch(lines):
    """The usual distance between successive lines of `lines` (records
    in reading order), or None."""
    steps = sorted(b[3] - a[3] for a, b in zip(lines, lines[1:])
                   if a[0] == b[0] and 0.5 < b[3] - a[3] < 60.0)
    return steps[len(steps) // 2] if steps else None


def _normalize_doi(doi):
    if not doi:
        return None
    doi = doi.strip().rstrip(".,;]>")
    # A trailing parenthetical is a citation year glued onto the DOI by
    # whitespace-collapse ("…prot.26171 (2021)." → "…prot.26171(2021)").
    # Real DOIs carry parens only mid-body ("…S0022-2836(05)80269-4",
    # always followed by more characters), so a paren group at the very
    # end is never part of the DOI — drop it, whether the ')' is still
    # there or was already trimmed away ("…(2021").
    doi = re.sub(r"\s*\([^()]*\)?$", "", doi)
    return doi.rstrip(".,;)]>").lower() or None


def _find_bibliography_fallback(lines, min_run=5):
    """Locate the bibliography in PDFs that have no "References"
    heading (older PNAS, some Cell Press, 2025-era Nature Articles,
    …) by finding the longest *strictly-contiguous* run of
    sequentially-numbered entry markers: candidates[i].n == 1,
    candidates[i+1].n == 2, candidates[i+2].n == 3, ... with no
    intervening markers.

    The scan runs in column-aware reading order, not raw document
    order. Poppler can emit two-column pages y-sorted *across*
    columns, and a bibliography that starts at the bottom of column
    1 and continues from the top of column 2 (the 2025 Nature
    layout) then interleaves its markers in the raw stream — the
    run 1,2,3,… only survives when column 1 is read out before
    column 2.

    Strict contiguity is what disambiguates real bibliographies from
    stray body-text markers like an in-paragraph "1)". A spurious
    "1)" is followed in reading order by other body markers (Eq.
    refs, footnotes, citation tokens) before the real bib's "2."
    arrives, so its contiguous run length is 1, while the real bib's
    is the entry count. Candidates with n == 0 — figure axis ticks
    like "0.7", which _ENTRY_RE reads as entry 0 with body "7" —
    are not markers and are skipped rather than allowed to break a
    run.

    Returns `(page, x, y)` of the marker for entry 1 of that run,
    or `None` if no run of at least `min_run` entries was found."""
    edges = _column_edges(lines)
    ordered = _sort_reading_order(lines, edges)
    candidates = []  # (n, page, x, y)
    for rec in ordered:
        m = _ENTRY_RE.match(rec[1])
        if m:
            n = int(m.group(1) or m.group(2))
            if n < 1:
                continue
            candidates.append((n, rec[0], rec[2], rec[3]))
    if not candidates:
        return None
    best_start = None
    best_len = 0
    for start in range(len(candidates)):
        if candidates[start][0] != 1:
            continue
        run_len = 1
        # Strict contiguity: each next candidate must be the next
        # integer in sequence. Stop at the first gap or out-of-order
        # candidate. This rejects body-text "1)" because the next
        # candidate in document order is rarely "2)".
        for j in range(start + 1, len(candidates)):
            if candidates[j][0] == run_len + 1:
                run_len += 1
            else:
                break
        if run_len > best_len:
            best_len = run_len
            best_start = start
    if best_start is None or best_len < min_run:
        return None
    _, page, x, y = candidates[best_start]
    return page, x, y


def parse_bibliography(pdf_path):
    """Parse the numbered bibliography of `pdf_path`.

    Returns a list of `{"n": int, "text": str, "doi": str | None,
    "page": int, "y_top_poppler": float}`, sorted by `n`. Returns
    `[]` if no recognisable bibliography section is found or the
    section contains no numbered entries."""
    try:
        doc = _open_doc(pdf_path)
    except Exception:
        return []
    numbered = []
    lines = _doc_lines(doc, numbered)
    if not lines:
        return []
    manuscript = bool(numbered)

    # Find the bibliography header by spatial position. Two-column
    # journals often place "References" in column 1 with article
    # body still flowing in column 2 above where refs start, so we
    # need both the header's column and y to know what counts as bib.
    header_page = None
    header_x = None
    header_y = None
    for i, rec in enumerate(lines):
        if _HEADER_RE.match(rec[1]):
            header_page, _, header_x, header_y, _, _ = rec
            break
        glued = _HEADER_GLUED_RE.match(rec[1])
        if glued:
            header_page, _, header_x, header_y, _, _ = rec
            # Keep the entry that got stuck to the heading; without
            # this the bibliography starts one entry short and the
            # marker walk never sees its number.
            lines[i] = (rec[0], rec[1][glued.end():]) + tuple(rec[2:])
            break
    fallback_mode = False
    if header_page is None:
        # Headerless layout (older PNAS, etc.) — locate the
        # bibliography by sequential-marker scan instead. Then take
        # everything in reading order from entry 1 onwards (rather
        # than the headered path's spatial filter, which assumes the
        # bibliography occupies a clean rectangle below `header_y`
        # and isn't sandwiched between body-text columns).
        fallback = _find_bibliography_fallback(lines)
        if fallback is None:
            return []
        header_page, header_x, header_y = fallback
        fallback_mode = True

    candidate_all = [rec for rec in lines if rec[0] >= header_page]
    edges = _column_edges(candidate_all)
    header_col = _column_index(header_x, edges)
    sorted_all = _sort_reading_order(candidate_all, edges)

    if fallback_mode:
        # No "References" heading. We've located the marker for
        # entry 1; collect every marker at-or-after that position in
        # reading order to derive a per-(page, col) y-band that
        # covers the bibliography. Markers don't have to be
        # strictly sequential here — older PNAS papers occasionally
        # skip a number (e.g. 28 → 30) — but they do all live
        # below the located start.
        #
        # The per-(page, col) y-band is necessary because PNAS-style
        # 2-column papers run body text down both columns and start
        # the bibliography below that in *both* columns. A naive
        # "everything from entry 1 onwards in reading order" sweeps
        # in body text at the top of column 1.
        start_col = _column_index(header_x, edges)
        markers = []   # (n, page, col, y)
        for rec in sorted_all:
            m = _ENTRY_RE.match(rec[1])
            if not m:
                continue
            col = _column_index(rec[2], edges)
            # at-or-after the located start in reading order
            if rec[0] < header_page:
                continue
            if rec[0] == header_page:
                if col < start_col:
                    continue
                if col == start_col and rec[3] < header_y - 0.5:
                    continue
            n = int(m.group(1) or m.group(2))
            markers.append((n, rec[0], col, rec[3]))
        if not markers:
            return []
        by_pcol = {}
        for _n, pg, col, y in markers:
            by_pcol.setdefault((pg, col), []).append(y)
        # Slack of 80pt past the last marker in each column captures
        # the continuation lines of that column's final entry.
        y_range = {pcol: (min(ys) - 0.5, max(ys) + 80.0)
                   for pcol, ys in by_pcol.items()}
        candidate = []
        for rec in sorted_all:
            col = _column_index(rec[2], edges)
            rng = y_range.get((rec[0], col))
            if rng is None:
                continue
            y_min, y_max = rng
            if y_min <= rec[3] <= y_max:
                candidate.append(rec)
    else:
        def in_bib_region(rec):
            pi, _, x1, y1, _, _ = rec
            if pi > header_page:
                return True
            col = _column_index(x1, edges)
            if col > header_col:
                return True
            return col == header_col and y1 > header_y

        candidate = [rec for rec in sorted_all if in_bib_region(rec)]

    cutoff = len(candidate)
    for j, rec in enumerate(candidate):
        if _is_end_heading(rec[1]) or (
                manuscript and _CAPTION_LINE_RE.match(rec[1])
                and not _list_goes_on(candidate, j, edges)):
            cutoff = j
            break
    bib = candidate[:cutoff]
    if not bib:
        return []

    # Detect the bibliography style by sampling entry-shaped lines.
    # Numbered ("[12]" or "12.") wins by default; author-year fires
    # when entries look like "Surname, I.…(YYYY)." (Acta Cryst, IUCr,
    # most older crystallography journals). Sampling avoids
    # mis-detecting on a paper with body-text noise above.
    style = _detect_bib_style(bib, edges)

    def _is_marker(rec):
        if style == "author-year":
            if not _AUTHOR_YEAR_ENTRY_RE.match(rec[1]):
                return False
            # Position-aware: marker lines sit at a column-left edge;
            # hanging-indent continuation lines (which often start with
            # a co-author surname like "Wüthrich, K. & Wilson, I. A.")
            # are indented further and must NOT be treated as new
            # entries. Tolerance of 10pt covers normal x rounding plus
            # the 10pt-binned edge values from `_column_edges` (a
            # marker at x=44.8 lands in the bin labelled 40).
            return any(abs(rec[2] - e) <= 10.0 for e in edges)
        return bool(_ENTRY_RE.match(rec[1]))

    # Running headers ("Carbery et al. Journal of Cheminformatics")
    # and journal-issue strings appear at the top of each page. They
    # don't match the marker regex, so without filtering they'd
    # attach as continuation lines to whichever entry was current
    # when the page broke. Drop any non-marker line on a page that
    # sits *above* the first marker on that page.
    page_first_marker_y = {}
    for rec in bib:
        pi, _, _, y1, _, _ = rec
        if _is_marker(rec):
            prev = page_first_marker_y.get(pi)
            if prev is None or y1 < prev:
                page_first_marker_y[pi] = y1

    def _shape(rec):
        # a page number standing apart at either end does not make two
        # headers differ (digits glued to a word, as in a DOI, do)
        return re.sub(r"^\d+\s+|\s+\d+$", "", rec[1].strip().lower())

    def _above_first_marker(rec):
        return (not _is_marker(rec)
                and rec[0] in page_first_marker_y
                and rec[3] < page_first_marker_y[rec[0]])

    # In a line-numbered manuscript there is no running header, and
    # the top line of a page is usually the tail of an entry that broke
    # across the page. Only a line in the top margin, or the same line
    # (page numbers aside) at the top of more than one page, is dropped.
    pages_of_shape = {}
    for rec in bib:
        if _above_first_marker(rec):
            pages_of_shape.setdefault(_shape(rec), set()).add(rec[0])

    def _is_header(rec):
        if not manuscript:
            return True
        return rec[3] < _HEADER_BAND_Y or len(pages_of_shape[_shape(rec)]) > 1

    bib = [rec for rec in bib
           if not (_above_first_marker(rec) and _is_header(rec))]
    bib = [rec for rec in bib if not _NOISE_RE.match(rec[1])]
    # A bare number as the last line of a page is the page number.
    page_last_y = {}
    for rec in bib:
        page_last_y[rec[0]] = max(page_last_y.get(rec[0], 0.0), rec[3])
    bib = [rec for rec in bib
           if not (re.fullmatch(r"\s*\d{1,4}\s*", rec[1])
                   and rec[3] >= page_last_y[rec[0]])]

    # Walk markers and accumulate continuation lines. With reading
    # order correct, hanging-indent markers ("5." alone on a line)
    # land immediately before their body lines, so the marker opens
    # the entry and the next non-marker line(s) attach to it. We also
    # record the (page, y_top_poppler) of the *marker* line for each
    # entry — that lets `bibliography_positions()` synthesise PDF-
    # user-space coordinates that pdf_links can match destinations
    # against.
    #
    # Each part carries whether a blank line precedes it (a vertical gap
    # well beyond the list's line pitch, on the same page), so that a
    # DOI at the end of one block is never joined onto the next. In a
    # line-numbered manuscript an entry stops taking lines after
    # `_ENTRY_MAX_LINES`; any entry is cut at `_ENTRY_MAX_CHARS`.
    pitch = _line_pitch(bib)
    entries = []
    current = None
    n_counter = 0
    prev = None
    for rec in bib:
        pi, text, _, y1, _, _ = rec
        blank = (pitch is not None and prev is not None and prev[0] == pi
                 and y1 - prev[3] > _BLANK_LINE_PITCHES * pitch)
        prev = rec
        if _is_marker(rec):
            if current is not None:
                entries.append(current)
            if style == "author-year":
                n_counter += 1
                n = n_counter
                tail = text.strip()  # whole line is the entry's first chunk
            else:
                m = _ENTRY_RE.match(text)
                n = int(m.group(1) or m.group(2))
                tail = m.group(3).strip()
            current = {"n": n, "lines": [(tail, False)] if tail else [],
                       "page": pi, "y": y1, "capped": False}
        elif current is not None:
            stripped = text.strip()
            if not stripped:
                continue
            if manuscript and len(current["lines"]) >= _ENTRY_MAX_LINES:
                current["capped"] = True
            else:
                current["lines"].append((stripped, blank))
    if current is not None:
        entries.append(current)

    out = []
    seen = set()
    for entry in entries:
        n = entry["n"]
        if n in seen:
            continue
        seen.add(n)
        joined = _join_entry_lines(entry["lines"]).strip()
        capped = entry["capped"] or len(joined) > _ENTRY_MAX_CHARS
        joined = _cap_entry(joined)
        if not joined:
            continue
        m = _DOI_RE.search(joined)
        if m and capped and not joined[m.end():].strip(" .,;)]>"):
            # The cap fell at or inside the DOI: it may be cut short.
            m = None
        rec_out = {
            "n": n,
            "text": joined,
            "doi": _normalize_doi(m.group(0)) if m else None,
            "page": entry["page"],
            "y_top_poppler": entry["y"],
        }
        if style == "author-year":
            sm = _AUTHOR_YEAR_SURNAME_RE.match(joined)
            ym = _AUTHOR_YEAR_YEAR_RE.search(joined)
            if sm and ym:
                surname = sm.group(1).strip()
                year = ym.group(1)
                suffix = ym.group(2) or ""
                rec_out["surname"] = surname
                rec_out["year"] = year
                rec_out["suffix"] = suffix
                rec_out["key"] = "{}{}{}".format(
                    surname.lower(), year, suffix)
                # Journal: text between the year and the first volume
                # digit. Acta Cryst entries have no title, so this
                # journal field is what `find_doi_by_author_year`
                # uses to disambiguate same-surname-same-year hits.
                after = joined[ym.end():].lstrip(". ").strip()
                vol_m = re.search(r"\d", after)
                if vol_m:
                    journal_raw = after[:vol_m.start()]
                else:
                    journal_raw = after
                # Keep the trailing period — it marks the last token
                # as an abbreviation, which `metrics._expand_
                # journal_abbreviations` needs to match "Cryst." to
                # "Crystallography". Stripping it produced "J. Appl.
                # Cryst" which left "Cryst" unexpanded.
                journal = journal_raw.strip().rstrip(",").strip()
                rec_out["journal"] = journal or None
        out.append(rec_out)
    if style == "author-year":
        _disambiguate_author_year(out)
    out.sort(key=lambda r: r["n"])
    return out


def _detect_bib_style(bib, edges):
    """Decide whether `bib` is a numbered or author-year bibliography,
    based on how many sample entry-shaped lines match each pattern.
    Sampling rather than first-match because publishers occasionally
    sneak a stray line at the top that fits the wrong style. Defaults
    to 'numbered' on a tie or when neither matches."""
    n_numbered = 0
    n_author_year = 0
    for rec in bib[:60]:
        text = rec[1]
        if _ENTRY_RE.match(text):
            n_numbered += 1
            continue
        if _AUTHOR_YEAR_ENTRY_RE.match(text):
            # Position-aware: only count column-edge lines, so we
            # don't over-count hanging-indent continuations.
            if any(abs(rec[2] - e) <= 10.0 for e in edges):
                n_author_year += 1
    return "author-year" if n_author_year > n_numbered else "numbered"


def _disambiguate_author_year(entries):
    """When several entries share the same (surname, year) without an
    explicit a/b/c suffix in the parenthesised year, assign suffixes
    in document order. Mutates `entries` in place. Entries whose year
    already carries a suffix from the source PDF are left alone."""
    by_base = {}
    for e in entries:
        if "surname" not in e or e.get("suffix"):
            continue
        base = (e["surname"].lower(), e["year"])
        by_base.setdefault(base, []).append(e)
    for base, group in by_base.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda r: (r.get("page", 0), r.get("y_top_poppler", 0)))
        for i, e in enumerate(group):
            e["suffix"] = chr(ord("a") + i)
            e["key"] = "{}{}{}".format(
                e["surname"].lower(), e["year"], e["suffix"])


def bibliography_positions(pdf_path):
    """Return marker positions for a parsed bibliography in PDF
    user space — `[(n, page_idx, y_pdf), ...]` — where `y_pdf` has
    the origin at the bottom-left of the page (PDF convention) so
    callers can match these against the `target_top` field of
    `pdf_links.read_citation_links` directly without coordinate-
    system conversions.

    Used by `pdf_links.assign_ref_n_by_position` to recover the
    reference number for Link annotations whose destination name
    doesn't follow a recognisable `CR<N>` pattern (e.g. Taylor &
    Francis's `Anchor N` scheme). Returns `[]` when the
    bibliography can't be parsed."""
    try:
        doc = _open_doc(pdf_path)
    except Exception:
        return []
    refs = parse_bibliography(pdf_path)
    if not refs:
        return []
    page_h = {}
    out = []
    for r in refs:
        pi = r.get("page")
        y_pop = r.get("y_top_poppler")
        if pi is None or y_pop is None:
            continue
        if pi not in page_h:
            try:
                _, h = doc.get_page(pi).get_size()
            except Exception:
                continue
            page_h[pi] = h
        h = page_h[pi]
        out.append((r["n"], pi, h - y_pop))
    return out


# --- Author-year citation hit-testing in the body text ---------------
#
# Phase 2 of the Acta Cryst / IUCr support: walk each page's text for
# `(Surname, YYYY)` and `Surname (YYYY)` citation patterns, look each
# up against the parsed bibliography, and return citation_links in
# the same shape `pdf_links.read_citation_links` produces.
# `find_author_year_citations` is the entry point.

# A capitalised, possibly multi-word, possibly accented surname.
# Particles (de, del, von, van, der, …) are lowercase; main words
# capitalise. "La Fortelle", "van der Berg", "de la Cruz" all match.
_SURNAME = r"[A-Z][\wÀ-ſ''\-]+(?:\s+(?:[a-z][\wÀ-ſ''\-]+|[A-Z][\wÀ-ſ''\-]+))*"

# A single (surname [+ et al. / and Other / & Other], year) piece
# inside a parenthesised citation. Captures the leading surname
# (group 1) and the year-with-optional-suffix (group 2). The piece
# may continue past the end of the match (extra years on a multi-
# year cite like "Smith, 2020a, 2020b" are picked up by a separate
# all-years scan).
_AY_PIECE_RE = re.compile(
    r"^\s*(%s)"
    r"(?:\s+et\s+al\.?|\s+and\s+%s|\s+&\s+%s)?"
    r",?\s+(\d{4}[a-z]?)\b" % (_SURNAME, _SURNAME, _SURNAME))

# Parenthetical citation: any `(...)` containing a 4-digit year. We
# require no nested parens in the body so we don't wander into
# `... (Smith (1999) ...)`. The 300-char body cap stops the regex
# from greedily eating across columns when poppler's text reflow
# accidentally elides a closing paren.
_AY_PAREN_RE = re.compile(
    r"\(([^()]{0,300}?\b\d{4}[a-z]?\b[^()]{0,300}?)\)")

# Narrative citation: `Surname (YYYY)` / `Surname et al. (YYYY)` /
# `Surname and Other (YYYY)`. The negative lookbehind keeps us off
# of in-word matches like "Cabsmith (2020)" inside a longer word.
_AY_NARRATIVE_RE = re.compile(
    r"(?<![A-Za-zÀ-ſ])"
    r"(%s(?:\s+et\s+al\.?|\s+and\s+%s|\s+&\s+%s)?)"
    r"\s+\((\d{4}[a-z]?)\)" % (_SURNAME, _SURNAME, _SURNAME))

# Extra year tokens within a piece, for multi-year cites like
# "Smith, 2020a, 2020b" or "Smith 2020 and 2021".
_AY_YEAR_RE = re.compile(r"\b(\d{4}[a-z]?)\b")


def _spans_to_rect(rects, start, end, page_height):
    """Compute a bounding rect over `rects[start:end]`, returned in
    PDF user space (origin bottom-left, y up) — the convention
    `pdf_links.read_citation_links` uses, so the viewer's
    `_citation_at` hit-tester works on it unchanged. Returns None
    when the span is empty or any rect is degenerate."""
    if start >= end or end > len(rects):
        return None
    xs1, ys1, xs2, ys2 = [], [], [], []
    for r in rects[start:end]:
        xs1.append(r.x1)
        xs2.append(r.x2)
        ys1.append(r.y1)
        ys2.append(r.y2)
    if not xs1:
        return None
    x_lo = min(xs1)
    x_hi = max(xs2)
    # poppler coords have origin top-left, y growing down. Flip to
    # PDF user-space (origin bottom-left, y up).
    y_pop_top = min(ys1)
    y_pop_bot = max(ys2)
    return (x_lo, page_height - y_pop_bot, x_hi, page_height - y_pop_top)


def _find_year_offsets(text, span_start, span_end):
    """Yield (year_str, year_start, year_end) for each 4-digit year
    inside `text[span_start:span_end]`. Offsets are absolute (into
    `text`). Used to assign per-year rects on multi-year cites."""
    for m in _AY_YEAR_RE.finditer(text, span_start, span_end):
        yield m.group(1), m.start(), m.end()


def _build_bib_lookup(bib_entries):
    """Return `(by_key, by_surname_year)`.

    `by_key` is keyed by the canonical `surname.lower()+year+suffix`
    string — exact match against a citation's parsed key. Used when
    the citation explicitly carries a suffix ("Smith, 2020a") that
    matches the bibliography.

    `by_surname_year` is keyed by `(surname.lower(), year)` with no
    suffix; values are the list of entries sharing that base. Used
    for plain-year citations ("Smith, 2020") that we can match
    unambiguously when only one bib entry has that base."""
    by_key = {}
    by_surname_year = {}
    for e in bib_entries:
        key = e.get("key")
        if not key:
            continue
        by_key[key] = e
        base = (e["surname"].lower(), e["year"])
        by_surname_year.setdefault(base, []).append(e)
    return by_key, by_surname_year


def _match_bib(surname, year, by_key, by_surname_year):
    """Resolve a (surname, year) citation to a bibliography entry,
    or None when the lookup is ambiguous or absent. Surname matching
    folds to lowercase; year may carry an `a/b/c` suffix.

    The first surname token wins on multi-author citations
    ("Smith and Jones, 2020" → look up "smith"); that's how
    `parse_bibliography` keys its entries too."""
    surname_lc = surname.strip().lower()
    # A citation like "Smith and Jones, 2020" arrives with surname
    # already trimmed to "Smith" by _AY_PIECE_RE's first capturing
    # group. Defensive: if the caller didn't trim, take the first
    # whitespace-bounded token.
    surname_lc = surname_lc.split()[0] if surname_lc else surname_lc
    # Re-add particle support. parse_bibliography keeps multi-word
    # surnames intact ("la fortelle"); fold the citation's surname
    # the same way by recovering the raw form.
    full_lc = surname.strip().lower()
    # First: exact key match (citation has explicit suffix).
    has_suffix = bool(year) and year[-1].isalpha()
    if has_suffix:
        key = "{}{}".format(full_lc, year)
        e = by_key.get(key)
        if e:
            return e
        # Try first-token only.
        key2 = "{}{}".format(surname_lc, year)
        e = by_key.get(key2)
        if e:
            return e
        return None
    # Plain year — match against (surname, year) base. If exactly
    # one entry exists, use it (suffix or no suffix in the bib).
    for sn in (full_lc, surname_lc):
        candidates = by_surname_year.get((sn, year))
        if candidates and len(candidates) == 1:
            return candidates[0]
    return None


def find_author_year_citations(pdf_path, bib_entries):
    """Find author-year citations in the body text of `pdf_path`
    and return them in the same shape as
    `pdf_links.read_citation_links`:
    `{page_idx: [(rect, target_page, target_top, ref_n), ...]}`.

    Hit-tests support both `(Surname, YYYY)` parenthetical and
    `Surname (YYYY)` narrative forms, including `et al.`,
    `and Other`, `&`, multi-citation tokens (`(Smith, 2020;
    Jones, 2003)`) and multi-year tokens (`(Smith, 2020a, 2020b)`).

    `bib_entries` is the list returned by `parse_bibliography`. Only
    entries that carry a `key` (i.e. came out of the author-year
    branch) are considered. Returns `{}` when the bibliography is
    empty or numbered.

    `ref_n` in the returned tuples is the entry's positional
    integer `n`, so the viewer's existing
    `_show_reference_popover` flow keeps working unchanged — it
    consumes `ref_n` as a key into `_bibliography_by_n`."""
    if not bib_entries:
        return {}
    by_key, by_surname_year = _build_bib_lookup(bib_entries)
    if not by_key:
        return {}
    try:
        doc = _open_doc(pdf_path)
    except Exception:
        return {}

    out = {}
    for pi in range(doc.get_n_pages()):
        page = doc.get_page(pi)
        text = page.get_text() or ""
        if not text:
            continue
        res = page.get_text_layout()
        if isinstance(res, tuple):
            ok, rects = res
        else:
            rects = res
            ok = rects is not None
        if not ok or rects is None:
            continue
        # Length-align text to rects — same dance _page_lines does.
        if len(rects) == len(text):
            text_aligned = text
        else:
            no_nl = text.replace("\n", "")
            if len(rects) == len(no_nl):
                text_aligned = no_nl
            else:
                continue
        _, page_h = page.get_size()
        page_links = []

        # Parenthetical: scan for `(...year...)` tokens, then split
        # each one's inner content into per-piece sub-rects.
        for m in _AY_PAREN_RE.finditer(text_aligned):
            inner = m.group(1)
            inner_start = m.start(1)  # absolute offset of inner text
            # Split inner on `;` — each segment is one citation
            # (multi-citation form). For each segment, find a
            # leading (surname, [et al / and / &], year) and any
            # additional years for multi-year cites.
            seg_off = 0
            for seg in inner.split(";"):
                seg_abs_start = inner_start + seg_off
                seg_off += len(seg) + 1  # +1 for the ';'
                pm = _AY_PIECE_RE.match(seg)
                if not pm:
                    continue
                surname = pm.group(1)
                # Collect every year in this segment so multi-year
                # cites ("Smith, 2020a, 2020b") emit one link per
                # year, each scoped to its own rect.
                seg_text = seg
                for year, rel_y_start, rel_y_end in _find_year_offsets(
                        seg_text, 0, len(seg_text)):
                    entry = _match_bib(
                        surname, year, by_key, by_surname_year)
                    if entry is None:
                        continue
                    abs_start = seg_abs_start + pm.start(1)
                    abs_end = seg_abs_start + rel_y_end
                    rect = _spans_to_rect(
                        rects, abs_start, abs_end, page_h)
                    if rect is None:
                        continue
                    target_pi = entry.get("page")
                    y_pop = entry.get("y_top_poppler")
                    if target_pi is None or y_pop is None:
                        continue
                    try:
                        _, target_h = doc.get_page(target_pi).get_size()
                    except Exception:
                        continue
                    target_top = target_h - y_pop
                    page_links.append(
                        (rect, target_pi, target_top, entry["n"]))

        # Narrative: `Surname (YYYY)` / `Surname et al. (YYYY)`.
        for m in _AY_NARRATIVE_RE.finditer(text_aligned):
            surname_part = m.group(1)
            year = m.group(2)
            # Pull out the leading surname only (before any "et al."
            # or "and" / "&"), so plural-form cites still resolve.
            sm = re.match(_SURNAME, surname_part)
            if not sm:
                continue
            surname = sm.group(0)
            entry = _match_bib(surname, year, by_key, by_surname_year)
            if entry is None:
                continue
            rect = _spans_to_rect(rects, m.start(), m.end(), page_h)
            if rect is None:
                continue
            target_pi = entry.get("page")
            y_pop = entry.get("y_top_poppler")
            if target_pi is None or y_pop is None:
                continue
            try:
                _, target_h = doc.get_page(target_pi).get_size()
            except Exception:
                continue
            target_top = target_h - y_pop
            page_links.append(
                (rect, target_pi, target_top, entry["n"]))

        if page_links:
            out[pi] = page_links
    return out


# Numeric in-text citation tokens, for numbered bibliographies whose
# PDF carries no internal Link annotations. Two bracket styles:
# Science/AAAS parenthetical "(6, 7)" / "(8–14)" and the square form
# "[6, 7]" used elsewhere. The body must be digits and separators
# only, which is what keeps "(i)", "(Fig. 2A)" and "(fig. S1)" out.
# The 60-char cap stops a runaway match when poppler's reflow drops a
# closing bracket.
_NUMERIC_CITE_RE = re.compile(r"[\(\[]([\d\s,\-–—]{1,60})[\)\]]")

# A parenthesised number right after one of these is a cross-reference
# to something that isn't a bibliography entry, so "(1)" following
# "Eq." must not resolve to reference 1. Checked against the text
# immediately preceding the token.
_NOT_A_CITATION_BEFORE_RE = re.compile(
    r"(?:eq|eqn|eqs|equation|equations|fig|figs|figure|figures|"
    r"table|tables|movie|movies|section|sect|chapter|step|panel)"
    r"\.?\s*$", re.IGNORECASE)

# Entry numbers don't reach four digits; the cap is what stops a bare
# year — "(2026)" — from posing as a citation when a bibliography
# happens to be long.
_MAX_PLAUSIBLE_ENTRY_N = 999

# A publication year in a bibliography entry. Used to sanity-check
# that what `parse_bibliography` returned is really a reference list.
_ENTRY_YEAR_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")

# Fraction of entries that must carry a year before we trust a
# numbered "bibliography" enough to hang links off it. The failure
# this catches is real: on a software manual, `parse_bibliography`
# picks up the numbered list items of an introduction ("1.
# Introduction…", "2. Topology…") and reports them as an 11-entry
# bibliography, at which point every "(1)" in 900 pages of prose
# would resolve to a bogus target. Every genuine reference list
# measured sits at 64% or above; the mis-parses sit at 14% and
# below, so half-way between is a comfortable place to cut.
_MIN_ENTRIES_WITH_YEAR = 0.5


def _looks_like_reference_list(bib_entries):
    """True when `bib_entries` reads like a real bibliography rather
    than a numbered list that `parse_bibliography` mistook for one.
    See `_MIN_ENTRIES_WITH_YEAR` for why this check exists."""
    if not bib_entries:
        return False
    with_year = sum(
        1 for e in bib_entries if _ENTRY_YEAR_RE.search(e.get("text") or ""))
    return with_year >= _MIN_ENTRIES_WITH_YEAR * len(bib_entries)


def _numeric_parts(body):
    """Split a citation body like "1–3, 5, 15" into
    `[(entry_n, start_offset, end_offset), ...]`, offsets relative to
    `body`. Each comma-separated part gets its own span so a click
    lands on the number under the pointer rather than the whole
    token. A range contributes its first entry only — the rect covers
    "8–14" as a unit and there is no way to tell which of the six the
    reader meant, so the opening one is the useful guess."""
    out = []
    pos = 0
    for part in body.split(","):
        start = pos
        pos += len(part) + 1          # +1 for the ','
        stripped = part.strip()
        if not stripped:
            continue
        lead = start + (len(part) - len(part.lstrip()))
        end = lead + len(stripped)
        norm = stripped.replace("–", "-").replace("—", "-")
        first = norm.split("-", 1)[0].strip()
        if not first.isdigit():
            continue
        out.append((int(first), lead, end))
    return out


def find_numeric_citations(pdf_path, bib_entries):
    """Find numeric in-text citations — "(6, 7)", "(8–14)", "[12]" —
    in the body text of `pdf_path`, for papers with a *numbered*
    bibliography whose PDF carries no usable internal Link
    annotations. AAAS/Science PDFs are the motivating case: they are
    produced by iText with every annotation a `/URI` link out to the
    web, so `pdf_links.read_citation_links` has nothing to work with.

    Returns the same shape as `pdf_links.read_citation_links`:
    `{page_idx: [(rect, target_page, target_top, ref_n), ...]}`, so
    the viewer's hit-testing and reference popover consume it
    unchanged. Returns `{}` for an author-year bibliography (that's
    `find_author_year_citations`' job) or an empty one.

    Precision matters more than recall here — a wrong jump is worse
    than no link — so a token has to clear several bars: digits and
    separators only, every number present in the bibliography, no
    number past `_MAX_PLAUSIBLE_ENTRY_N`, not preceded by "Eq." /
    "Fig." / "Table", and not on a page that holds bibliography
    entries (where volume/issue numbers like "12(3)" would otherwise
    read as citations). The bibliography as a whole has to look like
    a reference list too — see `_MIN_ENTRIES_WITH_YEAR`."""
    if not bib_entries:
        return {}
    by_n = {}
    for e in bib_entries:
        if e.get("key"):
            return {}          # author-year bibliography — not ours
        n = e.get("n")
        if n is not None and e.get("page") is not None \
                and e.get("y_top_poppler") is not None:
            by_n[n] = e
    if not by_n:
        return {}
    if not _looks_like_reference_list(bib_entries):
        return {}
    max_n = min(max(by_n), _MAX_PLAUSIBLE_ENTRY_N)
    # Pages holding the bibliography itself are excluded wholesale.
    bib_pages = {e.get("page") for e in bib_entries}

    try:
        doc = _open_doc(pdf_path)
    except Exception:
        return {}

    out = {}
    for pi in range(doc.get_n_pages()):
        if pi in bib_pages:
            continue
        page = doc.get_page(pi)
        text = page.get_text() or ""
        if not text:
            continue
        res = page.get_text_layout()
        if isinstance(res, tuple):
            ok, rects = res
        else:
            rects = res
            ok = rects is not None
        if not ok or rects is None:
            continue
        # Length-align text to rects — same dance _page_lines does.
        if len(rects) == len(text):
            text_aligned = text
        else:
            no_nl = text.replace("\n", "")
            if len(rects) == len(no_nl):
                text_aligned = no_nl
            else:
                continue
        _, page_h = page.get_size()
        page_links = []

        for m in _NUMERIC_CITE_RE.finditer(text_aligned):
            body = m.group(1)
            if not any(ch.isdigit() for ch in body):
                continue
            if _NOT_A_CITATION_BEFORE_RE.search(
                    text_aligned[max(0, m.start() - 14):m.start()]):
                continue
            parts = _numeric_parts(body)
            if not parts:
                continue
            # All-or-nothing: if any number in the token is out of
            # range or absent from the bibliography, the token isn't
            # a citation and none of it should link.
            if any(n < 1 or n > max_n or n not in by_n for n, _s, _e in parts):
                continue
            body_start = m.start(1)
            for n, rel_start, rel_end in parts:
                entry = by_n[n]
                rect = _spans_to_rect(
                    rects, body_start + rel_start, body_start + rel_end,
                    page_h)
                if rect is None:
                    continue
                target_pi = entry["page"]
                try:
                    _, target_h = doc.get_page(target_pi).get_size()
                except Exception:
                    continue
                target_top = target_h - entry["y_top_poppler"]
                page_links.append((rect, target_pi, target_top, n))

        if page_links:
            out[pi] = page_links
    return out


# ---- citations anchored on the JATS --------------------------------

# Typography that differs between the publisher's XML and the glyphs
# poppler reports for the same words. The dashes fold to "-" and are
# then dropped; the rest are ordinary substitutions.
_ANCHOR_FOLD = {
    "‐": "-", "‑": "-", "‒": "-", "–": "-",
    "—": "-", "―": "-", "−": "-",
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "″": '"', "«": '"', "»": '"',
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "′": "'", "ʼ": "'",
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl",
    "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "ft", "ﬆ": "st",
}


def _normalise_indexed(s):
    """Fold `s` for anchor matching and return `(text, offsets)`,
    where `offsets[i]` is the index in `s` that produced `text[i]`.

    Whitespace and hyphens are dropped outright rather than folded.
    The printed page breaks words across lines — "reconstruc- tions",
    "functio- nality" — where the publisher's XML has them whole, and
    no folding makes those two strings equal. Deleting both from each
    side does, without having to decide which hyphens are real:
    "cryo-EM" and "cryo- EM" both become "cryoem".

    The offsets are the point of the rest: the rectangle for a
    citation comes from indexing poppler's per-character rects, so a
    fold that silently shifted positions would put the clickable box
    on the wrong glyphs."""
    out = []
    idx = []
    for i, ch in enumerate(s):
        if ch in _ZERO_WIDTH or ch.isspace():
            continue
        ch = _ANCHOR_FOLD.get(ch, ch)
        if ch == "-":
            continue
        for c in ch.lower():
            out.append(c)
            idx.append(i)
    return "".join(out), idx


def _normalise_for_anchor(s):
    """The folded text alone — see `_normalise_indexed`."""
    return _normalise_indexed(s)[0]


# How far past the anchor the marker glyphs may sit. Enough to step
# over an earlier marker of the same citation group and the
# punctuation joining them, not enough to reach the next word.
_MARKER_WINDOW = 16

# What may lie between the anchor and the marker: other markers and
# the punctuation that joins them. A letter ends the search, so a
# marker is never found inside the following word.
_MARKER_GAP_RE = re.compile(r"^[\d.,;:()\[\]/]*$")


def _find_marker(text, marker, from_pos):
    """Locate `marker` just after `from_pos` in `text`, allowing only
    other citation glyphs in between. Returns `(start, end)` or
    None."""
    limit = min(len(text), from_pos + _MARKER_WINDOW + len(marker))
    pos = from_pos
    while True:
        at = text.find(marker, pos, limit)
        if at < 0:
            return None
        if _MARKER_GAP_RE.match(text[from_pos:at]):
            return at, at + len(marker)
        pos = at + 1


# An anchor shorter than this is not distinctive enough to trust,
# even with the cursor keeping the search moving forwards.
_MIN_ANCHOR = 10

# Anchor lengths to fall back through, longest first.
_ANCHOR_TAILS = (40, 30, 22, 16, _MIN_ANCHOR)


def _anchor_variants(context):
    """The prose to look for, longest first.

    Two things make the full context miss. The XML drops the earlier
    markers the page prints — "RNA tools4 and RCrane" against "RNA
    Tools and RCrane" — and it carries text the typesetter replaced,
    such as a video link that prints as "(Video 5)". Both spoil the
    front of the anchor while leaving its tail intact, so shorter and
    shorter tails are tried. Each is also offered with its trailing
    punctuation dropped: the JATS writes
    `<xref>3</xref>&#8211;<xref>5</xref>`, so the second marker's
    context ends in a dash the page prints *after* the first
    marker."""
    out = []
    for length in (len(context),) + _ANCHOR_TAILS:
        if length > len(context):
            continue
        tail = context[-length:]
        for v in (tail, tail.rstrip(".,;:")):
            if len(v) >= _MIN_ANCHOR and v not in out:
                out.append(v)
    return out


def find_jats_citations(pdf_path, bib_entries, xrefs):
    """Find in-text citations using the publisher's own markup.

    `xrefs` is `jats.parse_xrefs` output: for every citation in the
    article, the reference number it points at, the marker text as
    printed, and the prose that immediately precedes it. That prose
    is the anchor — found in the page's text layout, it says where on
    the page the marker glyphs are, and the JATS says where they
    point. Nothing is inferred from the shape of the text, which is
    why this works on papers whose citations are bare superscript
    numerals with no brackets and no link annotations — the case that
    defeats `find_numeric_citations`.

    Returns `{page_idx: [(rect, target_page, target_top, ref_n)]}`,
    the same shape as `pdf_links.read_citation_links`."""
    if not xrefs or not bib_entries:
        return {}
    by_n = {}
    for e in bib_entries:
        n = e.get("n")
        if n is not None and e.get("page") is not None \
                and e.get("y_top_poppler") is not None:
            by_n[n] = e
    if not by_n:
        return {}
    bib_pages = {e.get("page") for e in bib_entries}

    try:
        doc = _open_doc(pdf_path)
    except Exception:
        return {}

    pages = _jats_page_texts(doc, bib_pages)
    if not pages:
        return {}

    out = {}
    # Citations run in document order and so do the pages, so the
    # search only ever moves forwards. That is what keeps a short or
    # repeated anchor ("as described above") from matching back at
    # the top of the paper.
    cursor_page, cursor_at = 0, 0
    for x in xrefs:
        entry = by_n.get(x.get("n"))
        if entry is None:
            continue
        hit = _locate_marker(pages, x, cursor_page, cursor_at)
        if hit is None:
            continue
        pi, start, end, cursor_page, cursor_at = hit
        page = pages[pi]
        rect = _spans_to_rect(page["rects"], page["idx"][start],
                              page["idx"][end - 1] + 1, page["height"])
        if rect is None:
            continue
        try:
            _, target_h = doc.get_page(entry["page"]).get_size()
        except Exception:
            continue
        target_top = target_h - entry["y_top_poppler"]
        out.setdefault(page["page_idx"], []).append(
            (rect, entry["page"], target_top, x["n"]))
    return out


def _jats_page_texts(doc, bib_pages):
    """Folded text, per-character rects and the index map for every
    body page, in reading order. Pages that hold the bibliography are
    left out — the entries themselves would otherwise anchor."""
    pages = []
    for pi in range(doc.get_n_pages()):
        if pi in bib_pages:
            continue
        page = doc.get_page(pi)
        text = page.get_text() or ""
        if not text:
            continue
        res = page.get_text_layout()
        if isinstance(res, tuple):
            ok, rects = res
        else:
            rects = res
            ok = rects is not None
        if not ok or rects is None:
            continue
        if len(rects) != len(text):
            no_nl = text.replace("\n", "")
            if len(rects) != len(no_nl):
                continue
            text = no_nl
        folded, idx = _normalise_indexed(text)
        _, page_h = page.get_size()
        pages.append({"page_idx": pi, "text": folded, "idx": idx,
                      "rects": rects, "height": page_h})
    return pages


def _locate_marker(pages, xref, from_page, from_at):
    """Find one citation's marker glyphs at or after
    `(from_page, from_at)`. Returns `(page, start, end, next_page,
    next_at)` in folded-text offsets, or None if the anchor is not on
    any remaining page.

    It is the *marker* that has to lie past the cursor, not the
    anchor: consecutive citations share their preceding prose, so
    after linking the "1" of "ligands.1,2" the anchor for the "2" is
    already behind us."""
    marker = _normalise_for_anchor(xref.get("marker") or "")
    if not marker:
        return None
    for variant in _anchor_variants(
            _normalise_for_anchor(xref.get("context") or "")):
        if len(variant) < _MIN_ANCHOR:
            continue
        for pi in range(from_page, len(pages)):
            text = pages[pi]["text"]
            start = 0
            if pi == from_page:
                start = max(0, from_at - len(variant) - _MARKER_WINDOW)
            at = text.find(variant, start)
            while at >= 0:
                after = at + len(variant)
                if pi > from_page or after + _MARKER_WINDOW >= from_at:
                    span = _find_marker(
                        text, marker,
                        after if pi > from_page else max(after, from_at))
                    if span is not None:
                        return pi, span[0], span[1], pi, span[1]
                at = text.find(variant, at + 1)
    return None


# Sentence-boundary punctuation followed by whitespace. The
# lookbehind keeps initials ("J. Smith") and abbreviations from
# ending a sentence — a single capital before the dot is far more
# often an initial than a sentence end in a reference-dense paper.
_SENTENCE_END_RE = re.compile(r"(?<![A-Z])[.!?][\"\u2019\)\]]?\s")

# How far either side of a citation to look for the sentence bounds.
# Body text sentences run well under this; the cap is what stops a
# failed search from walking to the top of the page and dragging in
# the author/email block, which is exactly what an early prototype
# did.
_CONTEXT_MAX_BACK = 420
_CONTEXT_MAX_FWD = 420


def _page_text_and_rects(page):
    """`(text, rects)` for a Poppler page with the two length-aligned,
    or `(None, None)` when they can't be reconciled. Same dance as
    `_page_lines` — poppler's `get_text` and `get_text_layout`
    disagree about newlines depending on the producer."""
    text = page.get_text() or ""
    if not text:
        return None, None
    res = page.get_text_layout()
    if isinstance(res, tuple):
        ok, rects = res
    else:
        rects = res
        ok = rects is not None
    if not ok or rects is None:
        return None, None
    if len(rects) == len(text):
        return text, rects
    no_nl = text.replace("\n", "")
    if len(rects) == len(no_nl):
        return no_nl, rects
    return None, None


def _offsets_for_rect(rects, rect, page_height):
    """Character span `(start, end)` of the glyphs under `rect`.

    `rect` is `(x1, y1, x2, y2)` in PDF user space (origin
    bottom-left, y up) — the convention citation links use. Returns
    None when nothing falls inside. Slightly generous vertically:
    publisher-authored link rects are often a point or two off the
    glyph boxes, and a superscript marker sits high in its line."""
    x1, y1, x2, y2 = rect
    x_lo, x_hi = min(x1, x2), max(x1, x2)
    y_top = page_height - max(y1, y2)
    y_bot = page_height - min(y1, y2)
    pad = 1.0
    lo = hi = None
    for i, r in enumerate(rects):
        if r.x2 < x_lo - pad or r.x1 > x_hi + pad:
            continue
        if r.y2 < y_top - pad or r.y1 > y_bot + pad:
            continue
        if lo is None:
            lo = i
        hi = i
    if lo is None:
        return None
    return lo, hi + 1


def _sentence_bounds(text, start, end):
    """Character bounds of the sentence containing `text[start:end]`,
    clamped to the context window."""
    win_lo = max(0, start - _CONTEXT_MAX_BACK)
    lo = win_lo
    for m in _SENTENCE_END_RE.finditer(text, win_lo, start):
        lo = m.end()
    if lo == win_lo:
        # No sentence break in range — fall back to the last line
        # break, so we start at a plausible boundary rather than
        # mid-word in whatever preceded.
        nl = text.rfind("\n", win_lo, start)
        if nl != -1:
            lo = nl + 1
    m = _SENTENCE_END_RE.search(text, end, min(len(text), end + _CONTEXT_MAX_FWD))
    hi = m.end() if m else min(len(text), end + _CONTEXT_MAX_FWD)
    return lo, hi


# Front matter — author lists, affiliations, correspondence blocks —
# abuts the first body sentence in poppler's extraction order, and
# supplies a plausible-looking sentence boundary ("...corresponding
# author. Email: ..."), so a citation in the opening sentence drags
# it in. Line breaks can't be used as block boundaries instead: in a
# multi-column layout a real sentence wraps across both lines and
# columns. Trim the markers that cannot occur mid-sentence.
_FRONT_MATTER_RE = re.compile(
    r"(?:\S+@\S+\.\w+|\bE-?mail\b|\bCorrespond(?:ence|ing\s+author)\b)",
    re.IGNORECASE)


def _strip_front_matter(s):
    """Drop a leading correspondence/affiliation fragment, keeping the
    body sentence that follows it."""
    last = None
    for m in _FRONT_MATTER_RE.finditer(s):
        last = m
    if last is None:
        return s
    tail = s[last.end():]
    # What follows the last marker is the block's tail-end punctuation
    # and initials — "; (P.M.) " — so skip to the first genuine word
    # start rather than trying to enumerate the punctuation. An
    # initial fails this test ("P." has no lowercase run), a real
    # opening word passes it.
    m = re.search(r"[A-Z][a-z]{2,}", tail)
    if m is None:
        return s
    return tail[m.start():]


def _tidy_context(s):
    """Flatten PDF-extracted text into one readable line: undo
    end-of-line hyphenation, collapse whitespace."""
    s = re.sub(r"(\w)[-\u2010\u2011]\s*\n\s*(\w)", r"\1\2", s)
    s = re.sub(r"(\w)[-\u2010\u2011]\s+(?=[a-z])", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def citation_context(page, rect):
    """The sentence of body text in which a citation appears — "how
    *this* paper characterised the work it is citing".

    `page` is a Poppler page (the viewer already holds the open
    document, so nothing is reopened); `rect` is the citation link's
    bounding box in PDF user space. Returns the cleaned-up sentence,
    or None when the page text can't be aligned or the rect lands on
    nothing.

    Path-independent: it starts from the rect, so it serves citations
    found via publisher link annotations just as well as the ones
    recovered from page text."""
    try:
        _, page_h = page.get_size()
        text, rects = _page_text_and_rects(page)
        if text is None:
            return None
        span = _offsets_for_rect(rects, rect, page_h)
        if span is None:
            return None
        lo, hi = _sentence_bounds(text, span[0], span[1])
        out = _tidy_context(_strip_front_matter(text[lo:hi]))
        return out or None
    except Exception:
        return None


_CITATION_TOKEN_RE = re.compile(r"\[\s*([\d\s,\-–—]+)\s*\]")


def expand_citation_token(token):
    """Expand an in-text citation like '[9-12]' or '[1, 3, 5-7]'
    into the explicit list of bibliography entry numbers it points
    to. Accepts the surrounding brackets or just the inner body.
    Unparseable parts are skipped silently.

    Used by the viewer to map a clicked citation in the body of the
    paper to one or more bibliography entries; bibliography entries
    themselves don't use ranges."""
    m = _CITATION_TOKEN_RE.search(token) if "[" in token else None
    body = m.group(1) if m else token
    body = body.replace("–", "-").replace("—", "-")
    nums = []
    for part in body.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                lo, hi = (int(x.strip()) for x in part.split("-", 1))
            except ValueError:
                continue
            if lo <= hi:
                nums.extend(range(lo, hi + 1))
        else:
            try:
                nums.append(int(part))
            except ValueError:
                continue
    return nums
