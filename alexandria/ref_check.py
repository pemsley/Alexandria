"""Does this printed reference describe this bibliographic record?

The judgement behind checking a manuscript's reference list. No GTK
here: the engine must run headless. Also home of the bibliography-entry
parsing helpers and the DOI-finding chain the viewer's citation popover
uses.
"""

import concurrent.futures
import dataclasses
import functools
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from . import metrics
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


_STRATEGIES = ("entry-doi", "author-year", "crossref-biblio", "title-search")


def find_entry_doi(entry, use_printed=True, failed=None, after=None):
    """(doi, strategy) for a bibliography entry, or (None, None). The
    one copy of the DOI-finding chain, shared by the viewer's citation
    popover, `check_refs.py` and the reference check:

    - "entry-doi": the DOI printed in the entry (skipped when
      `use_printed` is False);
    - "author-year": first-author surname + year + soft journal match,
      for author-year styles with no title (Acta Cryst, IUCr);
    - "crossref-biblio": Crossref's bibliographic matcher on the whole
      entry text, surname-gated; handles most numbered / Vancouver /
      Nature styles;
    - "title-search": OpenAlex title search on the heuristic title /
      author / year split of the entry, for what Crossref misses,
      notably organisation-authored papers ("wwPDB Consortium ..."),
      where the author gate is dropped (a group name never matches
      the real author list) and title + journal + year carry it.

    A hit is not evidence that it is the paper printed: the finders
    accept weak matches. Never enters strict mode itself. Inside
    `metrics.strict_lookups()` a strategy whose request failed raises
    `LookupFailed`; the chain goes on to the next one (so Crossref
    still answers while OpenAlex is paused), and raises the first
    failure only when no strategy found a DOI, since "nothing found"
    would then rest on an incomplete search. Pass a list as `failed`
    to have the name of each strategy that failed appended to it: a
    hit found after a failure came from an incomplete search too.
    Outside strict mode nothing raises.

    `after` names the last strategy already tried, for a caller that
    rejected its hit: the chain resumes with the next strategy, and
    raises only for failures among those it then runs."""
    start = _STRATEGIES.index(after) + 1 if after else 0
    if use_printed and entry.get("doi") and start == 0:
        return entry["doi"], "entry-doi"
    text = entry.get("text") or ""
    searches = []
    if entry.get("surname") and entry.get("year"):
        searches.append(("author-year", lambda: metrics.find_doi_by_author_year(
            entry["surname"], entry["year"], journal=entry.get("journal"))))
    searches.append(("crossref-biblio",
                     lambda: metrics.find_doi_by_citation(text)))
    searches.append(("title-search", lambda: _title_search(text)))
    failure = None
    for strategy, search in searches:
        if _STRATEGIES.index(strategy) < start:
            continue
        try:
            doi = search()
        except metrics.LookupFailed as e:
            failure = failure or e
            if failed is not None:
                failed.append(strategy)
            continue
        if doi:
            return doi, strategy
    if failure is not None:
        raise failure
    return None, None


def _title_search(text):
    authors_str, year, title, journal = _split_entry_text(text)
    if not title:
        return None
    surnames = (_author_surnames(authors_str)
                if _looks_personal(authors_str) else [])
    return metrics.find_doi(
        title, year=year, author_names=surnames, journal=journal or None)


# --- Is this record the paper the entry describes? ---------------------
#
# No attempt is made to tell which citation style an entry is in, or
# where its title sits. The question is what in the entry the record
# explains (its authors, title, journal, year, volume and pages), and
# what is left over.

@dataclass
class Match:
    same: bool = False         # passes the lenient same-paper test
    exact: bool = False        # every printed field agrees after normalisation only
    year_differs: bool = False  # same paper, but no printed year within 1 of the record's
    differences: list = field(default_factory=list)  # human strings, empty when exact


_PARTICLES = {"van", "von", "der", "den", "de", "del", "della", "di", "da",
              "du", "la", "le", "ter", "ten", "bin", "ibn", "al", "el",
              "dos", "das", "do", "st"}
# Letters NFKD does not decompose; folded to their usual transliteration.
_FOLD = str.maketrans({
    "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE",
    "œ": "oe", "Œ": "OE", "ß": "ss", "ł": "l",
    "Ł": "L", "đ": "d", "Đ": "D", "ı": "i",
    "þ": "th", "Þ": "TH"})
# Links and identifiers: their digits and words are not evidence.
_LINK_RE = re.compile(
    r"https?://\S+|\bwww\.\S+|\bdoi:\s*\S+|\b10\.\d{4,9}/\S+"
    r"|\bPMID:?\s*\d+|\bPMCID:?\s*PMC\d+|\bPMC\d+|\barXiv:\s*\S+",
    re.IGNORECASE)
_ORG_RE = re.compile(
    r"\b(?:consortium|group|team|collaboration|project|committee|initiative"
    r"|society|association|network|council|organi[sz]ation|institute"
    r"|centre|center|laboratory|working|task force)\b")
_STOP = frozenset("""
    with from into onto upon that this these those their there which what
    when where while have been were than then they them also through about
    between under over after before during without within among across
    against toward towards other some such only very both each more most
    does being here""".split())
_BIBLIO = frozenset("""
    vol volume pages page issue number part suppl supplement press epub
    ahead print published publication online article eds edition editor
    editors others
    preprint submitted accepted preparation unpublished erratum corrigendum
    pubmed pmid pmcid medline crossref google scholar ecollection
    manuscript forthcoming review under posted private communication
    personal biorxiv arxiv chemrxiv medrxiv
    january february march april june july august sept september october
    november december""".split())
_NAME_PARTICLES = frozenset("""
    van der den von de del della di du la le ter ten und and et al
    binti bint dela delos delle degli dalla""".split())
# Words that are evidence of nothing: not of a title, not unexplained.
_NOT_EVIDENCE = _STOP | _BIBLIO | _NAME_PARTICLES
_DIGITS_RE = re.compile(r"[0-9]+")
# When the record's title is neither found nor close: this many entry
# words that the record's authors, journal and bibliographic words do
# not explain (words of its title included, since the title itself is
# not what is printed) mean something else is printed where a title
# would be. Fewer, and the entry prints no title.
_SOMETHING_ELSE = 3
# When the record's title is found: this many entry words the record
# does not explain at all stop it being exact.
_EXTRA_WORDS = 2
# When the record's title is neither found nor close: this many
# lowercase-initial content words, as printed, are a printed title
# whatever the record explains. Titles are sentence-case prose; author
# lists and journal abbreviations are capitalised.
_PROSE_WORDS = 2
# Fewer lowercase words than this, and no residue, with nothing printed
# disagreeing, are stray words ("early view"), not a title.
_FEW_PROSE_WORDS = 3
# Significant words a record's title needs before finding it printed in
# full outweighs a first author who is not printed ("Introduction" does
# not).
_TITLE_OF_SUBSTANCE = 3
# ä/ö/ü transliterated the German way, for the surname test.
_UMLAUT_E = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue",
                           "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"})
# The section a record's journal names: a capital letter after
# "Section"/"Sect"/"Series"/"Ser"/"Part", as the journal's last word
# ("Physical Review B"), or right before a colon ("Society B: ...").
# "Chemistry – A European Journal" names none.
_RECORD_SECTION_RES = (
    re.compile(r"\b(?:Section|Sect|Series|Ser|Part)\.?\s+([A-Z])(?![\w'’-])"),
    re.compile(r"(?<![\w.'’-])([A-Z])\W*$"),
    re.compile(r"(?<![\w.'’-])([A-Z]):"),
)
# The section an entry prints: after "Sect."/"Section"/"Ser."/"Part".
_PRINTED_SECTION_RE = re.compile(
    r"\b(?:Sect|Section|Ser|Part)\.?\s*([A-Z])(?![\w'’-])")

_AGREE, _NEAR, _OFF, _NONE = "agree", "near", "off", "none"
_ABSENT, _UNPRINTED, _DISAGREE = "record lacks it", "not printed", "disagree"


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


def _tokens(text):
    """Comparison words of a record field, hyphenated words also joined:
    "Cryo-EM" gives cryo, em and cryoem."""
    text = str(text or "")
    return (set(_norm(text).split())
            | set(_norm(re.sub(r"[-‐‑]", "", text)).split()))


def _umlaut_e(text):
    return unicodedata.normalize("NFC", text or "").translate(_UMLAUT_E)


def _name_units(names):
    """One unit per word of each author's name, holding that word's
    spellings under both umlaut transliterations ("Müller" and "Mueller"
    both give muller and mueller); a unit explains one printed word.
    Hyphenated names also give their joined form ("romeraparedes")."""
    units = []
    for name in names:
        plain = _norm(name).split()
        german = _norm(_umlaut_e(name)).split()
        if len(german) != len(plain):
            german = plain
        for p, g in zip(plain, german):
            units.append({p, g} | {re.sub(r"([aou])e", r"\1", f) for f in (p, g)})
        units.extend({w} for w in _norm(re.sub(r"[-‐‑]", "", name)).split()
                     if w not in plain)
    return units


def _prose_words(text, journal_words):
    """Lowercase-initial content words of four letters or more, as
    printed (links already stripped). A word with a full stop that
    abbreviates a word of the record's journal ("anorg." for
    "anorganische") is a journal abbreviation, not prose."""
    text = re.sub(r"<[^>]*>", " ", unicodedata.normalize("NFC", text))
    out = []
    for m in re.finditer(r"[^\W_]+", text):
        w = m.group()
        if (len(w) < 4 or not w.isalpha() or not w[0].islower()
                or w.lower() in _NOT_EVIDENCE):
            continue
        folded = _norm(w)
        if text[m.end():m.end() + 1] == "." and any(
                len(folded) < len(j) and _abbreviates(folded, j)
                for j in journal_words):
            continue
        out.append(w)
    return out


def _section_mismatch(text, volume, journal):
    """A section letter the entry prints that the record's journal
    contradicts, as a reason; None when they agree, or when either side
    names no section. The entry prints one on the volume ("C71", "D 66"),
    after "Sect."/"Section"/"Ser."/"Part", or before a year that comes
    right before the volume (ACS: "J. Phys. Chem. A 2019, 123")."""
    journal = str(journal or "")
    sections = {m for rx in _RECORD_SECTION_RES for m in rx.findall(journal)}
    if not sections:
        return None
    printed = set(_PRINTED_SECTION_RE.findall(text))
    if volume is not None:
        on_volume = r"0*{}(?![0-9])".format(volume)
        printed |= set(re.findall(
            r"(?<![A-Za-z0-9])([A-Z])[ \u00a0]?" + on_volume, text))
        printed |= set(re.findall(
            r"(?<![A-Za-z0-9])([A-Z])[ ,\u00a0]*(?:18|19|20)[0-9]{2}[ ,;:\u00a0]+"
            + on_volume, text))
    wrong = sorted(printed - sections)
    if not wrong:
        return None
    return "journal section {} printed, record is section {}".format(
        " and ".join(wrong), " or ".join(sorted(sections)))


def _agree_text(names):
    if len(names) == 1:
        return names[0] + " agrees"
    return "{} and {} agree".format(", ".join(names[:-1]), names[-1])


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


def _abbreviates(token, word):
    """"cryst" abbreviates "crystallographica", "natl" "national": same
    first letter, and the token's letters appear in the word in order."""
    if not word or token[0] != word[0] or len(token) > len(word):
        return False
    rest = iter(word)
    return all(c in rest for c in token)


def _paired(items, slots, fits):
    """Indexes of `items` in a largest one-to-one pairing with `slots`."""
    owner = {}

    def place(i, seen):
        for j, slot in enumerate(slots):
            if j not in seen and fits(items[i], slot):
                seen.add(j)
                if j not in owner or place(owner[j], seen):
                    owner[j] = i
                    return True
        return False
    return {i for i in range(len(items)) if place(i, set())}


def _unexplained(entry_norm, title_known, name_units, journal_words):
    """Printed words the record does not account for, in printed order.
    Words under four letters, numbers, stop-words, bibliographic words,
    name particles and words in `title_known` never count. Each word of
    an author's name and each word of the journal explains one printed
    word: exact spellings first, then abbreviations of the journal words
    left over ("cryst" for "crystallographica"). So the journal "Proteins"
    explains "Proteins" or "Protein", not both."""
    names = list(name_units)
    journal = list(journal_words)
    pending = []
    for tok in entry_norm.split():
        if (len(tok) < 4 or any(c.isdigit() for c in tok)
                or tok in _NOT_EVIDENCE or tok in title_known):
            continue
        unit = next((u for u in names if tok in u), None)
        if unit is not None:
            names.remove(unit)
        elif tok in journal:
            journal.remove(tok)
        else:
            pending.append(tok)
    paired = _paired(pending, journal, _abbreviates)
    return [t for i, t in enumerate(pending) if i not in paired]


def _whole_number(value):
    """int of a purely numeric field ("596", 2021), else None."""
    text = str(value if value is not None else "").strip()
    return int(text) if re.fullmatch(r"[0-9]+", text) else None


def _page_value(page):
    """A first page to compare: an int ("583"), or for an article number
    or letter-prefixed page ("eabm4805", "D439") the whole word, never
    the digits inside it. None when there is nothing to compare."""
    number = _whole_number(page)
    if number is not None:
        return number
    word = _norm(page)
    return word if re.fullmatch(r"[a-z]*[0-9][a-z0-9]*", word) else None


def _first_page(pages):
    return re.split(r"[-–—]", str(pages or ""), maxsplit=1)[0].strip()


def _last_page(pages):
    parts = re.split(r"[-–—]", str(pages or ""), maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


def _ints(value):
    return [int(d) for d in _DIGITS_RE.findall(str(value or ""))]


def _number_state(value, printed, unexplained):
    """Volume or first page: printed, not printed, or contradicted. With
    every printed number accounted for (years, the record's volume,
    issue and pages), a missing field is simply not printed; a number
    nothing explains is where it was printed differently. `printed`
    holds the entry's digit runs as ints and its words as strings."""
    if value is None:
        return _ABSENT
    if value in printed:
        return _AGREE
    return _DISAGREE if unexplained else _UNPRINTED


def _unprinted_text(name, state):
    return "record has no " + name if state == _ABSENT else name + " not printed"


def same_paper(entry_text, record, printed_doi=None, found_by_search=False):
    """Judge whether `record` is the paper `entry_text` prints.

    `same` is the lenient test; `exact` is true only when every printed
    field agrees after normalisation alone. Whatever a lenient rule
    accepted is listed in `differences`, so a loose match can never pass
    for an exact one, and a `same=False` carries its reason there too.

    The entry is never parsed into fields. The record's title is found
    as a phrase (exact), mostly found (partial), or absent; when absent,
    something else is printed where a title would be if the entry has
    lowercase prose, or enough words the record cannot explain, and
    otherwise no title is printed at all (two stray lowercase words with
    nothing to compare and nothing disagreeing count as no title). A
    different title is loose when nothing printed disagrees and volume
    or page agrees. An entry with no title is matched on volume, first
    page and any journal section letter on the volume ("C71"); volume
    and pages are not compared when the title is found (formats differ
    too much between sources). The record's first-author surname must
    be printed, except that a title printed in full, or (no other title
    printed) volume and first page both agreeing, outweigh it: the match
    is then loose and names the record's first author."""
    record = record or {}
    text = _LINK_RE.sub(" ", entry_text or "")
    variants = [_norm(text), _norm(text, join_hyphens=False)]
    diffs = []

    def no(reason):
        return Match(differences=[reason])

    # 1. Surname.
    authors = [str(a) for a in (record.get("authors") or [])
               if a and str(a).strip()]
    first_author = str(record.get("first_author")
                       or (authors[0] if authors else "")).strip()
    surname_raw = _record_surname(first_author)
    surname = _norm(surname_raw)
    surnames = {surname, _norm(_umlaut_e(surname_raw))}
    text_e = _umlaut_e(text)
    haystacks = variants + [_norm(text_e), _norm(text_e, join_hyphens=False)]
    surname_checked = False
    surname_missing = False
    if not surname:
        diffs.append("record lists no authors")
    elif _ORG_RE.search(_norm(first_author)):
        diffs.append("organisation as author")
    elif not any(_contains_phrase(v, s) for v in haystacks for s in surnames):
        # Decided once the title and numbers are in (step 4).
        surname_missing = True
    else:
        surname_checked = True

    # 2. Title evidence.
    name_units = _name_units(authors or [first_author])
    journal_words = _norm(record.get("journal")).split()
    rec_title = str(record.get("title") or "").strip()
    title_n = _norm(rec_title)
    title_known = _tokens(rec_title)
    title_words = _title_token_set(title_n)

    def title_words_found():
        return max(len(title_words & set(v.split())) for v in variants)

    title_hits = []
    left = []
    exact_in = [v for v in variants if _contains_phrase(v, title_n)]
    if not title_n:
        diffs.append("record has no title")
        title = _NONE
    elif exact_in:
        title = "exact"
        extra = min((_unexplained(v, title_known, name_units, journal_words)
                     for v in exact_in), key=len)
    elif any(_title_found_in_text(title_n, v) for v in variants):
        title = "partial"
    else:
        # The record's title is not printed, so its words explain
        # nothing: any that do appear are part of some other title.
        left = min((_unexplained(v, set(), name_units, journal_words)
                    for v in variants), key=len)
        title_hits = [w for w in left if w in title_known]
        prose = len(_prose_words(text, journal_words))
        title = ("different" if len(left) >= _SOMETHING_ELSE
                 or prose >= _PROSE_WORDS
                 else _NONE)

    # 3. Number evidence.
    runs = _DIGITS_RE.findall(text)
    printed = [int(r) for r in runs]
    year_like = [int(r) for r in runs if len(r) == 4 and 1800 <= int(r) <= 2099]
    volume = _whole_number(record.get("volume"))
    page = _page_value(_first_page(record.get("pages")))
    explained = set(_ints(record.get("volume")) + _ints(record.get("issue"))
                    + _ints(record.get("pages")))
    last = _last_page(record.get("pages"))
    if isinstance(page, int) and page in printed and re.fullmatch(r"[0-9]+", last):
        # "583-9" and "583-89" abbreviate the last page 589.
        explained |= {int(last[-k:]) for k in range(1, len(last))}
    rec_year = _whole_number(record.get("year"))
    years = {y for y in year_like if y == rec_year or y not in explained}
    unexplained_numbers = [n for n in printed
                           if n not in years and n not in explained]

    year_differs = False
    year_diffs = []
    if rec_year is None:
        year = _NONE
        year_diffs.append("record has no year")
    elif rec_year in years:
        year = _AGREE
    elif not years:
        year = _NONE
        year_diffs.append("no year printed")
    else:
        nearest = min(years, key=lambda y: (abs(y - rec_year), y))
        year = _NEAR if abs(nearest - rec_year) <= 1 else _OFF
        year_differs = year == _OFF
        year_diffs.append("year printed {}, record {}".format(nearest, rec_year))

    printed_all = set(printed).union(*(v.split() for v in variants))
    v_state = _number_state(volume, printed_all, unexplained_numbers)
    p_state = _number_state(page, printed_all, unexplained_numbers)
    section_wrong = _section_mismatch(text, volume, record.get("journal"))
    if section_wrong:
        v_state = _DISAGREE

    # 4. Decision.
    if (title == "different" and len(left) < _SOMETHING_ELSE
            and prose < _FEW_PROSE_WORDS
            and _DISAGREE not in (v_state, p_state) and year != _OFF
            and _AGREE not in (v_state, p_state)):
        # Only a couple of lowercase words ("early view", "For recent
        # reviews, see:") said a title was printed, nothing printed
        # disagrees, and no number agrees either, so the rule for a
        # different title would call it another paper: matched as an
        # entry with no title instead, the unexplained words named. (With
        # volume or page agreeing it is loose as a different title.)
        title = _NONE
    if surname_missing:
        # A different first author alone does not make another paper when
        # the title is printed in full, or (no other title printed) when
        # volume and first page both agree: given and family names
        # swapped, "Berg, A. van der", half of a double surname, a
        # consortium for its first member. A different title as well is
        # another paper.
        if not ((title == "exact" and len(title_words) >= _TITLE_OF_SUBSTANCE)
                or (title in (_NONE, "partial")
                    and v_state == p_state == _AGREE)):
            return no("surname {} not printed".format(surname_raw))
        diffs.append("record's first author {} not printed".format(first_author))
    if title == "exact":
        if len(extra) >= _EXTRA_WORDS:
            diffs.append("{} words printed that are not in the record: {}".format(
                len(extra), ", ".join(extra[:5])))
    elif title == "partial":
        found = title_words_found()
        diffs.append("title wording differs from record"
                     if found == len(title_words)
                     else "title: {} of {} words match".format(
                         found, len(title_words)))
    elif title == "different":
        # Loose when nothing printed disagrees and volume or page agrees.
        if (_DISAGREE in (v_state, p_state) or year not in (_AGREE, _NEAR)
                or _AGREE not in (v_state, p_state)):
            return no("title not found in entry")
        found = title_words_found()
        agreed = [n for n, ok in (("year", year == _AGREE),
                                  ("volume", v_state == _AGREE),
                                  ("page", p_state == _AGREE)) if ok]
        diffs.append("{}; {}".format(
            "title differs from record ({} of {} words match)".format(
                found, len(title_words)) if found
            else "record title not found among the printed words",
            _agree_text(agreed)))
        diffs.extend(_unprinted_text(n, st) for n, st in
                     (("volume", v_state), ("page", p_state)) if st != _AGREE)
    else:
        if title_hits:
            diffs.append("title: {} of {} words match".format(
                title_words_found(), len(title_words)))
        # Exact without a title only when every printed word is explained.
        stray = [w for w in left if w not in title_known]
        if stray:
            diffs.append("{} printed word{} not explained by the record: {}"
                         .format(len(stray), "" if len(stray) == 1 else "s",
                                 ", ".join(stray[:5])))
        wrong = [w for w, s in (("volume {}".format(volume),
                                 v_state if not section_wrong else None),
                                ("page {}".format(page), p_state))
                 if s == _DISAGREE]
        reasons = [section_wrong] if section_wrong else []
        if wrong:
            reasons.append(" and ".join(wrong) + " not among the numbers printed")
        if reasons:
            return Match(differences=reasons)
        if v_state == p_state == _AGREE:
            if found_by_search and not title_hits:
                diffs.append("no title printed; matched on surname, year, "
                             "volume, page")
        elif _AGREE in (v_state, p_state):
            diffs.append(_unprinted_text("page", p_state)
                         if v_state == _AGREE
                         else _unprinted_text("volume", v_state))
        else:
            if year == _OFF:
                return no("{}; nothing else to compare".format(year_diffs[0]))
            if v_state == p_state == _ABSENT:
                what = "record has no volume or pages"
            elif v_state == p_state == _UNPRINTED:
                what = "volume and page not printed"
            else:
                what = "{}, {}".format(
                    _unprinted_text("volume", v_state),
                    _unprinted_text("page", p_state))
            basis = [w for w, ok in (("surname", surname_checked),
                                     ("year", year in (_AGREE, _NEAR))) if ok]
            diffs.append("{}; {}".format(what, (
                "matched on surname and year" if len(basis) == 2
                else "matched on {} only".format(basis[0]) if basis
                else "nothing printed to match on")))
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
# A volume, then pages or an article number: "596, 583", "596:583-9",
# "17(3): e1008795", "D66, 486", "7:eabc1234", "99, 014101", and
# Elsevier's "431 (2019) 100".
_VOLUME_PAGES_RE = re.compile(
    r"(?<![\w.])[A-Z]?\d{1,5}\s*(?:\(\s*[\w/–-]+\s*\))?\s*[,:;]\s*"
    r"(?:pp?\.\s*)?[A-Za-z]{0,4}\d"
    r"|(?<![\w.])\d{1,5}\s*\(\s*(?:18|19|20)\d{2}\s*\)\s*[A-Za-z]{0,4}\d")
_PREPRINT_RE = re.compile(
    r"\b(?:bioRxiv|medRxiv|arXiv|chemRxiv|Research\s+Square|SSRN|preprint)\b",
    re.IGNORECASE)
_YEAR_RE = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")


def looks_like_article(entry_text):
    """True only on positive evidence that an entry with no DOI is a
    journal article or a preprint, and so worth searching for: a volume
    followed by pages or an article number, or a preprint server's name,
    either with a year somewhere. Theses, books, software and web pages
    say so too. Errs towards False (not checked), never towards a search
    whose empty answer would read as "not found"."""
    text = (entry_text or "").strip()
    if len(text) < 20:
        return False
    if _NOT_ARTICLE_RE.search(text) or _NOT_ARTICLE_CASE_RE.search(text):
        return False
    if _URL_RE.search(text) and not _VOLUME_RE.search(_URL_RE.split(text)[0]):
        return False
    bare = _LINK_RE.sub(" ", text)
    if not _YEAR_RE.search(bare):
        return False
    return bool(_VOLUME_PAGES_RE.search(bare) or _PREPRINT_RE.search(text))


# --- What may leave the machine --------------------------------------------
#
# A printed DOI is sent to Crossref, OpenAlex and doi.org, and an entry's
# text to the finders. What the parser hands over is whatever it took for
# the reference list, so neither is sent unless it looks like what it
# should be.

_DOI_SHAPE_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_LETTER_RUN_RE = re.compile(r"[A-Za-z]{40,}")
_DOI_MAX_CHARS = 120
_UNREADABLE_DOI = "printed DOI could not be read reliably"
_FINDER_MAX_CHARS = 500
# Headings of what follows a reference list, when they turn up inside an
# entry's text: the parser stops the list at them, this is the backstop.
_END_HEADING_IN_TEXT_RE = re.compile(
    r"(?:figure\s+legends|figure\s+captions|legends\s+to\s+figures"
    r"|figures|tables|extended\s+data"
    r"|supplementary\s+(?:information|materials?|data|figures|tables)"
    r"|supporting\s+information|appendix|acknowledg(?:e)?ments"
    r"|author\s+contributions|competing\s+interests|data\s+availability"
    r"|funding|(?:fig(?:ure)?\.?|table)\s*S?\d+[a-z]?)\b",
    re.IGNORECASE)


def doi_readable(doi):
    """True when a printed DOI has a DOI's shape: "10.", a registrant of
    4-9 digits, "/", no space, at most 120 characters, and no run of 40
    or more letters (words glued on by text extraction). One that fails
    is never sent anywhere."""
    doi = (doi or "").strip()
    return bool(len(doi) <= _DOI_MAX_CHARS and _DOI_SHAPE_RE.match(doi)
                and not _LETTER_RUN_RE.search(doi))


def _finder_text(text):
    """The entry text a finder may send: cut where a heading of what
    follows a reference list starts ("Figure legends", "Table 1.",
    "Acknowledgements"), then to 500 characters. A heading counts when
    it is capitalised, does not follow a word ("International Tables")
    and is followed by the end, by ".", ":" or "|", or by a capital or a
    digit ("Funding of science" is a title)."""
    for m in _END_HEADING_IN_TEXT_RE.finditer(text):
        before = text[:m.start()].rstrip()
        after = text[m.end():].lstrip()
        if (m.group(0)[:1].isupper()
                and not (before and before[-1].isalpha())
                and (not after or after[0] in ".:|"
                     or after[0].isupper() or after[0].isdigit())):
            text = before
            break
    return text[:_FINDER_MAX_CHARS]


def _finder_entry(entry, strip_links=False):
    """`entry` as the finders may see it: its text cut (`_finder_text`)
    and no printed DOI. With `strip_links` (the printed DOI could not be
    read) every link and DOI-like token is taken out of the text first,
    as `same_paper` does before judging, so the unreadable DOI is not
    sent inside the text either."""
    text = entry.get("text") or ""
    if strip_links:
        text = " ".join(_LINK_RE.sub(" ", text).split())
    return dict(entry, text=_finder_text(text), doi=None)


# --- One entry to one verdict -------------------------------------------

# Most severe first. The first five are problems, findings a referee
# may report; the rest are not.
VERDICTS = ("retracted", "doi-elsewhere", "doi-not-found", "not-found",
            "details-differ", "unchecked", "ok-loose", "not-checked",
            "ok-exact")
PROBLEMS = VERDICTS[:5]

# Crossmark update types that flag the paper they point at, and how the
# reason says it. Corrections, errata and the like are not flagged.
_WITHDRAWN = {"retraction": "was retracted",
              "withdrawal": "was withdrawn",
              "partial_retraction": "was partially retracted"}
_CONCERN = "expression_of_concern"
_INCOMPLETE_DOI = "DOI printed or extracted incompletely"
_TRAILING_DOI = "DOI printed or extracted with trailing characters"
# A word of two letters or more: an entry with none besides its links
# prints nothing to compare a record with.
_WORD_RE = re.compile(r"[^\W\d_]{2,}")


@dataclass
class Lookups:
    """The network behind a check, injected so tests need none. Inside
    `live()` a lookup that could not be completed raises
    `metrics.LookupFailed`; it never reads as "nothing found"."""
    record: Callable[[str], dict | None]       # DOI -> record, Crossref first then OpenAlex
    find: Callable[..., tuple]                 # (entry, after=None) -> (doi, strategy, incomplete), printed DOI ignored
    registered: Callable[[str], bool]          # doi.org
    retracted: Callable[[list], set]           # batch, OpenAlex
    abstract: Callable[[str], str | None]      # lazy, for the pane

    @classmethod
    def live(cls) -> "Lookups":
        """Wired to `metrics`, every call inside `strict_lookups()`."""
        return cls(record=_strict(_live_record),
                   find=_strict(_live_find),
                   registered=_strict(_live_registered),
                   retracted=_strict(_live_retracted),
                   abstract=_strict(_live_abstract))


class RecordUnavailable(metrics.LookupFailed):
    """Crossref has no record of a DOI and OpenAlex, which might, could
    not be asked (paused, unkeyed, down). The engine then asks doi.org
    whether the DOI exists at all."""


def _strict(lookup):
    @functools.wraps(lookup)
    def call(*args, **kwargs):
        with metrics.strict_lookups():
            return lookup(*args, **kwargs)
    return call


def _live_record(doi):
    """One Crossref /works call gives the record, its most severe
    Crossmark update and the preprint relation; OpenAlex is asked only
    when Crossref has no record (DOIs registered elsewhere). When it
    cannot be asked, `RecordUnavailable` (the check then asks doi.org)."""
    doi = metrics._normalize_doi(doi)
    if not doi:
        return None
    msg = metrics._fetch_crossref_work_message(doi)
    if msg:
        return dict(metrics._work_from_crossref_message(msg, fallback_doi=doi),
                    crossmark=metrics._crossmark_from_message(msg),
                    published_doi=metrics.published_doi_from_message(msg),
                    source="crossref")
    try:
        work = metrics.fetch_work_by_doi(doi)
    except metrics.LookupFailed as e:
        raise RecordUnavailable(
            "Crossref has no record and OpenAlex could not be asked: "
            "{}".format(e)) from e
    if work:
        return dict(work, crossmark=None, published_doi=None,
                    source="openalex")
    return None


def _live_find(entry, after=None):
    """(doi, strategy, incomplete): `incomplete` when a strategy failed
    before one found the DOI (when none found one, the search raises).
    `after`: resume the chain after that strategy."""
    failed = []
    doi, strategy = find_entry_doi(entry, use_printed=False, failed=failed,
                                   after=after)
    return doi, strategy, bool(failed)


def _live_registered(doi):
    doi = metrics._normalize_doi(doi)
    if not doi:
        # doi_registered would read an empty DOI as "not registered".
        raise metrics.LookupFailed("no DOI to ask doi.org about")
    return metrics.doi_registered(doi)


def _live_retracted(dois):
    return metrics.retracted_dois(list(dois))


def _live_abstract(doi):
    doi = metrics._normalize_doi(doi)
    if not doi:
        return None
    return (metrics.fetch_work_by_doi(doi) or {}).get("abstract") or None


@dataclass
class RefResult:
    entry: dict
    verdict: str
    record: dict | None = None        # what the printed DOI resolves to, or the match found
    intended: dict | None = None      # doi-elsewhere: what was probably meant
    closest: dict | None = None       # not-found: the near miss
    differences: list = field(default_factory=list)
    retraction: dict | None = None    # {"label", "year", "doi", "type", "of": "record" | "intended"}
    published_doi: str | None = None  # preprint note
    strategy: str | None = None
    reason: str = ""                  # one factual sentence


def is_problem(result):
    return result.verdict in PROBLEMS


_VERDICT_LABELS = {
    "ok-exact": "Exact", "ok-loose": "Loose match",
    "doi-elsewhere": "DOI elsewhere", "doi-not-found": "DOI not found",
    "not-found": "Not found", "details-differ": "Details differ",
    "retracted": "Retracted", "unchecked": "Could not check",
    "not-checked": "Not checked"}
_RETRACTION_LABELS = {
    "retraction": "Retracted", "withdrawal": "Withdrawn",
    "partial_retraction": "Partial retraction",
    "expression_of_concern": "Concern"}


def verdict_label(verdict):
    """"Loose match", "DOI elsewhere", ... for a verdict."""
    return _VERDICT_LABELS[verdict]


def result_label(result):
    """A result's short label: its verdict's, except that a retracted
    result is labelled by what happened to the paper (Retracted,
    Withdrawn, Partial retraction, Concern)."""
    if result.verdict == "retracted":
        return _RETRACTION_LABELS.get(
            (result.retraction or {}).get("type"), "Retracted")
    return verdict_label(result.verdict)


def is_concern(result):
    """True for a result flagged for an expression of concern only."""
    return (result.verdict == "retracted"
            and (result.retraction or {}).get("type") == _CONCERN)


def check_entry(entry, lookups):
    """The verdict for one bibliography entry (one of VERDICTS).

    A printed DOI is resolved and its record compared with the entry
    (`same_paper`): the same paper is ok-exact, ok-loose or, with the
    year off, details-differ; another paper is doi-elsewhere, with the
    paper probably meant found by search. A DOI no source has is asked
    of doi.org: registered elsewhere is not-checked, unregistered is
    doi-not-found unless a search finds the same paper under a DOI the
    printed one is the start of, or that is the start of the printed
    one (cut short, or characters glued on, in print or extraction:
    ok-loose). When Crossref has no record and OpenAlex cannot be asked,
    doi.org decides: unregistered goes on as above, registered is
    unchecked. A printed DOI without a DOI's shape (`doi_readable`) is
    sent nowhere: the entry is checked as if it printed none, and the
    result says so. With no printed DOI, an entry that shows it is a
    journal article or preprint (`looks_like_article`) is searched for,
    with at most 500 characters of its text (`_finder_text`), and the
    hit compared the same way; not-found needs a complete search in
    which every hit, if any, was another paper. An entry that prints
    nothing but its DOI, or has no DOI and is not shown to be an
    article, is not-checked. A retracted, withdrawn or concern-flagged
    match becomes retracted.

    Every problem verdict rests on a completed lookup: a failed one
    (`metrics.LookupFailed`) among those the verdict needs makes the
    entry unchecked, and anything else uncertain is unchecked or
    ok-loose with the difference stated. The search for the paper a
    doi-elsewhere entry meant is not needed for that verdict: when it
    fails, the reason says so and `intended` stays None."""
    try:
        return _check(entry, lookups)
    except metrics.LookupFailed as e:
        return RefResult(entry, "unchecked", reason=(
            "A lookup failed ({}), so this reference could not be "
            "checked.".format(e)))


def _check(entry, lookups):
    text = entry.get("text") or ""
    printed = (entry.get("doi") or "").strip()
    if printed and doi_readable(printed):
        return _check_printed_doi(entry, text, printed, lookups)
    extra = [_UNREADABLE_DOI] if printed else []
    if not looks_like_article(text):
        result = RefResult(entry, "not-checked", reason=(
            "Not a journal article, so outside what Crossref and OpenAlex "
            "cover."))
    else:
        result = _check_by_search(entry, text, lookups, extra,
                                  strip_links=bool(printed))
    if printed:
        # Never sent anywhere: checked as if no DOI were printed.
        result.reason += (" The printed DOI could not be read reliably, so "
                          "it was not used.")
    return result


def _check_printed_doi(entry, text, printed, lookups):
    registered = None
    try:
        record = lookups.record(printed)
    except RecordUnavailable:
        # Crossref has no record and OpenAlex could not be asked: whether
        # the DOI exists at all is doi.org's to say.
        record = None
        registered = lookups.registered(printed)
        if registered:
            return RefResult(entry, "unchecked", strategy="entry-doi", reason=(
                "The DOI given ({}) is registered, but its record could not "
                "be fetched (Crossref has none and OpenAlex could not be "
                "asked), so this reference could not be checked."
                .format(printed)))
    if record is None:
        if registered is None:
            registered = lookups.registered(printed)
        if registered:
            return RefResult(entry, "not-checked", strategy="entry-doi",
                             reason=(
                                 "The DOI given is registered outside "
                                 "Crossref and OpenAlex, so it could not be "
                                 "compared with the entry."))
        return (_completed_doi(entry, text, printed, lookups)
                or RefResult(entry, "doi-not-found", strategy="entry-doi",
                             reason="The DOI given ({}) is not registered."
                             .format(printed)))
    if not _WORD_RE.search(_LINK_RE.sub(" ", text)):
        # Parser debris such as a wrapped DOI line: nothing printed to
        # find wrong, so no comparison can accuse it.
        return RefResult(entry, "not-checked", record=record,
                         strategy="entry-doi", reason=(
                             "Only a DOI is printed, so there is nothing to "
                             "compare its record with."))
    match = same_paper(text, record, printed_doi=printed)
    if match.same:
        extra = []
        if record.get("doi") and not _same_doi(record["doi"], printed):
            extra.append("record's DOI is {}, not the DOI given".format(
                record["doi"]))
        return _matched(entry, record, match, "entry-doi", extra,
                        "The DOI given resolves to this paper")
    # The record is positively another paper: that finding stands on its
    # own, so a failed search for the paper meant only leaves it unnamed.
    intended, undone = _intended(entry, text, printed, record, lookups)
    searched = ("; the search for the cited paper could not be completed"
                if undone else "")
    return RefResult(
        entry, "doi-elsewhere", record=record, intended=intended,
        differences=list(match.differences),
        retraction=(_retraction(intended, "intended")
                    or _retraction(record, "record")),
        published_doi=(intended or {}).get("published_doi"),
        strategy="entry-doi",
        reason="The DOI given ({}) resolves to a different paper{}.".format(
            printed, searched))


@dataclass
class _Hit:
    doi: str
    strategy: str | None
    record: dict | None = None
    match: Match | None = None


@dataclass
class _Search:
    """Where walking the finder chain for one entry ended."""
    paper: _Hit | None = None       # the first hit that is the paper printed
    closest: _Hit | None = None     # the first hit that is another paper
    unreadable: _Hit | None = None  # the first hit whose record was None
    incomplete: bool = False        # a lookup failed along the way


def _search(entry, text, lookups, judged=(), wanted=None, strip_links=False):
    """Walk the finder chain until a hit is the paper printed or the
    chain is used up. A finder's first hit is weak evidence, so a hit
    that is another paper (or cannot be read) does not end the search:
    `find` resumes after its strategy. Each DOI is fetched and judged
    once; `judged` holds DOIs already compared, and a hit for which
    `wanted(doi)` is false is passed over unfetched. A failed lookup,
    by a finder or for a hit's record, marks the search incomplete and
    the walk goes on."""
    out = _Search()
    seen = {d.lower() for d in map(metrics._normalize_doi, judged) if d}
    query = _finder_entry(entry, strip_links)
    after = None
    while True:
        try:
            doi, strategy, incomplete = lookups.find(query, after=after)
        except metrics.LookupFailed:
            out.incomplete = True
            return out
        out.incomplete = out.incomplete or bool(incomplete)
        if not doi:
            return out
        key = (metrics._normalize_doi(doi) or doi).lower()
        if key not in seen and (wanted is None or wanted(doi)):
            seen.add(key)
            hit = _Hit(doi, strategy)
            try:
                hit.record = lookups.record(doi)
            except metrics.LookupFailed:
                out.incomplete = True
            else:
                if hit.record is None:
                    out.unreadable = out.unreadable or hit
                else:
                    hit.match = same_paper(text, hit.record,
                                           found_by_search=True)
                    if hit.match.same:
                        out.paper = hit
                        return out
                    out.closest = out.closest or hit
        if not strategy or not _later(strategy, after):
            return out   # nothing to resume after; also stops a faulty find
        after = strategy


def _later(strategy, after):
    """True when `strategy` comes strictly after `after` in the chain
    (anything does when `after` is None)."""
    if after is None:
        return True
    if strategy not in _STRATEGIES or after not in _STRATEGIES:
        return strategy != after
    return _STRATEGIES.index(strategy) > _STRATEGIES.index(after)


def _intended(entry, text, printed, record, lookups):
    """(paper, undone) for a DOI-elsewhere entry. `paper` is what it
    probably meant: a search hit that is the paper printed, from a
    complete search or not. `undone` is True when no such paper was
    found and the search was incomplete or a hit could not be read, so
    the paper may have been missed."""
    found = _search(entry, text, lookups, judged=(printed, record.get("doi")))
    if found.paper:
        return found.paper.record, False
    return None, found.incomplete or found.unreadable is not None


def _completed_doi(entry, text, printed, lookups):
    """An unregistered printed DOI that is the start of the DOI of the
    paper a search finds was cut short in print or in extraction; one
    that starts with that DOI had characters glued on (a margin line
    number, the next word). Either is a loose match, not a DOI that does
    not exist. Only hits related to the printed DOI that way are
    fetched. None when a complete search does not bear that out;
    unchecked when an incomplete one does not, or such a hit could not
    be read."""
    found = _search(entry, text, lookups,
                    wanted=lambda doi: (_doi_extends(doi, printed)
                                        or _doi_extends(printed, doi)))
    if found.paper:
        hit = found.paper
        if _doi_extends(hit.doi, printed):
            what, how = _INCOMPLETE_DOI, "The DOI given is the start of {}"
        else:
            what, how = _TRAILING_DOI, "The DOI given is {} with characters after it"
        return _matched(entry, hit.record, hit.match, hit.strategy, [what],
                        (how + ", the DOI of this paper").format(hit.doi))
    if found.unreadable:
        return RefResult(
            entry, "unchecked", strategy=found.unreadable.strategy, reason=(
                "The DOI given ({}) is not registered; {}a search found {}, "
                "{}, but its record could not be read."
                .format(printed,
                        "the search could not be completed, and "
                        if found.incomplete else "", found.unreadable.doi,
                        "which starts with it"
                        if _doi_extends(found.unreadable.doi, printed)
                        else "which it starts with")))
    if found.incomplete:
        return RefResult(entry, "unchecked", reason=(
            "The DOI given ({}) is not registered, but the search could not "
            "be completed, so it may still be the start of a real DOI."
            .format(printed)))
    return None


def _check_by_search(entry, text, lookups, extra=(), strip_links=False):
    """The verdict for an entry with no printed DOI (or one that could
    not be read: `extra` then names that, and `strip_links` keeps it out
    of the text the finders send). A hit that is the paper is
    used whether or not the search was complete. not-found only when
    every strategy completed; the first hit that was another paper is
    then the closest record. Otherwise unchecked, since a failed
    strategy or an unreadable record may have been the paper."""
    found = _search(entry, text, lookups, strip_links=strip_links)
    if found.paper:
        hit = found.paper
        return _matched(entry, hit.record, hit.match, hit.strategy,
                        list(extra), "Found by search ({})".format(hit.strategy))
    if found.incomplete:
        hit = found.closest or found.unreadable
        if hit is None:
            return RefResult(entry, "unchecked", reason=(
                "The search could not be completed and found no matching "
                "record."))
        return RefResult(entry, "unchecked", strategy=hit.strategy, reason=(
            "The search could not be completed, and the record it found "
            "({}) {}.".format(hit.doi, "is a different paper" if found.closest
                              else "could not be read")))
    if found.unreadable:
        return RefResult(
            entry, "unchecked", strategy=found.unreadable.strategy, reason=(
                "A search found {}, but its record could not be read."
                .format(found.unreadable.doi)))
    if found.closest:
        hit = found.closest
        return RefResult(entry, "not-found", closest=hit.record,
                         differences=list(hit.match.differences),
                         strategy=hit.strategy,
                         reason="The closest record found ({}) is a "
                         "different paper.".format(hit.doi))
    return RefResult(entry, "not-found", reason=(
        "No matching record was found in Crossref or OpenAlex."))


def _matched(entry, record, match, strategy, extra, how):
    """The verdict for an entry whose record is the paper printed.
    `extra` are differences `same_paper` cannot see (the DOI itself);
    `how` begins the reason ("The DOI given resolves to this paper")."""
    differences = list(extra) + list(match.differences)
    if match.year_differs:
        verdict = "details-differ"
        reason = "The year given does not match the record."
    elif match.exact and not extra:
        verdict, reason = "ok-exact", how + "; every printed detail agrees."
    else:
        verdict, reason = "ok-loose", how + "; the match is loose."
    retraction = _retraction(record, "record")
    if retraction:
        verdict, reason = "retracted", _retraction_reason(retraction)
    return RefResult(entry, verdict, record=record, differences=differences,
                     retraction=retraction,
                     published_doi=record.get("published_doi"),
                     strategy=strategy, reason=reason)


def _retraction(record, of):
    """{"label", "year", "doi", "type", "of", "source"} when `record` is
    retracted, withdrawn or carries an expression of concern, else None.
    A Crossref retraction notice says most (year, notice DOI); OpenAlex's
    bare flag outranks a mere expression of concern. `source` is
    "crossref" for a notice, "openalex" for the flag alone."""
    if not record:
        return None
    mark = record.get("crossmark") or {}
    kind = mark.get("type")
    if kind in _WITHDRAWN or (kind == _CONCERN
                              and not record.get("is_retracted")):
        return {"label": mark.get("label"), "year": mark.get("year"),
                "doi": mark.get("doi"), "type": kind, "of": of,
                "source": "crossref"}
    if record.get("is_retracted"):
        return {"label": "Retracted", "year": None, "doi": None,
                "type": "retraction", "of": of, "source": "openalex"}
    return None


_OPENALEX_RETRACTED = "is marked as retracted in OpenAlex"


def _retraction_reason(retraction):
    if retraction.get("source") == "openalex":
        return "The cited paper {}.".format(_OPENALEX_RETRACTED)
    year, notice = retraction.get("year"), retraction.get("doi")
    if retraction["type"] == _CONCERN:
        detail = []
        if year:
            detail.append(str(year))
        if notice:
            detail.append("notice: " + notice)
        return "The cited paper has an expression of concern{}.".format(
            " ({})".format("; ".join(detail)) if detail else "")
    return "The cited paper {}{}{}.".format(
        _WITHDRAWN[retraction["type"]],
        " in {}".format(year) if year else "",
        " (notice: {})".format(notice) if notice else "")


def _same_doi(a, b):
    a, b = metrics._normalize_doi(a), metrics._normalize_doi(b)
    return bool(a and b) and a.lower() == b.lower()


def _doi_extends(found, printed):
    """True when `found` is `printed` with more characters after it."""
    found, printed = metrics._normalize_doi(found), metrics._normalize_doi(printed)
    return bool(found and printed) and len(found) > len(printed) \
        and found.lower().startswith(printed.lower())


# --- The whole list ------------------------------------------------------

STOPPED_REASON = "Not checked: the check was stopped."
INTERNAL_ERROR_REASON = ("An internal error stopped the check of this "
                         "reference, so it could not be checked.")
# Verdicts a retraction found later turns into `retracted`; the rest
# (doi-elsewhere) keep theirs and gain the retraction.
_UPGRADED_BY_RETRACTION = ("ok-exact", "ok-loose", "details-differ")


@dataclass
class CheckRun:
    results: list               # RefResult, in entry order
    retraction_complete: bool   # False when the OpenAlex batch failed or was skipped by a stop (Crossref only)


class _Memo:
    """`lookups` with record, find and registered answered once per
    argument for the life of one run, safe to call from many threads. A
    raised `LookupFailed` is remembered too, so within the run the same
    failure is re-raised; a new run starts with an empty memo and asks
    again."""

    def __init__(self, lookups):
        self._lookups = lookups
        self._guard = threading.Lock()
        self._slots = {}

    def _once(self, key, ask):
        with self._guard:
            slot = self._slots.setdefault(key, [threading.Lock(), None])
        with slot[0]:   # a second thread wanting the same key waits for the first
            if slot[1] is None:
                try:
                    slot[1] = ("ok", ask())
                except metrics.LookupFailed as e:
                    slot[1] = ("failed", e)
        kind, value = slot[1]
        if kind == "failed":
            raise value
        return value

    def lookups(self):
        lk = self._lookups   # the attributes are read at call time
        return Lookups(
            record=lambda doi: self._once(
                ("record", doi), lambda: lk.record(doi)),
            find=lambda entry, after=None: self._once(
                ("find", entry.get("text"), after),
                lambda: lk.find(entry, after=after)),
            registered=lambda doi: self._once(
                ("registered", doi), lambda: lk.registered(doi)),
            retracted=lk.retracted, abstract=lk.abstract)


def check_entries(entries, lookups, on_result=None, should_stop=lambda: False,
                  workers=4):
    """Check every entry (`check_entry`) on a thread pool, then ask
    OpenAlex once which of the DOIs found are retracted. `on_result`
    is called from a worker thread as each entry finishes, and again
    for each one the batch pass changes. Results are in entry order.
    One entry's failure, of any kind, makes that entry unchecked and
    nothing else. When `should_stop()` turns true, entries not yet
    started get an unchecked result (no `on_result`) and the batch
    pass is skipped. Prints nothing."""
    entries = list(entries)
    memoised = _Memo(lookups).lookups()
    results = [None] * len(entries)

    def notify(result):
        if on_result is not None:
            try:
                on_result(result)
            except Exception:
                pass   # a display callback must not end the run

    def work(i):
        if should_stop():
            return
        try:
            result = check_entry(entries[i], memoised)
        except Exception:
            result = RefResult(entries[i], "unchecked",
                               reason=INTERNAL_ERROR_REASON)
        results[i] = result
        notify(result)

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, workers)) as pool:
        list(pool.map(work, range(len(entries))))
    stopped = should_stop()
    for i, entry in enumerate(entries):
        if results[i] is None:
            results[i] = RefResult(entry, "unchecked", reason=STOPPED_REASON)
    run = CheckRun(results, True)
    if stopped:
        run.retraction_complete = False   # the batch pass never ran
    else:
        _retraction_pass(run, lookups, notify)
    return run


def _doi_key(doi):
    return ((metrics._normalize_doi(doi) or doi or "").lower())


def _retraction_pass(run, lookups, notify):
    """One batch call for every identified DOI; results whose record
    (or intended record) is in the answer get the retraction."""
    asked = {}
    for r in run.results:
        if r.retraction:
            continue
        for rec in (r.record, r.intended):
            if rec and rec.get("doi"):
                asked.setdefault(_doi_key(rec["doi"]), rec["doi"])
    if not asked:
        return
    try:
        flagged = {_doi_key(d) for d in lookups.retracted(list(asked.values()))}
    except Exception:   # LookupFailed, or anything the batch raised
        run.retraction_complete = False
        return
    for i, r in enumerate(run.results):
        if r.retraction:
            continue
        if r.verdict in _UPGRADED_BY_RETRACTION:
            candidates = [("record", r.record)]
        elif r.verdict == "doi-elsewhere":
            candidates = [("intended", r.intended), ("record", r.record)]
        else:
            continue
        of = next((of for of, rec in candidates
                   if rec and rec.get("doi") and _doi_key(rec["doi"]) in flagged),
                  None)
        if of is None:
            continue
        retraction = {"label": "Retracted", "year": None, "doi": None,
                      "type": None, "of": of, "source": "openalex"}
        changes = {"retraction": retraction}
        if r.verdict in _UPGRADED_BY_RETRACTION:
            changes.update(verdict="retracted",
                           reason=_retraction_reason(retraction))
        run.results[i] = dataclasses.replace(r, **changes)
        notify(run.results[i])


def counts(results):
    """verdict -> number of results, every verdict present."""
    out = dict.fromkeys(VERDICTS, 0)
    for r in results:
        out[r.verdict] += 1
    return out


# --- The report ------------------------------------------------------------

_TITLE_CHARS = 60


def _short(title):
    title = " ".join((title or "").split())
    return title[:_TITLE_CHARS] + "..." if len(title) > _TITLE_CHARS else title


def _describe(record, with_title=True):
    """'Jones et al. (2021), "A survey of ..."', whatever the record has."""
    authors = [a for a in (record.get("authors") or []) if a]
    if not authors and record.get("first_author"):
        authors = [record["first_author"]]
    names = [_record_surname(a) for a in authors]
    if len(names) > 2:
        who = names[0] + " et al."
    else:
        who = " and ".join(names)
    if record.get("year"):
        who = "{} ({})".format(who, record["year"]) if who else \
            "({})".format(record["year"])
    title = _short(record.get("title")) if with_title else ""
    return ", ".join(p for p in (who, '"{}"'.format(title) if title else "")
                     if p) or "an unnamed record"


def _retraction_sentence(r, who=None):
    """'<who> was retracted in 2022 (notice: ...).' for the paper the
    retraction is of; a doi-elsewhere line passes its own subject."""
    ret = r.retraction
    if who is None:
        rec = (r.intended if ret.get("of") == "intended" and r.intended
               else r.record)
        who = _describe(rec, with_title=False) if rec else "The cited paper"
        who = who[:1].upper() + who[1:]
    return retraction_sentence(ret, who)


def retraction_sentence(ret, who):
    """'<who> was retracted in 2022 (notice: ...).', '<who> has an
    expression of concern.', '<who> is marked as retracted in OpenAlex.'
    for a result's `retraction`."""
    year, notice = ret.get("year"), ret.get("doi")
    if ret.get("source") == "openalex":
        return "{} {}.".format(who, _OPENALEX_RETRACTED)
    if ret.get("type") == _CONCERN:
        detail = "; ".join(p for p in (str(year) if year else "",
                                       "notice: " + notice if notice else "")
                           if p)
        return "{} has an expression of concern{}.".format(
            who, " ({})".format(detail) if detail else "")
    word = _WITHDRAWN.get(ret.get("type") or "retraction", "was retracted")
    return "{} {}{}{}.".format(who, word,
                               " in {}".format(year) if year else "",
                               " (notice: {})".format(notice) if notice else "")


def _problem_line(r):
    printed = (r.entry.get("doi") or "").strip()
    if r.verdict == "retracted":
        line = _retraction_sentence(r)
        if r.differences:
            # Not an exact identification: say what it rests on.
            line = "{} (matched to the printed reference on {}).".format(
                line[:-1], "; ".join(r.differences))
        return line
    if r.verdict == "doi-elsewhere":
        line = ("The DOI given ({}) resolves to {}, not to the paper cited."
                .format(printed, _describe(r.record or {})))
        if r.intended and r.intended.get("doi"):
            line += " The cited paper appears to be {}.".format(
                r.intended["doi"])
        if r.retraction:
            line += " {}".format(_retraction_sentence(r, (
                "That paper" if r.retraction.get("of") == "intended"
                else "The paper it resolves to")))
        return line
    if r.verdict == "doi-not-found":
        return "The DOI given ({}) is not registered.".format(printed)
    if r.verdict == "details-differ":
        years, rec_year = [], (r.record or {}).get("year")
        for d in r.differences:
            m = re.match(r"year printed (\d+), record (\d+)", d)
            if m:
                years.append(m.group(1))
                rec_year = m.group(2)
        doi = (r.record or {}).get("doi")
        return "The year given does not match the record ({}record: {}{}).".format(
            "{}; ".format(", ".join(years)) if years else "",
            rec_year or "no year", ", " + doi if doi else "")
    if printed and not doi_readable(printed):
        return ("No matching record was found in Crossref or OpenAlex (the "
                "printed DOI could not be read reliably, so it was not used).")
    return "No matching record was found in Crossref or OpenAlex."


def _numbers(results):
    return ", ".join("[{}]".format(r.entry.get("n")) for r in results)


def format_report(run):
    """Plain text for pasting into a review: the findings, then what
    could not be checked. Loose and exact matches are not listed; the
    manuscript's file name is never in it."""
    results = run.results
    if not results:
        return ("Reference check (0 references)\n\n"
                "No reference list could be read from this PDF.")
    c = counts(results)
    problems = [r for r in results if is_problem(r)]
    n = len(results)
    head = "Reference check ({} reference{}; {} need{} attention".format(
        n, "" if n == 1 else "s", len(problems),
        "s" if len(problems) == 1 else "")
    if c["ok-loose"]:
        head += "; {} loose match{} not listed".format(
            c["ok-loose"], "" if c["ok-loose"] == 1 else "es")
    lines = [head + ")", ""]
    if not problems:
        clean = all(r.verdict in ("ok-exact", "ok-loose") for r in results)
        lines.append("No problems found." if clean else
                     "No problems found among the references checked.")
    lines += ["[{}] {}".format(r.entry.get("n"), _problem_line(r))
              for r in problems]
    failed = [r for r in results
              if r.verdict == "unchecked"
              and r.reason not in (STOPPED_REASON, INTERNAL_ERROR_REASON)]
    broken = [r for r in results if r.reason == INTERNAL_ERROR_REASON]
    stopped = [r for r in results if r.reason == STOPPED_REASON]
    skipped = [r for r in results if r.verdict == "not-checked"]
    extra = []
    if failed:
        extra.append("Could not be checked (lookup failed): " + _numbers(failed))
    if broken:
        extra.append("Could not be checked (internal error): " + _numbers(broken))
    if stopped:
        extra.append("Not checked (the check was stopped): " + _numbers(stopped))
    if skipped:
        extra.append("Not checked (not a journal article, or registered "
                     "outside Crossref): " + _numbers(skipped))
    if not run.retraction_complete:
        extra.append("Retraction status was checked against Crossref only; "
                     "the OpenAlex retraction check did not run.")
    if extra:
        lines += [""] + extra
    return "\n".join(lines)
