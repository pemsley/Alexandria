"""Injected lookups for the reference-check engine, so no test touches the
network. Shared by the engine, run, pane and viewer tests."""

from alexandria import metrics
from alexandria.ref_check import Lookups, RefResult
from tests.test_ref_check_match import NUMBERED


def fake(records=None, finds=None, registered=None, retracted=(), fail=(),
         abstracts=None):
    """A `Lookups` answering from the arguments.

    `records`: DOI -> record (absent: None). `finds`: entry text ->
    (doi, strategy), a complete search, or (doi, strategy, True) for a
    search some strategy of which failed; `find` returns the 3-tuple
    (doi, strategy, incomplete) (absent: (None, None, False)). A real
    search that failed and found nothing raises instead; to fake that,
    put "find" in `fail`. `registered`: DOI -> bool
    (absent: False). `retracted`: the set the batch lookup returns.
    `abstracts`: DOI -> text (absent: None). A callable whose name
    ("record", "find", "registered", "retracted", "abstract") is in
    `fail` raises `metrics.LookupFailed`. Every call is appended to
    `.calls` as (name, argument), failed ones included."""
    records = records or {}
    finds = finds or {}
    registered = registered or {}
    abstracts = abstracts or {}
    calls = []

    def lookup(name, answer):
        def call(arg):
            calls.append((name, arg))
            if name in fail:
                raise metrics.LookupFailed("{} failed (test)".format(name))
            return answer(arg)
        return call

    def find(entry):
        hit = tuple(finds.get(entry.get("text"), (None, None)))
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
