"""Does this printed reference describe this bibliographic record?

The judgement behind checking a manuscript's reference list. No GTK
here: the engine must run headless. Also home of the bibliography-entry
parsing helpers the viewer's citation popover uses.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from .importer import _title_found_in_text, _title_token_set


# --- Bibliography-entry → BibTeX-shaped record helpers -----------------
# Used by the citation popover when the user clicks "Add to library".
# Vancouver-style entries look like:
#   "Smith J, Jones K (2020) The clever paper. Nature 581:123-130"
# We need a best-effort split into authors / year / title / journal so
# we can hand a sensible record to bibtex_import.import_record.

_YEAR_PAREN_RE = re.compile(r"\((\d{4})\)\s*")
_TITLE_END_RE = re.compile(r"\.\s+(?=[A-Z])")

# Nature style: "Authors. Title. Journal Abbrev. Vol, pages (Year)." —
# the year sits at the very end and the journal is abbreviated (with
# internal periods), so the generic parse below (which anchors on a
# "(YYYY)" that precedes the title) recovers an empty title.
_YEAR_END_RE = re.compile(r"\((\d{4})\)\.?\s*$")
_VOL_PAGES_TAIL_RE = re.compile(r"\s+\d{1,4},\s*[A-Za-z]?\d[\w–—\-]*\s*$")
_SENTENCE_SPLIT_RE = re.compile(r"\.\s+(?=[A-Z0-9])")
# A personal author list carries the "Surname, I." shape; an
# organisational author ("wwPDB Consortium", "RCSB PDB") does not — used
# to decide whether find_doi should author-gate (group names never match
# the paper's real author list, so gating on them drops good matches).
_PERSONAL_AUTHOR_RE = re.compile(r"[A-Za-z]{2,},\s*[A-Z]\.")


def _looks_personal(authors_str):
    return bool(_PERSONAL_AUTHOR_RE.search(authors_str or ""))


def _split_nature_style(text):
    """Parse a Nature-style entry whose year sits at the end:
    "Authors. Title. Journal Abbrev. Vol, pages (Year).". Returns
    (authors, year, title, journal), or None when the shape doesn't fit.

    The title is the ". "-delimited segment with the most lowercase-
    initial words: titles carry articles/prepositions/verbs ("the",
    "of", "is") that author names and journal abbreviations don't. That
    separates it from author initials (which split into tiny "H"/"W"
    segments) and from short journal abbreviations even when a long
    author list would otherwise be the longest chunk."""
    ym = _YEAR_END_RE.search(text)
    if not ym:
        return None
    vm = _VOL_PAGES_TAIL_RE.search(text[:ym.start()].rstrip())
    if not vm:
        return None
    before_vol = text[:ym.start()][:vm.start()].strip()
    segs = [s.strip() for s in _SENTENCE_SPLIT_RE.split(before_vol) if s.strip()]
    if len(segs) < 2:
        return None

    def lower_words(seg):
        return sum(1 for w in seg.split() if w[:1].islower())

    ti = max(range(len(segs)),
             key=lambda i: (lower_words(segs[i]), len(segs[i])))
    title = segs[ti].rstrip(".").strip()
    if len(title) < 8:
        return None
    authors_str = ". ".join(segs[:ti]).strip()
    journal = ". ".join(segs[ti + 1:]).strip().rstrip(".")
    return authors_str, int(ym.group(1)), title, journal


def _split_entry_text(text):
    """Best-effort (authors_str, year, title, journal) for a Vancouver-
    style bibliography entry. Returns (None, None, None, None) when
    the year pattern is missing — that's our anchor and without it
    the rest is too unreliable to guess at."""
    text = text or ""
    nat = _split_nature_style(text)
    if nat is not None:
        return nat
    m = _YEAR_PAREN_RE.search(text)
    if not m:
        return None, None, None, None
    year = int(m.group(1))
    authors_str = text[:m.start()].strip().rstrip(",")
    # Cell-style bibliographies write "(2020). Title…" — the period
    # right after the year-paren combines with the leading space and
    # the capital T to satisfy `_TITLE_END_RE` at offset 0, eating
    # the entire title into `journal_etc` and leaving title empty.
    # Strip leading whitespace and periods so the search starts at
    # the title's first real character.
    rest = text[m.end():].lstrip(" \t.").strip()
    m2 = _TITLE_END_RE.search(rest)
    if m2:
        title = rest[:m2.start()].strip()
        journal_etc = rest[m2.end():].strip()
    else:
        title = rest.rstrip(".").strip()
        journal_etc = ""
    title = title.rstrip(".").strip()
    # "Journal Name 12:345-356" — keep the journal name only.
    journal = re.split(r"\s+\d", journal_etc, maxsplit=1)[0].strip()
    return authors_str, year, title, journal


def _author_surnames(authors_str):
    """First word of each comma-separated author becomes the surname.
    "Smith J, van Dijk AA, Anand-Apte B" → ["Smith", "van", "Anand-Apte"].
    Heuristic — good enough to feed `find_doi`'s author-overlap gate.

    Cell-style entries use Vancouver-with-year and connect the last
    two authors with "and": "Aldridge, S., and Teichmann, S.A.".
    Strip leading "and"/"&" connectors and skip comma-chunks that
    are pure initials ("S.", "S.A.", "M.-A.") so we end up with
    ["Aldridge", "Teichmann"] instead of ["Aldridge", "S.", "and",
    "S.A."]."""
    if not authors_str:
        return []
    out = []
    for chunk in authors_str.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        words = chunk.split()
        while words and words[0].lower() in ("and", "&"):
            words = words[1:]
        if not words:
            continue
        first = words[0]
        # Skip pure-initial chunks like "S.", "S.A.", "M.-A.".
        if re.fullmatch(r"[A-Z]\.(?:[\s\-]?[A-Z]\.)*", first):
            continue
        out.append(first)
    return out


# --- Is this record the paper the entry describes? ---------------------

@dataclass
class Match:
    same: bool = False         # passes the lenient same-paper test
    exact: bool = False        # every printed field agrees after normalisation only
    year_differs: bool = False  # same paper, but no printed year within 1 of the record's
    differences: list = field(default_factory=list)  # human strings, empty when exact


_PARTICLES = {"van", "von", "der", "den", "de", "del", "della", "di", "da",
              "du", "la", "le", "ter", "ten", "bin", "ibn", "al", "el",
              "dos", "das", "do", "st"}
_YEAR_TOKEN_RE = re.compile(r"(?<!\d)(?:18|19|20)\d\d(?!\d)")
# Vancouver authors ("Jumper J, Evans R") carry no period after the
# initials, which _PERSONAL_AUTHOR_RE does not recognise.
_VANCOUVER_AUTHOR_RE = re.compile(r"[A-Za-z]{2,}\s+[A-Z]{1,3}\s*[,.]")
# "Surname, I." in any script (_PERSONAL_AUTHOR_RE is Latin-only).
_ANY_SCRIPT_AUTHOR_RE = re.compile(r"[^\W\d_]{2,},\s*[^\W\d_]\.")
# Letters NFKD does not decompose; folded to their usual transliteration.
_FOLD = str.maketrans({
    "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE",
    "œ": "oe", "Œ": "OE", "ß": "ss", "ł": "l",
    "Ł": "L", "đ": "d", "Đ": "D", "ı": "i",
    "þ": "th", "Þ": "TH"})
# A split "title" ending in volume and pages is a journal tail.
_TITLE_TAIL_RE = re.compile(r"\s\d{1,4}\s*[,:]\s*[A-Za-z]?\d[\w–—\-]*\s*$")
_NOT_LOWER = {"and", "et", "al"} | _PARTICLES


def _strip_marks(text):
    text = unicodedata.normalize("NFKD", (text or "").translate(_FOLD))
    return "".join(c for c in text if not unicodedata.combining(c))


def _norm(text, join_hyphens=True):
    """Comparison form: no diacritics, lowercase, no markup, hyphenation
    joined, every non-alphanumeric run a single space. With
    join_hyphens=False a hyphen broken across lines stays a word break
    (the line-break fell at a real hyphen, as in "Cryo-\\nEM")."""
    text = _strip_marks(text)
    text = re.sub(r"<[^>]*>", "", text)
    if join_hyphens:
        text = re.sub(r"-[ \t]*\n\s*", "", text)
        text = re.sub(r"(?<=\w)-[ \t]+(?=\w)", "", text)
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def _record_surname(first_author):
    """Family name of "John Jumper", "Jumper, John" or "Anna van der Berg"."""
    name = (first_author or "").strip()
    if not name:
        return ""
    if "," in name:
        return name.split(",", 1)[0].strip()
    words = name.split()
    i = len(words) - 1
    while i > 0 and words[i - 1].lower() in _PARTICLES:
        i -= 1
    return " ".join(words[i:])


def _contains_phrase(haystack_norm, phrase_norm):
    return bool(phrase_norm) and \
        " {} ".format(phrase_norm) in " {} ".format(haystack_norm)


def _authors_are_personal(entry_text, authors_str):
    head = authors_str if authors_str is not None else entry_text[:120]
    folded = _strip_marks(head)
    return (_looks_personal(folded)
            or bool(_VANCOUVER_AUTHOR_RE.search(folded))
            or bool(_ANY_SCRIPT_AUTHOR_RE.search(head)))


def _first_page(pages):
    return re.split(r"[-–—]", str(pages or ""), maxsplit=1)[0].strip()


def _standalone_number(number, text):
    """The number as its own digit run: "66" is found in "D66" and "66,"."""
    return bool(re.search(r"(?<!\d)" + re.escape(number) + r"(?!\d)", text))


def _plausible_title(title):
    """Is this split-out segment a printed title, not a journal tail or
    an author fragment? Titles are several words, at least one of them
    a lowercase-initial content word ("of", "with", "structure")."""
    title = (title or "").strip()
    if not title or _TITLE_TAIL_RE.search(title):
        return False
    words = title.split()
    if len(words) < 3:
        return False
    return any(w[:1].islower() and w not in _NOT_LOWER for w in words)


def _word_count_text(text):
    return re.findall(r"[\w']+", text.lower())


def _title_words_matching(title, entry_text):
    tokens = _title_token_set(title)
    haystack = set(_word_count_text(entry_text))
    return sum(1 for t in tokens if t in haystack), len(tokens)


def same_paper(entry_text, record, printed_doi=None, found_by_search=False):
    """Judge whether `record` is the paper `entry_text` prints.

    `same` is the lenient test; `exact` is true only when every printed
    field agrees after normalisation alone. Whatever a lenient rule
    accepted is listed in `differences`, so a loose match can never pass
    for an exact one. Missing evidence gives a loose match, never
    `same=False`; that needs something printed that disagrees with the
    record (surname, title, or volume and page on a titleless entry).
    A year more than one away from the record's sets `year_differs`
    instead of failing the match. Volume and pages are not compared
    when the entry prints a title: formats differ too much."""
    entry_text = entry_text or ""
    record = record or {}
    diffs = []
    entry_n = _norm(entry_text)

    def no(reason):
        return Match(differences=[reason])

    # Author: the record's first author's family name, as a whole phrase.
    authors = record.get("authors") or [""]
    surname_raw = _record_surname(record.get("first_author") or authors[0])
    surname = _norm(surname_raw)
    authors_str, _y, split_title, _j = _split_entry_text(entry_text)
    if not surname or not _authors_are_personal(entry_text, authors_str):
        diffs.append("organisation as author")
    elif not _contains_phrase(entry_n, surname):
        return no("surname {} not printed".format(surname_raw))

    # Year (judged first: the numbers rule below reports whether it held).
    years = sorted({int(y) for y in _YEAR_TOKEN_RE.findall(entry_text)})
    try:
        rec_year = int(record.get("year")) if record.get("year") else None
    except (TypeError, ValueError):
        rec_year = None
    year_diffs = []
    year_differs = False
    year_ok = False
    if rec_year is None:
        year_diffs.append("record has no year")
    elif not years:
        year_diffs.append("no year printed")
    elif rec_year in years:
        year_ok = True
    else:
        nearest = min(years, key=lambda y: (abs(y - rec_year), y))
        year_ok = abs(nearest - rec_year) <= 1
        year_differs = not year_ok
        year_diffs.append("year printed {}, record {}".format(nearest, rec_year))

    # Title.
    rec_title = (record.get("title") or "").strip()
    title_n = _norm(rec_title)
    split_title = (split_title or "").strip()
    titled = _plausible_title(split_title)
    # A title that can be told apart from the printed tail only when the
    # parse produced something; None means the entry did not parse at all.
    unparsed = authors_str is None and not split_title
    numbers_decide = False
    if not title_n:
        diffs.append("record has no title")
        numbers_decide = True
    else:
        found_variant = None
        for join in (True, False):
            if _contains_phrase(_norm(entry_text, join), title_n):
                found_variant = join
                break
        if found_variant is not None:
            if titled:
                split_n = _norm(split_title, found_variant)
                if split_n != title_n and _contains_phrase(split_n, title_n):
                    extra = len(split_n.split()) - len(title_n.split())
                    diffs.append("title: {} extra word{} printed".format(
                        extra, "" if extra == 1 else "s"))
        elif _title_found_in_text(rec_title, entry_text):
            hits, total = _title_words_matching(rec_title, entry_text)
            diffs.append("title: {} of {} words match".format(hits, total))
        elif titled:
            return no("title not found in entry")
        else:
            numbers_decide = True
            if unparsed:
                diffs.append("title not found; matched on surname, year, "
                             "volume, page")
            elif found_by_search:
                diffs.append("no title printed; matched on surname, year, "
                             "volume, page")

    # Entries that print no title (or whose title cannot be compared)
    # are matched on volume and first page.
    if numbers_decide:
        volume = str(record.get("volume") or "").strip()
        page = _first_page(record.get("pages"))
        if volume and page:
            if not (_standalone_number(volume, entry_text)
                    and _standalone_number(page, entry_text)):
                return no("volume {} and page {} not printed".format(volume, page))
        else:
            diffs.append("record has no volume or pages; matched on surname "
                         + ("and year" if year_ok else "only"))
    diffs.extend(year_diffs)

    return Match(same=True, exact=not diffs, year_differs=year_differs,
                 differences=diffs)


_NOT_ARTICLE_RE = re.compile(
    r"\bthesis\b|dissertation|\bISBN|edited by|\(eds|eds\.\)"
    r"|\bversion\s*\d|github\.com|zenodo|available at|accessed",
    re.IGNORECASE)
_NOT_ARTICLE_CASE_RE = re.compile(r"\bPress\b")
_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
_VOLUME_RE = re.compile(r"\b\d{1,4}\s*[,:]\s*[A-Za-z]?\d|\d\(\d+\)|\bvol", re.IGNORECASE)


def looks_like_article(entry_text):
    """False for entries that cannot sensibly be looked up as a journal
    article: theses, books, software, web pages. Errs towards True."""
    text = (entry_text or "").strip()
    if len(text) < 20:
        return False
    if _NOT_ARTICLE_RE.search(text) or _NOT_ARTICLE_CASE_RE.search(text):
        return False
    if _URL_RE.search(text) and not _VOLUME_RE.search(_URL_RE.split(text)[0]):
        return False
    return True
