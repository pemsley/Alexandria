"""The whole list: order, memo, batch retraction, stopping, report text."""

import threading

import pytest

from alexandria import metrics
from alexandria.ref_check import (
    VERDICTS, CheckRun, check_entries, check_entry, counts, format_report)
from tests.ref_check_fakes import E_DOI, E_NODOI, fake, res
from tests.test_ref_check_match import NUMBERED, REC


def entry(n, doi=None, text=NUMBERED):
    return {"n": n, "text": text, "doi": doi}


ENTRIES = [entry(1, REC["doi"]), entry(2), entry(3, REC["doi"])]


def test_results_keep_entry_order_and_callback_sees_each():
    seen = []
    f = fake(records={REC["doi"]: REC}, finds={NUMBERED: ("x", "title-search")})
    run = check_entries(ENTRIES, f, on_result=seen.append)
    assert [r.entry["n"] for r in run.results] == [1, 2, 3]
    assert sorted(r.entry["n"] for r in seen) == [1, 2, 3]


def test_order_holds_when_completion_order_differs():
    gate = threading.Event()
    f = fake(records={REC["doi"]: REC})
    real = f.record

    def slow(doi):
        if not gate.is_set():
            gate.set()
            threading.Event().wait(0.1)   # the first entry finishes last
        return real(doi)
    f.record = slow
    run = check_entries([entry(1, REC["doi"]), entry(2, REC["doi"] + "x")], f)
    assert [r.entry["n"] for r in run.results] == [1, 2]


def test_same_doi_on_two_entries_is_looked_up_once():
    f = fake(records={REC["doi"]: REC})
    check_entries([E_DOI, dict(E_DOI, n=9)], f)
    assert f.calls.count(("record", REC["doi"])) == 1


def test_memo_keys_find_on_after():
    wrong = dict(REC, title="Something else entirely", doi="10.1/wrong",
                 journal="Cell", year=1999, volume="1", pages="1-2",
                 authors=["Zed Zhou"], first_author="Zed Zhou")
    f = fake(records={"10.1/wrong": wrong, REC["doi"]: REC},
             finds={NUMBERED: [("10.1/wrong", "author-year"),
                               (REC["doi"], "crossref-biblio")]})
    run = check_entries([E_NODOI], f)
    assert run.results[0].verdict in ("ok-exact", "ok-loose")


def test_failed_lookup_is_not_cached_as_a_result_across_runs():
    f = fake(records={REC["doi"]: REC}, fail={"record"})
    assert check_entries([E_DOI], f).results[0].verdict == "unchecked"
    f2 = fake(records={REC["doi"]: REC})
    assert check_entries([E_DOI], f2).results[0].verdict == "ok-exact"


def test_batch_retraction_upgrades_verdict_and_calls_back_again():
    seen = []
    run = check_entries([E_DOI], fake(records={REC["doi"]: REC},
                                      retracted={REC["doi"]}),
                        on_result=seen.append)
    r = run.results[0]
    assert r.verdict == "retracted" and run.retraction_complete
    assert r.retraction["type"] is None and r.retraction["of"] == "record"
    assert [x.verdict for x in seen] == ["ok-exact", "retracted"]


def test_batch_retraction_is_asked_once_with_every_doi():
    f = fake(records={REC["doi"]: REC})
    check_entries([E_DOI, dict(E_DOI, n=5)], f)
    asked = [c for c in f.calls if c[0] == "retracted"]
    assert asked == [("retracted", [REC["doi"]])]


def test_doi_elsewhere_keeps_verdict_and_gains_retraction():
    other = dict(REC, title="Quite another paper on soil", doi="10.1/other",
                 authors=["Zed Zhou"], first_author="Zed Zhou", journal="Soil",
                 year=1990, volume="3", pages="9-10")
    f = fake(records={"10.1/other": other}, retracted={"10.1/other"})
    run = check_entries([dict(E_DOI, doi="10.1/other")], f)
    r = run.results[0]
    assert r.verdict == "doi-elsewhere" and r.retraction["of"] == "record"


def test_retraction_batch_failure_is_reported_not_fatal():
    run = check_entries([E_DOI], fake(records={REC["doi"]: REC},
                                      fail={"retracted"}))
    assert run.results[0].verdict == "ok-exact"
    assert run.retraction_complete is False
    text = format_report(run)
    assert text.endswith("Retraction status was checked against Crossref only; the OpenAlex retraction check did not run.")
    assert "unavailable" not in text


def test_unexpected_exception_in_a_lookup_is_unchecked():
    f = fake(records={REC["doi"]: REC})
    f.record = lambda doi: 1 / 0
    run = check_entries([E_DOI, E_NODOI], f)
    assert run.results[0].verdict == "unchecked" and len(run.results) == 2
    assert "ZeroDivision" not in run.results[0].reason


def test_failing_callback_does_not_end_the_run():
    def boom(result):
        raise RuntimeError("display broke")
    run = check_entries([E_DOI], fake(records={REC["doi"]: REC}), on_result=boom)
    assert run.results[0].verdict == "ok-exact"


def test_should_stop_starts_nothing_and_fills_the_rows():
    f, seen = fake(), []
    run = check_entries(ENTRIES, f, should_stop=lambda: True,
                        on_result=seen.append)
    assert f.calls == [] and seen == []
    assert [r.verdict for r in run.results] == ["unchecked"] * 3
    assert run.results[0].reason == "Not checked: the check was stopped."
    assert "the check was stopped): [1], [2], [3]" in format_report(run)


def test_stop_mid_run_skips_the_retraction_pass():
    f = fake(records={REC["doi"]: REC})
    flag = []

    def stop():
        return bool(flag)
    run = check_entries(ENTRIES, f, should_stop=stop, workers=1,
                        on_result=lambda r: flag.append(1))
    assert not [c for c in f.calls if c[0] == "retracted"]
    assert run.results[0].verdict == "ok-exact"
    assert run.results[2].reason == "Not checked: the check was stopped."


def test_find_that_ignores_after_cannot_loop_forever():
    f = fake(records={REC["doi"]: REC})
    wrong = dict(REC, title="Something else entirely", doi="10.1/wrong",
                 journal="Cell", year=1999, volume="1", pages="1-2",
                 authors=["Zed Zhou"], first_author="Zed Zhou")
    f.record = lambda doi: wrong
    calls = []

    def alternating(entry, after=None):
        calls.append(after)
        if len(calls) > 10:
            raise AssertionError("the walk did not stop")
        return "10.1/wrong", ("title-search", "author-year")[len(calls) % 2], False
    f.find = alternating
    assert check_entry(E_NODOI, f).verdict in VERDICTS


def test_stop_leaves_retraction_incomplete_and_the_report_says_so():
    done = []
    f = fake(records={REC["doi"]: REC}, retracted={REC["doi"]})
    run = check_entries([E_DOI], f, should_stop=lambda: bool(done),
                        on_result=done.append)
    assert run.retraction_complete is False
    text = format_report(run)
    assert text.endswith("Retraction status was checked against Crossref only; the OpenAlex retraction check did not run.")
    assert "unavailable" not in text


def test_unexpected_error_is_listed_apart_from_failed_lookups():
    f = fake(records={REC["doi"]: REC})
    f.record = lambda doi: 1 / 0
    run = check_entries([E_DOI], f)
    text = format_report(run)
    assert "Could not be checked (internal error): [1]" in text
    assert "lookup failed" not in text


@pytest.mark.parametrize("of,start", [
    ("intended", "That paper was retracted in 2022 (notice: 10.1/n)."),
    ("record", "The paper it resolves to was retracted in 2022 (notice: 10.1/n).")])
def test_doi_elsewhere_report_says_the_paper_is_retracted(of, start):
    r = res("doi-elsewhere", entry={"n": 3, "text": NUMBERED, "doi": "10.1/a"},
            record=JONES, intended=_rec("10.1/i", "T", 2020, ["A B"]),
            retraction={"label": "x", "year": 2022, "doi": "10.1/n",
                        "type": "retraction", "of": of})
    assert start in format_report(CheckRun([r], True))


def test_report_names_with_particles_and_commas():
    rec = _rec("10.1/p", "T", 2021, ["Anna van der Berg", "Bo Li", "Cy Wu"])
    r = res("doi-elsewhere", entry={"n": 3, "text": NUMBERED, "doi": "10.1/a"},
            record=rec)
    assert "van der Berg et al. (2021)" in format_report(CheckRun([r], True))
    rec = _rec("10.1/p", "T", 2021, ["Jumper, John"])
    r = res("doi-elsewhere", entry={"n": 3, "text": NUMBERED, "doi": "10.1/a"},
            record=rec)
    assert "Jumper (2021)" in format_report(CheckRun([r], True))


def test_unnamed_record_starts_a_sentence_in_capitals_only_there():
    ret = {"label": "x", "year": 2022, "doi": None, "type": "retraction",
           "of": "record"}
    r = res("retracted", record={"doi": "10.1/p"}, retraction=ret)
    assert "[1] An unnamed record was retracted in 2022." in format_report(
        CheckRun([r], True))
    r = res("doi-elsewhere", entry={"n": 3, "text": NUMBERED, "doi": "10.1/a"},
            record={"doi": "10.1/p"})
    assert "resolves to an unnamed record," in format_report(CheckRun([r], True))


def test_no_problems_found_claims_less_when_some_were_not_checked():
    text = format_report(CheckRun([res("ok-exact", n=1), res("unchecked", n=2)], True))
    assert "No problems found among the references checked." in text
    text = format_report(CheckRun([res("ok-exact", n=1), res("not-checked", n=2)], True))
    assert "No problems found among the references checked." in text


def test_counts_has_every_verdict():
    assert set(counts([])) == set(VERDICTS)
    assert counts([res("ok-exact"), res("ok-exact")])["ok-exact"] == 2


# --- the report ----------------------------------------------------------

def _rec(doi, title, year, authors):
    return dict(doi=doi, title=title, year=year, authors=authors,
                first_author=authors[0])


JONES = _rec("10.1000/abc", "A survey of " + "very " * 20 + "long things", 2021,
             ["Ann Jones", "Bo Li", "Cy Wu"])
WANG = _rec("10.1000/w", "Wang title", 2020, ["Dee Wang", "Ed Xu", "Fay Yi", "G H"])


def run_fixture(complete=True):
    def e(n, doi=None):
        return {"n": n, "text": NUMBERED, "doi": doi}
    results = [res("ok-exact", n=1), res("ok-loose", n=2),
               res("ok-loose", n=4), res("ok-loose", n=5),
               res("ok-loose", n=6), res("ok-loose", n=7),
               res("unchecked", n=8, entry=e(8)),
               res("not-checked", n=3, entry=e(3)),
               res("not-checked", n=19, entry=e(19)),
               res("doi-elsewhere", entry=e(12, "10.1000/abc"), record=JONES,
                   intended=dict(REC, doi="10.1000/xyz")),
               res("doi-not-found", entry=e(14, "10.1000/nope")),
               res("not-found", entry=e(23)),
               res("details-differ", entry=e(27), record=_rec(
                   "10.1000/def", "T", 2021, ["A B"]),
                   differences=["year printed 2015, record 2021"]),
               res("retracted", entry=e(31), record=WANG,
                   retraction={"label": "Retraction", "year": 2022,
                               "doi": "10.1000/ret", "type": "retraction",
                               "of": "record"}),
               res("unchecked", entry=e(40))]
    return CheckRun(results, complete)


EXPECTED = '''Reference check (15 references; 5 need attention; 5 loose matches not listed)

[12] The DOI given (10.1000/abc) resolves to Jones et al. (2021), "{}...", not to the paper cited. The cited paper appears to be 10.1000/xyz.
[14] The DOI given (10.1000/nope) is not registered.
[23] No matching record was found in Crossref or OpenAlex.
[27] The year given does not match the record (2015; record: 2021, 10.1000/def).
[31] Wang et al. (2020) was retracted in 2022 (notice: 10.1000/ret).

Could not be checked (lookup failed): [8], [40]
Not checked (not a journal article, or registered outside Crossref): [3], [19]'''


def test_report_exact_text():
    assert format_report(run_fixture()) == EXPECTED.format(JONES["title"][:60])


def test_report_last_line_only_when_retraction_incomplete():
    text = format_report(run_fixture(False))
    assert text.endswith("Retraction status was checked against Crossref only; the OpenAlex retraction check did not run.")


def test_report_never_lists_loose_or_ok():
    text = format_report(CheckRun([res("ok-loose", n=35), res("ok-exact", n=36)],
                                  True))
    assert "[35]" not in text and "[36]" not in text
    assert "1 loose match not listed" in text and "No problems found." in text
    assert text.startswith("Reference check (2 references; 0 need attention;")


def test_report_singular_and_no_loose_clause():
    text = format_report(CheckRun([res("not-found", n=1)], True))
    assert text.splitlines()[0] == "Reference check (1 reference; 1 needs attention)"


def test_report_doi_elsewhere_without_intended_omits_that_sentence():
    r = res("doi-elsewhere", entry={"n": 3, "text": NUMBERED, "doi": "10.1/a"},
            record=JONES, intended=None)
    assert "appears to be" not in format_report(CheckRun([r], True))


@pytest.mark.parametrize("typ,year,doi,expected", [
    ("withdrawal", 2022, None, "was withdrawn in 2022."),
    ("partial_retraction", None, "10.1/n", "was partially retracted (notice: 10.1/n)."),
    ("expression_of_concern", 2022, "10.1/n",
     "has an expression of concern (2022; notice: 10.1/n)."),
    ("expression_of_concern", None, None, "has an expression of concern."),
    (None, None, None, "was retracted."),
])
def test_report_words_each_retraction_type(typ, year, doi, expected):
    r = res("retracted", record=WANG, retraction={
        "label": "x", "year": year, "doi": doi, "type": typ, "of": "record"})
    assert format_report(CheckRun([r], True)).splitlines()[2].endswith(expected)


def test_report_has_no_file_name_and_no_ellipsis_glyph():
    assert "…" not in format_report(run_fixture())


def test_empty_run_says_no_list_was_read():
    assert format_report(CheckRun([], True)) == (
        "Reference check (0 references)\n\n"
        "No reference list could be read from this PDF.")
