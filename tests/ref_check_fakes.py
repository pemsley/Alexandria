"""Injected lookups for the reference-check engine, so no test touches the
network. Shared by the engine, run, pane and viewer tests."""

from alexandria import metrics
from alexandria.ref_check import Lookups, RefResult
from tests.test_ref_check_match import NUMBERED


def fake(records=None, finds=None, registered=None, retracted=(), fail=(),
         abstracts=None):
    """A `Lookups` answering from the arguments.

    `records`: DOI -> record (absent: None).

    `finds`: entry text -> what the finder chain gives, as one hit or a
    list of hits in chain order. A hit is (doi, strategy) for a complete
    search or (doi, strategy, True) for one some strategy of which
    failed. `find(entry, after=None)` returns the 3-tuple (doi,
    strategy, incomplete): the first hit, or with `after` the hit
    following the one whose strategy is `after`, and (None, None,
    False) when the list is used up (absent text: likewise). A list
    item that is an exception is raised when reached: a real chain
    whose remaining strategies found nothing and one failed raises
    `LookupFailed`. To make every find fail, put "find" in `fail`.

    `registered`: DOI -> bool (absent: False). `retracted`: the set the
    batch lookup returns. `abstracts`: DOI -> text (absent: None). A
    callable whose name ("record", "find", "registered", "retracted",
    "abstract") is in `fail` raises `metrics.LookupFailed`. Every call
    is appended to `.calls` as (name, argument), failed ones included."""
    records = records or {}
    finds = finds or {}
    registered = registered or {}
    abstracts = abstracts or {}
    calls = []

    def lookup(name, answer):
        def call(arg, **kw):
            calls.append((name, arg))
            if name in fail:
                raise metrics.LookupFailed("{} failed (test)".format(name))
            return answer(arg, **kw)
        return call

    def find(entry, after=None):
        hits = finds.get(entry.get("text"), (None, None))
        if not isinstance(hits, list):
            hits = [hits]
        i = 0
        if after is not None:
            names = [h[1] if isinstance(h, tuple) else None for h in hits]
            i = names.index(after) + 1 if after in names else len(hits)
        if i >= len(hits):
            return None, None, False
        if isinstance(hits[i], Exception):
            raise hits[i]
        hit = tuple(hits[i])
        return hit if len(hit) == 3 else hit + (False,)

    lookups = Lookups(
        record=lookup("record", lambda doi: records.get(doi)),
        find=lookup("find", find),
        registered=lookup("registered", lambda doi: registered.get(doi, False)),
        retracted=lookup("retracted", lambda dois: set(retracted)),
        abstract=lookup("abstract", lambda doi: abstracts.get(doi)))
    lookups.calls = calls
    return lookups


def res(verdict, n=1, **fields):
    """A RefResult built directly, for tests of what consumes results."""
    fields.setdefault("entry", {"n": n, "text": NUMBERED, "doi": None})
    return RefResult(verdict=verdict, **fields)


# Shared entries: one with the printed DOI of test_ref_check_match.REC, one
# without; both print the same reference.
E_DOI = {"n": 1, "text": NUMBERED, "doi": "10.1038/s41586-021-03819-2"}
E_NODOI = {"n": 2, "text": NUMBERED, "doi": None}
