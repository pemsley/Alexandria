"""check_entry: one bibliography entry to one verdict, lookups injected."""

import urllib.error

import pytest

from alexandria import metrics
from alexandria.ref_check import (
    PROBLEMS, VERDICTS, Lookups, check_entry, find_entry_doi, is_problem,
    same_paper)
from tests.ref_check_fakes import fake, res
from tests.test_ref_check_match import NUMBERED, REC, TITLELESS

E_DOI   = {"n": 1, "text": NUMBERED, "doi": REC["doi"]}
E_NODOI = {"n": 2, "text": NUMBERED, "doi": None}
OTHER   = dict(REC, doi="10.5555/other", title="A survey of cryo-EM methods",
               first_author="Ann Jones", authors=["Ann Jones"])


def test_ok_exact():
    assert check_entry(E_DOI, fake(records={REC["doi"]: REC})).verdict == "ok-exact"


def test_ok_loose_carries_differences():
    r = check_entry(E_DOI, fake(records={REC["doi"]: dict(REC, year=2022)}))
    assert r.verdict == "ok-loose" and r.differences


def test_details_differ():
    r = check_entry(E_DOI, fake(records={REC["doi"]: dict(REC, year=2015)}))
    assert r.verdict == "details-differ"


def test_frankenstein_doi_with_intended_paper():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": OTHER, REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "doi-elsewhere"
    assert r.record["doi"] == "10.5555/other" and r.intended["doi"] == REC["doi"]
    assert is_problem(r)


def test_unregistered_doi():
    r = check_entry(dict(E_DOI, doi="10.5555/bogus"), fake(registered={"10.5555/bogus": False}))
    assert r.verdict == "doi-not-found"


def test_datacite_doi_is_not_checked():
    r = check_entry(dict(E_DOI, doi="10.5281/zenodo.1"), fake(registered={"10.5281/zenodo.1": True}))
    assert r.verdict == "not-checked" and not is_problem(r)


def test_truncated_doi_is_loose_not_unregistered():           # Review Focus 1
    e = dict(E_DOI, doi="10.1038/s41586-021-0381")
    r = check_entry(e, fake(registered={e["doi"]: False}, records={REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "ok-loose"
    assert "DOI printed or extracted incompletely" in r.differences


def test_no_doi_found_exact():
    r = check_entry(E_NODOI, fake(records={REC["doi"]: REC},
                                  finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "ok-exact" and r.strategy == "crossref-biblio"


def test_finder_hit_that_is_another_paper_is_not_found_with_closest():
    r = check_entry(E_NODOI, fake(records={"10.5555/other": OTHER},
                                  finds={NUMBERED: ("10.5555/other", "crossref-biblio")}))
    assert r.verdict == "not-found" and r.closest["doi"] == "10.5555/other"


def test_nothing_found():
    assert check_entry(E_NODOI, fake()).verdict == "not-found"


def test_thesis_is_not_checked():
    e = {"n": 3, "text": "Emsley, P. (2010). PhD thesis, University of York.", "doi": None}
    f = fake(); r = check_entry(e, f)
    assert r.verdict == "not-checked" and f.calls == []


def test_debris_is_not_checked():                             # Review Focus 5
    assert check_entry({"n": 4, "text": "x1.", "doi": None}, fake()).verdict == "not-checked"


@pytest.mark.parametrize("rec", [
    dict(REC, is_retracted=True),
    dict(REC, crossmark={"type": "retraction", "label": "Retracted", "year": 2022, "doi": "10.5555/ret"}),
    dict(REC, crossmark={"type": "expression_of_concern", "label": "Concern", "year": 2022, "doi": "10.5555/eoc"}),
])
def test_retracted(rec):
    r = check_entry(E_DOI, fake(records={REC["doi"]: rec}))
    assert r.verdict == "retracted" and r.retraction["of"] == "record"


def test_correction_is_not_flagged():
    rec = dict(REC, crossmark={"type": "correction", "label": "Correction", "year": 2022, "doi": "10.5555/c"})
    assert check_entry(E_DOI, fake(records={REC["doi"]: rec})).verdict == "ok-exact"


def test_preprint_note():
    r = check_entry(E_DOI, fake(records={REC["doi"]: dict(REC, published_doi="10.5555/pub")}))
    assert r.verdict == "ok-exact" and r.published_doi == "10.5555/pub"


@pytest.mark.parametrize("entry,fail", [(E_DOI, {"record"}), (E_NODOI, {"find"}),
                                        (dict(E_DOI, doi="10.5555/bogus"), {"registered"})])
def test_failed_lookup_is_unchecked_never_not_found(entry, fail):
    r = check_entry(entry, fake(fail=fail))
    assert r.verdict == "unchecked" and not is_problem(r)


def test_viewer_and_engine_share_one_finder_chain():
    import inspect, alexandria.viewer as V
    src = inspect.getsource(V.PdfViewerWindow._resolve_reference_blocking)
    assert "find_entry_doi" in src and "find_doi_by_citation" not in src


# --- beyond the brief's minimum -------------------------------------------

def test_verdict_order_and_problems():
    assert VERDICTS == ("retracted", "doi-elsewhere", "doi-not-found",
                        "not-found", "details-differ", "unchecked", "ok-loose",
                        "not-checked", "ok-exact")
    assert PROBLEMS == VERDICTS[:5]


@pytest.mark.parametrize("verdict", VERDICTS)
def test_is_problem_is_the_first_five(verdict):
    assert is_problem(res(verdict)) is (verdict in VERDICTS[:5])


def test_exact_by_printed_doi_names_its_strategy():
    r = check_entry(E_DOI, fake(records={REC["doi"]: REC}))
    assert r.strategy == "entry-doi" and r.record is REC and r.differences == []
    assert r.reason


def test_frankenstein_doi_carries_the_comparison_evidence():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": OTHER}))
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert r.differences == same_paper(NUMBERED, OTHER).differences
    assert r.differences == ["surname Jones not printed"]
    assert "10.5555/other" in r.reason


def test_intended_is_kept_only_when_it_is_the_paper_printed():
    e = dict(E_DOI, doi="10.5555/other")
    third = dict(OTHER, doi="10.5555/third")
    r = check_entry(e, fake(records={"10.5555/other": OTHER, "10.5555/third": third},
                            finds={NUMBERED: ("10.5555/third", "crossref-biblio")}))
    assert r.verdict == "doi-elsewhere" and r.intended is None


def test_intended_is_not_the_record_the_doi_already_gave():
    e = dict(E_DOI, doi="10.5555/other")
    f = fake(records={"10.5555/other": OTHER},
             finds={NUMBERED: ("10.5555/OTHER", "crossref-biblio")})
    r = check_entry(e, f)
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert ("record", "10.5555/OTHER") not in f.calls


def test_retraction_of_the_intended_paper_keeps_doi_elsewhere():
    e = dict(E_DOI, doi="10.5555/other")
    retracted = dict(REC, crossmark={"type": "retraction", "label": "Retracted",
                                     "year": 2022, "doi": "10.5555/ret"})
    r = check_entry(e, fake(records={"10.5555/other": OTHER, REC["doi"]: retracted},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "doi-elsewhere"
    assert r.retraction == {"label": "Retracted", "year": 2022, "doi": "10.5555/ret",
                            "of": "intended", "type": "retraction",
                            "source": "crossref"}


def test_retraction_of_the_wrong_paper_keeps_doi_elsewhere():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": dict(OTHER, is_retracted=True)}))
    assert r.verdict == "doi-elsewhere" and r.retraction["of"] == "record"


def test_retraction_of_the_intended_paper_is_the_one_reported():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": dict(OTHER, is_retracted=True),
                                     REC["doi"]: dict(REC, is_retracted=True)},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "doi-elsewhere" and r.retraction["of"] == "intended"


def test_retraction_outranks_loose_and_details_differ_and_keeps_evidence():
    for year in (2022, 2015):
        rec = dict(REC, year=year, is_retracted=True)
        r = check_entry(E_DOI, fake(records={REC["doi"]: rec}))
        assert r.verdict == "retracted"
        assert r.differences == ["year printed 2021, record {}".format(year)]


def test_retraction_reason_gives_year_and_notice():
    rec = dict(REC, crossmark={"type": "retraction", "label": "Retracted",
                               "year": 2022, "doi": "10.5555/ret"})
    r = check_entry(E_DOI, fake(records={REC["doi"]: rec}))
    assert "2022" in r.reason and "10.5555/ret" in r.reason


def test_openalex_retraction_outranks_a_crossref_concern():
    rec = dict(REC, is_retracted=True,
               crossmark={"type": "expression_of_concern", "label": "Concern",
                          "year": 2020, "doi": "10.5555/eoc"})
    r = check_entry(E_DOI, fake(records={REC["doi"]: rec}))
    assert r.retraction["type"] == "retraction"


def test_retracted_search_hit_is_retracted():
    r = check_entry(E_NODOI, fake(records={REC["doi"]: dict(REC, is_retracted=True)},
                                  finds={NUMBERED: (REC["doi"], "title-search")}))
    assert r.verdict == "retracted" and r.strategy == "title-search"


def test_preprint_note_on_doi_elsewhere_is_the_intended_papers():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(
        records={"10.5555/other": dict(OTHER, published_doi="10.5555/wrong-pub"),
                 REC["doi"]: dict(REC, published_doi="10.5555/pub")},
        finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "doi-elsewhere" and r.published_doi == "10.5555/pub"


SEARCH_INCOMPLETE = "the search for the cited paper could not be completed"


def test_failed_search_for_the_intended_paper_keeps_doi_elsewhere():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": OTHER}, fail={"find"}))
    assert r.verdict == "doi-elsewhere" and is_problem(r)
    assert r.intended is None and r.record["doi"] == "10.5555/other"
    assert r.differences == ["surname Jones not printed"]
    assert SEARCH_INCOMPLETE in r.reason


def test_incomplete_search_finding_another_paper_leaves_intended_unnamed():
    e = dict(E_DOI, doi="10.5555/other")
    third = dict(OTHER, doi="10.5555/third")
    r = check_entry(e, fake(records={"10.5555/other": OTHER, "10.5555/third": third},
                            finds={NUMBERED: ("10.5555/third", "crossref-biblio", True)}))
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert SEARCH_INCOMPLETE in r.reason


def test_incomplete_search_finding_the_printed_doi_again_says_so():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": OTHER},
                            finds={NUMBERED: ("10.5555/other", "crossref-biblio", True)}))
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert SEARCH_INCOMPLETE in r.reason


def test_incomplete_search_finding_the_intended_paper_is_used():
    e = dict(E_DOI, doi="10.5555/other")
    r = check_entry(e, fake(records={"10.5555/other": OTHER, REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio", True)}))
    assert r.verdict == "doi-elsewhere" and r.intended["doi"] == REC["doi"]
    assert SEARCH_INCOMPLETE not in r.reason


def test_completed_search_finding_nothing_says_nothing_about_it():
    r = check_entry(dict(E_DOI, doi="10.5555/other"), fake(records={"10.5555/other": OTHER}))
    assert SEARCH_INCOMPLETE not in r.reason


def test_failed_record_of_the_intended_paper_keeps_doi_elsewhere():
    e = dict(E_DOI, doi="10.5555/other")
    f = fake(records={"10.5555/other": OTHER},
             finds={NUMBERED: (REC["doi"], "crossref-biblio")})
    first = f.record

    def record(doi):
        if doi == REC["doi"]:
            raise metrics.LookupFailed("down")
        return first(doi)
    f.record = record
    r = check_entry(e, f)
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert SEARCH_INCOMPLETE in r.reason


def test_failed_search_behind_an_unregistered_doi_is_unchecked():
    e = dict(E_DOI, doi="10.5555/bogus")
    r = check_entry(e, fake(registered={"10.5555/bogus": False}, fail={"find"}))
    assert r.verdict == "unchecked"


def test_failed_record_of_a_search_hit_is_unchecked():
    r = check_entry(E_NODOI, fake(finds={NUMBERED: (REC["doi"], "crossref-biblio")},
                                  fail={"record"}))
    assert r.verdict == "unchecked"


def test_search_hit_whose_record_cannot_be_read_is_unchecked():
    r = check_entry(E_NODOI, fake(finds={NUMBERED: ("10.5555/gone", "title-search")}))
    assert r.verdict == "unchecked" and not is_problem(r)


SEARCH_INCOMPLETE_BY_SEARCH = "search could not be completed"


def test_incomplete_search_hit_that_is_the_paper_is_used():
    r = check_entry(E_NODOI, fake(records={REC["doi"]: REC},
                                  finds={NUMBERED: (REC["doi"], "crossref-biblio", True)}))
    assert r.verdict == "ok-exact" and r.strategy == "crossref-biblio"


def test_incomplete_search_hit_that_is_another_paper_is_unchecked():
    r = check_entry(E_NODOI, fake(records={"10.5555/other": OTHER},
                                  finds={NUMBERED: ("10.5555/other", "crossref-biblio", True)}))
    assert r.verdict == "unchecked" and not is_problem(r)
    assert r.closest is None and SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_incomplete_search_hit_whose_record_cannot_be_read_says_so():
    r = check_entry(E_NODOI, fake(finds={NUMBERED: ("10.5555/gone", "title-search", True)}))
    assert r.verdict == "unchecked" and SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_incomplete_search_with_no_hit_is_unchecked():
    r = check_entry(E_NODOI, fake(finds={NUMBERED: (None, None, True)}))
    assert r.verdict == "unchecked" and SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_complete_search_hit_that_is_another_paper_stays_not_found():
    r = check_entry(E_NODOI, fake(records={"10.5555/other": OTHER},
                                  finds={NUMBERED: ("10.5555/other", "crossref-biblio", False)}))
    assert r.verdict == "not-found" and SEARCH_INCOMPLETE_BY_SEARCH not in r.reason


TRUNCATED = dict(E_DOI, doi="10.1038/s41586-021-0381")
_INCOMPLETE_DOI_TEXT = "DOI printed or extracted incompletely"


def test_incomplete_search_completing_a_truncated_doi_is_used():
    r = check_entry(TRUNCATED, fake(
        registered={TRUNCATED["doi"]: False}, records={REC["doi"]: REC},
        finds={NUMBERED: (REC["doi"], "crossref-biblio", True)}))
    assert r.verdict == "ok-loose" and _INCOMPLETE_DOI_TEXT in r.differences


@pytest.mark.parametrize("hit,records", [
    ("10.5555/other", {"10.5555/other": OTHER}),                    # not a completion
    (REC["doi"], {REC["doi"]: OTHER}),                       # completion, other paper
    (None, {}),                                               # nothing
])
def test_incomplete_search_behind_an_unregistered_doi_is_unchecked(hit, records):
    r = check_entry(TRUNCATED, fake(
        registered={TRUNCATED["doi"]: False}, records=records,
        finds={NUMBERED: (hit, "crossref-biblio" if hit else None, True)}))
    assert r.verdict == "unchecked" and SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_complete_search_behind_an_unregistered_doi_still_says_not_registered():
    r = check_entry(TRUNCATED, fake(
        registered={TRUNCATED["doi"]: False}, records={"10.5555/other": OTHER},
        finds={NUMBERED: ("10.5555/other", "crossref-biblio", False)}))
    assert r.verdict == "doi-not-found"


def test_unchecked_carries_a_reason():
    r = check_entry(E_DOI, fake(fail={"record"}))
    assert r.reason and r.record is None


def test_truncated_doi_needs_the_printed_doi_to_be_a_prefix():
    e = dict(E_DOI, doi="10.1038/s41586-021-9999")
    r = check_entry(e, fake(registered={e["doi"]: False}, records={REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "doi-not-found"
    assert "10.1038/s41586-021-9999" in r.reason


def test_truncated_doi_whose_completion_cannot_be_read_is_unchecked():
    e = dict(E_DOI, doi="10.1038/s41586-021-0381")
    r = check_entry(e, fake(registered={e["doi"]: False},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "unchecked" and not is_problem(r)


def test_truncated_doi_needs_the_same_paper():
    e = dict(E_DOI, doi="10.5555/oth")
    r = check_entry(e, fake(registered={"10.5555/oth": False}, records={"10.5555/other": OTHER},
                            finds={NUMBERED: ("10.5555/other", "crossref-biblio")}))
    assert r.verdict == "doi-not-found"


def test_truncated_doi_match_is_never_exact():
    e = dict(E_DOI, doi="10.1038/S41586-021-0381")
    r = check_entry(e, fake(registered={e["doi"]: False}, records={REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "title-search")}))
    assert r.verdict == "ok-loose" and r.record["doi"] == REC["doi"]
    assert r.differences == ["DOI printed or extracted incompletely"]
    assert r.strategy == "title-search"


def test_titleless_search_hit_is_loose_but_titleless_printed_doi_is_exact():
    e = {"n": 5, "text": TITLELESS, "doi": None}
    found = check_entry(e, fake(records={REC["doi"]: REC},
                                finds={TITLELESS: (REC["doi"], "author-year")}))
    assert found.verdict == "ok-loose"
    assert found.differences == same_paper(TITLELESS, REC, found_by_search=True).differences
    printed = check_entry(dict(e, doi=REC["doi"]), fake(records={REC["doi"]: REC}))
    assert printed.verdict == "ok-exact"


def test_record_under_another_doi_is_loose():
    r = check_entry(E_DOI, fake(records={REC["doi"]: dict(REC, doi="10.1038/alias")}))
    assert r.verdict == "ok-loose"
    assert any("10.1038/alias" in d for d in r.differences)


def test_doi_case_does_not_matter():
    upper = dict(REC, doi=REC["doi"].upper())
    assert check_entry(E_DOI, fake(records={REC["doi"]: upper})).verdict == "ok-exact"


def test_not_found_closest_carries_the_comparison_evidence():
    r = check_entry(E_NODOI, fake(records={"10.5555/other": OTHER},
                                  finds={NUMBERED: ("10.5555/other", "crossref-biblio")}))
    assert r.differences == ["surname Jones not printed"]
    assert r.record is None and "10.5555/other" in r.reason


def test_blank_printed_doi_is_no_doi():
    f = fake(records={REC["doi"]: REC}, finds={NUMBERED: (REC["doi"], "crossref-biblio")})
    r = check_entry(dict(E_NODOI, doi="  "), f)
    assert r.verdict == "ok-exact" and r.strategy == "crossref-biblio"
    assert all(name != "registered" for name, _ in f.calls)


@pytest.mark.parametrize("text", ["https://doi.org/10.1234/other",
                                  "doi: 10.1234/other.", "[6] 10.1234/other"])
def test_an_entry_printing_only_its_doi_is_not_accused(text):
    e = {"n": 6, "text": text, "doi": "10.1234/other"}
    r = check_entry(e, fake(records={"10.1234/other": dict(OTHER, doi="10.1234/other")}))
    assert r.verdict == "not-checked" and not is_problem(r)
    assert r.record["doi"] == "10.1234/other"


def test_non_article_with_a_doi_is_still_looked_up():
    e = {"n": 3, "text": "Emsley, P. (2010). PhD thesis, University of York. "
                         "doi:10.5281/zenodo.2", "doi": "10.5281/zenodo.2"}
    f = fake(registered={"10.5281/zenodo.2": True})
    r = check_entry(e, f)
    assert r.verdict == "not-checked" and ("record", "10.5281/zenodo.2") in f.calls


# --- the one finder chain -------------------------------------------------

@pytest.fixture
def finders(monkeypatch):
    """Patch the three metrics finders; each returns what `answers` holds
    for it (raises it, when it is an exception) and records its
    arguments."""
    answers, calls = {}, []

    def finder(name):
        def call(*args, **kw):
            calls.append((name, args, kw))
            answer = answers.get(name)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return call

    for name in ("find_doi_by_author_year", "find_doi_by_citation", "find_doi"):
        monkeypatch.setattr(metrics, name, finder(name))
    return answers, calls


CHAIN_TEXT = ("Jumper, J., Evans, R. (2021). Highly accurate protein structure "
              "prediction with AlphaFold. Nature 596:583-589.")
AUTHOR_YEAR = {"n": 7, "text": CHAIN_TEXT, "doi": "10.5555/printed",
               "surname": "Jumper", "year": 2021, "journal": "Nature"}


def test_chain_takes_the_printed_doi_first(finders):
    answers, calls = finders
    assert find_entry_doi(AUTHOR_YEAR) == ("10.5555/printed", "entry-doi")
    assert calls == []


@pytest.mark.parametrize("hit,strategy", [
    ("find_doi_by_author_year", "author-year"),
    ("find_doi_by_citation", "crossref-biblio"),
    ("find_doi", "title-search"),
])
def test_chain_order_without_the_printed_doi(finders, hit, strategy):
    answers, calls = finders
    answers[hit] = "10.5555/hit"
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False) == ("10.5555/hit", strategy)
    order = ["find_doi_by_author_year", "find_doi_by_citation", "find_doi"]
    assert [c[0] for c in calls] == order[:order.index(hit) + 1]


def test_chain_arguments(finders):
    answers, calls = finders
    entry = dict(AUTHOR_YEAR, doi=None)
    assert find_entry_doi(entry) == (None, None)
    assert calls[0] == ("find_doi_by_author_year", ("Jumper", 2021),
                        {"journal": "Nature"})
    assert calls[1] == ("find_doi_by_citation", (CHAIN_TEXT,), {})
    assert calls[2] == ("find_doi", (
        "Highly accurate protein structure prediction with AlphaFold",),
        {"year": 2021, "author_names": ["Jumper", "Evans"], "journal": "Nature"})


FINDERS = ("find_doi_by_author_year", "find_doi_by_citation", "find_doi")


def test_chain_goes_past_a_failed_strategy(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    answers["find_doi_by_citation"] = "10.5555/hit"
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False) == ("10.5555/hit", "crossref-biblio")


def test_chain_raises_when_every_strategy_fails(finders):
    answers, calls = finders
    for name in FINDERS:
        answers[name] = metrics.LookupFailed("down")
    with pytest.raises(metrics.LookupFailed):
        find_entry_doi(AUTHOR_YEAR, use_printed=False)
    assert [c[0] for c in calls] == list(FINDERS)


def test_chain_raises_when_a_failure_leaves_nothing_found(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    with pytest.raises(metrics.LookupFailed):
        find_entry_doi(AUTHOR_YEAR, use_printed=False)
    assert [c[0] for c in calls] == list(FINDERS)


def test_chain_without_failure_or_hit_finds_nothing(finders):
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False) == (None, None)


def test_chain_names_the_strategies_that_failed(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    answers["find_doi_by_citation"] = "10.5555/hit"
    failed = []
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False, failed=failed) == \
        ("10.5555/hit", "crossref-biblio")
    assert failed == ["author-year"]


def test_chain_names_no_strategy_when_none_failed(finders):
    answers, calls = finders
    answers["find_doi"] = "10.5555/hit"
    failed = []
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False, failed=failed) == \
        ("10.5555/hit", "title-search")
    assert failed == []


def test_chain_names_every_failed_strategy_before_raising(finders):
    answers, calls = finders
    for name in FINDERS:
        answers[name] = metrics.LookupFailed("down")
    failed = []
    with pytest.raises(metrics.LookupFailed):
        find_entry_doi(AUTHOR_YEAR, use_printed=False, failed=failed)
    assert failed == ["author-year", "crossref-biblio", "title-search"]


def test_live_find_says_whether_the_search_was_complete(finders):
    answers, calls = finders
    answers["find_doi_by_citation"] = "10.5555/hit"
    entry = dict(AUTHOR_YEAR, doi=None)
    assert Lookups.live().find(entry) == ("10.5555/hit", "crossref-biblio", False)
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    assert Lookups.live().find(entry) == ("10.5555/hit", "crossref-biblio", True)


def test_incomplete_search_whose_hit_is_another_paper_is_unchecked(finders, sources):
    answers, calls = finders
    crossref, openalex, _ = sources
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    answers["find_doi_by_citation"] = "10.5555/other"
    openalex["10.5555/other"] = OTHER
    r = check_entry(dict(AUTHOR_YEAR, doi=None), Lookups.live())
    assert r.verdict == "unchecked" and not is_problem(r)
    assert SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_entry_whose_search_failed_part_way_is_unchecked_not_not_found(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    r = check_entry(dict(AUTHOR_YEAR, doi=None), Lookups.live())
    assert r.verdict == "unchecked" and not is_problem(r)


def test_chain_drops_the_author_gate_for_an_organisation(finders):
    answers, calls = finders
    text = ("wwPDB Consortium (2019). Protein Data Bank: the single global "
            "archive for 3D macromolecular structure data. Nucleic Acids Res 47:D520.")
    find_entry_doi({"n": 9, "text": text, "doi": None})
    assert [c[0] for c in calls] == ["find_doi_by_citation", "find_doi"]
    assert calls[1][2]["author_names"] == []


def test_popover_resolves_through_the_chain_then_resolve_doi(finders, monkeypatch):
    import alexandria.viewer as V
    answers, calls = finders
    resolved = []
    monkeypatch.setattr(metrics, "resolve_doi",
                        lambda doi: resolved.append(doi) or {"doi": doi})
    resolve = V.PdfViewerWindow._resolve_reference_blocking  # self unused
    assert resolve(None, dict(E_DOI)) == {"doi": REC["doi"]}
    answers["find_doi_by_citation"] = "10.5555/hit"
    assert resolve(None, dict(E_NODOI)) == {"doi": "10.5555/hit"}
    answers["find_doi_by_citation"] = None
    assert resolve(None, dict(E_NODOI)) is None
    assert resolved == [REC["doi"], "10.5555/hit"]


def test_check_refs_uses_the_shared_chain(finders):
    import check_refs
    answers, calls = finders
    answers["find_doi_by_citation"] = "10.5555/hit"
    assert check_refs.resolve_doi_only(dict(AUTHOR_YEAR, doi=None)) == \
        ("10.5555/hit", "crossref-biblio")
    assert [c[0] for c in calls] == ["find_doi_by_author_year", "find_doi_by_citation"]
    assert check_refs.resolve_doi_only(AUTHOR_YEAR) == ("10.5555/printed", "entry-doi")


# --- Lookups.live: metrics wired in, strictly, with no network ------------

CROSSREF_MSG = {
    "DOI": REC["doi"],
    "title": [REC["title"]],
    "author": [{"given": "John", "family": "Jumper"},
               {"given": "Richard", "family": "Evans"},
               {"given": "Alexander", "family": "Pritzel"}],
    "container-title": ["Nature"],
    "issued": {"date-parts": [[2021, 7, 15]]},
    "volume": "596", "issue": "7873", "page": "583-589",
    "type": "journal-article",
    "updated-by": [{"type": "retraction", "DOI": "10.5555/RET",
                    "updated": {"date-parts": [[2022, 3, 1]]}}],
    "relation": {"is-preprint-of": [{"id-type": "doi", "id": "10.5555/PUB"}]},
}
OPENALEX_WORK = dict(REC, openalex_id="W1", is_retracted=True, abstract="Text.",
                     type="article")


@pytest.fixture
def sources(monkeypatch):
    """Crossref and OpenAlex by-DOI fetches answered from dicts."""
    crossref, openalex, calls = {}, {}, []

    def cr(doi):
        calls.append(("crossref", doi))
        return crossref.get(doi)

    def oa(doi):
        calls.append(("openalex", doi))
        return openalex.get(doi)

    monkeypatch.setattr(metrics, "_fetch_crossref_work_message", cr)
    monkeypatch.setattr(metrics, "fetch_work_by_doi", oa)
    return crossref, openalex, calls


def test_live_record_asks_crossref_first(sources):
    crossref, openalex, calls = sources
    crossref[REC["doi"]] = CROSSREF_MSG
    openalex[REC["doi"]] = OPENALEX_WORK
    rec = Lookups.live().record(REC["doi"])
    assert calls == [("crossref", REC["doi"])]
    assert rec["source"] == "crossref"
    assert (rec["title"], rec["year"], rec["journal"], rec["volume"],
            rec["pages"]) == (REC["title"], 2021, "Nature", "596", "583-589")
    assert rec["authors"] == REC["authors"] and rec["first_author"] == "John Jumper"
    assert rec["crossmark"]["type"] == "retraction"
    assert rec["crossmark"]["year"] == 2022 and rec["crossmark"]["doi"] == "10.5555/ret"
    assert rec["published_doi"] == "10.5555/pub"


def test_live_record_falls_back_to_openalex(sources):
    crossref, openalex, calls = sources
    openalex[REC["doi"]] = OPENALEX_WORK
    rec = Lookups.live().record(REC["doi"])
    assert calls == [("crossref", REC["doi"]), ("openalex", REC["doi"])]
    assert rec["source"] == "openalex" and rec["is_retracted"] is True
    assert rec["crossmark"] is None and rec["published_doi"] is None


def test_live_record_none_when_neither_source_has_it(sources):
    assert Lookups.live().record("10.5555/nowhere") is None


def test_live_record_normalises_a_url_doi(sources):
    crossref, openalex, calls = sources
    Lookups.live().record("https://doi.org/" + REC["doi"])
    assert calls[0] == ("crossref", REC["doi"])


def test_live_check_of_a_crossref_record(sources):
    crossref, openalex, calls = sources
    crossref[REC["doi"]] = CROSSREF_MSG
    r = check_entry(E_DOI, Lookups.live())
    assert r.verdict == "retracted" and r.retraction["doi"] == "10.5555/ret"
    assert r.published_doi == "10.5555/pub" and r.differences == []


def test_live_registered_sends_a_bare_doi(monkeypatch):
    seen = []
    monkeypatch.setattr(metrics, "doi_registered", lambda doi: seen.append(doi) or True)
    live = Lookups.live()
    assert live.registered("https://doi.org/10.5281/zenodo.1") is True
    assert seen == ["10.5281/zenodo.1"]
    with pytest.raises(metrics.LookupFailed):
        live.registered("  ")
    assert seen == ["10.5281/zenodo.1"]


def test_live_find_ignores_the_printed_doi(finders):
    answers, calls = finders
    answers["find_doi_by_citation"] = "10.5555/found"
    assert Lookups.live().find(E_DOI) == ("10.5555/found", "crossref-biblio", False)


def test_live_abstract_comes_from_openalex(sources):
    crossref, openalex, calls = sources
    openalex[REC["doi"]] = OPENALEX_WORK
    assert Lookups.live().abstract(REC["doi"]) == "Text."
    assert Lookups.live().abstract("10.5555/none") is None


def test_live_retracted_is_the_batch_lookup(monkeypatch):
    seen = []
    monkeypatch.setattr(metrics, "retracted_dois",
                        lambda dois: seen.append(list(dois)) or {REC["doi"]})
    assert Lookups.live().retracted([REC["doi"], "10.5555/x"]) == {REC["doi"]}
    assert seen == [[REC["doi"], "10.5555/x"]]


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.setattr(metrics, "_HTTP_MAX_RETRIES", 0)
    monkeypatch.setattr(metrics, "_HTTP_BACKOFF_BASE", 0)
    monkeypatch.setattr(metrics, "_crossref_throttle", lambda: None)
    monkeypatch.setattr(metrics, "_openalex_paused_until", 0.0)

    def down(req, timeout=None):
        raise urllib.error.URLError("no route")
    monkeypatch.setattr(metrics.urllib.request, "urlopen", down)


def test_live_lookups_fail_loudly_when_the_network_is_down(no_network):
    live = Lookups.live()
    for call, arg in ((live.record, REC["doi"]), (live.find, E_NODOI),
                      (live.registered, REC["doi"]), (live.retracted, [REC["doi"]]),
                      (live.abstract, REC["doi"])):
        with pytest.raises(metrics.LookupFailed):
            call(arg)
    # The same fetch outside the live wrapper is the old quiet None.
    assert metrics._fetch_crossref_work_message(REC["doi"]) is None
    assert check_entry(E_DOI, live).verdict == "unchecked"
    assert check_entry(E_NODOI, live).verdict == "unchecked"


def test_chain_with_the_network_down_is_quiet_for_the_popover(no_network):
    entry = dict(AUTHOR_YEAR, doi=None, journal=None)
    assert find_entry_doi(entry) == (None, None)
    with metrics.strict_lookups(), pytest.raises(metrics.LookupFailed):
        find_entry_doi(entry)


# --- fix round 1: a rejected hit resumes the chain ------------------------

SHELXT = "10.1107/S2053273314026370"   # Acta Cryst A71, 3-8 (2015)
SHELXL = "10.1107/S2053229614024218"   # Acta Cryst C71, 3-8 (2015)
SHELDRICK = {"n": 1, "text": "Sheldrick, G. M. (2015). Acta Cryst. C71, 3–8.",
             "doi": None, "surname": "Sheldrick", "year": 2015,
             "journal": "Acta Cryst. C"}


def _sheldrick_msg(doi, title, journal):
    return {"DOI": doi, "title": [title],
            "author": [{"given": "George M.", "family": "Sheldrick"}],
            "container-title": [journal],
            "issued": {"date-parts": [[2015, 1, 1]]},
            "volume": "71", "issue": "1", "page": "3-8",
            "type": "journal-article"}


@pytest.fixture
def sheldrick(finders, sources):
    """The reviewer's probe: author-year finds SHELXT (Acta A), Crossref's
    matcher would find SHELXL (Acta C), the paper printed."""
    answers, finder_calls = finders
    crossref, openalex, source_calls = sources
    crossref[SHELXT] = _sheldrick_msg(
        SHELXT, "SHELXT - Integrated space-group and crystal-structure "
        "determination", "Acta Crystallographica Section A Foundations and Advances")
    crossref[SHELXL] = _sheldrick_msg(
        SHELXL, "Crystal structure refinement with SHELXL",
        "Acta Crystallographica Section C Structural Chemistry")
    answers["find_doi_by_author_year"] = SHELXT
    answers["find_doi_by_citation"] = SHELXL
    return finder_calls, source_calls


def test_sheldrick_wrong_author_year_hit_does_not_end_the_search(sheldrick):
    finder_calls, source_calls = sheldrick
    r = check_entry(SHELDRICK, Lookups.live())
    assert r.verdict == "ok-loose" and r.record["doi"] == SHELXL
    assert r.strategy == "crossref-biblio"
    assert [c[0] for c in finder_calls] == ["find_doi_by_author_year",
                                            "find_doi_by_citation"]


def test_sheldrick_truncated_doi_is_completed_by_a_later_strategy(sheldrick, monkeypatch):
    finder_calls, source_calls = sheldrick
    monkeypatch.setattr(metrics, "doi_registered", lambda doi: False)
    r = check_entry(dict(SHELDRICK, doi="10.1107/S20532296140"), Lookups.live())
    assert r.verdict == "ok-loose" and r.record["doi"] == SHELXL
    assert "DOI printed or extracted incompletely" in r.differences
    # SHELXT does not start with the printed DOI: never fetched.
    assert ("crossref", SHELXT) not in source_calls


def test_wrong_first_hit_then_the_paper_is_used():
    # The wrong hit's numbers differ too: a titleless entry whose volume
    # and first page agree is now a loose match under another first author
    # (final review I2).
    e = {"n": 5, "text": TITLELESS, "doi": None}
    other = dict(OTHER, volume="12", pages="1-10")
    r = check_entry(e, fake(records={"10.5555/other": other, REC["doi"]: REC},
                            finds={TITLELESS: [("10.5555/other", "author-year"),
                                               (REC["doi"], "crossref-biblio")]}))
    assert r.verdict == "ok-loose" and r.record["doi"] == REC["doi"]
    assert r.strategy == "crossref-biblio"


def test_chain_used_up_gives_not_found_with_the_first_rejected_record():
    third = dict(OTHER, doi="10.5555/third", first_author="Bo Li", authors=["Bo Li"])
    f = fake(records={"10.5555/other": OTHER, "10.5555/third": third},
             finds={NUMBERED: [("10.5555/other", "author-year"),
                               ("10.5555/third", "crossref-biblio")]})
    r = check_entry(E_NODOI, f)
    assert r.verdict == "not-found" and r.closest["doi"] == "10.5555/other"
    assert r.differences == ["surname Jones not printed"]
    assert r.strategy == "author-year"
    assert [c for c in f.calls if c[0] == "find"] == [("find", E_NODOI)] * 3


def test_the_same_doi_from_two_strategies_is_fetched_once():
    f = fake(records={"10.5555/other": OTHER},
             finds={NUMBERED: [("10.5555/other", "author-year"),
                               ("10.5555/OTHER", "crossref-biblio")]})
    r = check_entry(E_NODOI, f)
    assert r.verdict == "not-found"
    assert [c for c in f.calls if c[0] == "record"] == [("record", "10.5555/other")]


@pytest.mark.parametrize("rest", [
    [metrics.LookupFailed("OpenAlex paused")],          # resumed chain raises
    [("10.5555/third", "title-search", True)],             # resumed chain was cut short
])
def test_a_failure_anywhere_in_the_resumed_chain_is_unchecked(rest):
    third = dict(OTHER, doi="10.5555/third")
    r = check_entry(E_NODOI, fake(
        records={"10.5555/other": OTHER, "10.5555/third": third},
        finds={NUMBERED: [("10.5555/other", "author-year")] + rest}))
    assert r.verdict == "unchecked" and SEARCH_INCOMPLETE_BY_SEARCH in r.reason


def test_an_early_failure_is_remembered_when_the_chain_is_used_up():
    r = check_entry(E_NODOI, fake(
        records={"10.5555/other": OTHER},
        finds={NUMBERED: [("10.5555/other", "crossref-biblio", True)]}))
    assert r.verdict == "unchecked"


def test_a_failed_record_does_not_stop_the_walk():
    f = fake(records={REC["doi"]: REC},
             finds={NUMBERED: [("10.5555/down", "author-year"),
                               (REC["doi"], "crossref-biblio")]})
    first = f.record

    def record(doi):
        if doi == "10.5555/down":
            raise metrics.LookupFailed("down")
        return first(doi)
    f.record = record
    r = check_entry(E_NODOI, f)
    assert r.verdict == "ok-exact" and r.strategy == "crossref-biblio"


def test_an_unreadable_hit_does_not_stop_the_walk():
    r = check_entry(E_NODOI, fake(
        records={REC["doi"]: REC},
        finds={NUMBERED: [("10.5555/gone", "author-year"), (REC["doi"], "title-search")]}))
    assert r.verdict == "ok-exact" and r.strategy == "title-search"


def test_intended_paper_found_after_a_wrong_hit():
    e = dict(E_DOI, doi="10.5555/other")
    third = dict(OTHER, doi="10.5555/third")
    r = check_entry(e, fake(
        records={"10.5555/other": OTHER, "10.5555/third": third, REC["doi"]: REC},
        finds={NUMBERED: [("10.5555/other", "author-year"), ("10.5555/third", "crossref-biblio"),
                          (REC["doi"], "title-search")]}))
    assert r.verdict == "doi-elsewhere" and r.intended["doi"] == REC["doi"]
    assert SEARCH_INCOMPLETE not in r.reason


def test_intended_search_failing_after_a_wrong_hit_says_so():
    e = dict(E_DOI, doi="10.5555/other")
    third = dict(OTHER, doi="10.5555/third")
    r = check_entry(e, fake(
        records={"10.5555/other": OTHER, "10.5555/third": third},
        finds={NUMBERED: [("10.5555/third", "author-year"),
                          metrics.LookupFailed("down")]}))
    assert r.verdict == "doi-elsewhere" and r.intended is None
    assert SEARCH_INCOMPLETE in r.reason


def test_truncated_doi_completed_after_a_hit_that_is_not_a_completion():
    f = fake(registered={TRUNCATED["doi"]: False},
             records={"10.5555/other": OTHER, REC["doi"]: REC},
             finds={NUMBERED: [("10.5555/other", "author-year"),
                               (REC["doi"], "crossref-biblio")]})
    r = check_entry(TRUNCATED, f)
    assert r.verdict == "ok-loose" and _INCOMPLETE_DOI_TEXT in r.differences
    assert ("record", "10.5555/other") not in f.calls


def test_chain_resumes_after_a_strategy(finders):
    answers, calls = finders
    for name in FINDERS:
        answers[name] = "10.5555/" + name
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False, after="author-year") == \
        ("10.5555/find_doi_by_citation", "crossref-biblio")
    assert find_entry_doi(AUTHOR_YEAR, after="crossref-biblio") == \
        ("10.5555/find_doi", "title-search")
    assert find_entry_doi(AUTHOR_YEAR, after="title-search") == (None, None)
    assert [c[0] for c in calls] == ["find_doi_by_citation", "find_doi"]


def test_resumed_chain_raises_only_for_its_own_failures(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = metrics.LookupFailed("OpenAlex paused")
    failed = []
    assert find_entry_doi(AUTHOR_YEAR, use_printed=False, after="author-year",
                          failed=failed) == (None, None)
    assert failed == []
    answers["find_doi"] = metrics.LookupFailed("OpenAlex paused")
    with pytest.raises(metrics.LookupFailed):
        find_entry_doi(AUTHOR_YEAR, use_printed=False, after="crossref-biblio")


def test_live_find_resumes_after_a_strategy(finders):
    answers, calls = finders
    answers["find_doi_by_author_year"] = "10.5555/a"
    answers["find_doi_by_citation"] = "10.5555/b"
    entry = dict(AUTHOR_YEAR, doi=None)
    assert Lookups.live().find(entry, after="author-year") == \
        ("10.5555/b", "crossref-biblio", False)
    assert [c[0] for c in calls] == ["find_doi_by_citation"]


# --- final review: what a printed DOI may send, and what it can be -------

from alexandria.ref_check import (  # noqa: E402
    CheckRun, RecordUnavailable, check_entries, format_report)

# What the parser made of a DOI with figure legends glued on (C2).
LEGEND_DOI = ("10.1000/test.25figurelegendsfigure1.overallstructureofthesecret"
              "complexdeterminedinthisconfidentialworkat2.1angstromresolution")


@pytest.mark.parametrize("doi", [
    LEGEND_DOI,                     # a run of 40+ letters, over 120 characters
    "10.1000/" + "a1" * 60,         # over 120 characters
    "10.1000/test.1" + "x" * 40,    # a run of 40 letters
    "10.12/abc",                    # not a DOI's shape
    "10.1000/abc def",
    "doi 10.1000/abc",
])
def test_unreadable_printed_doi_is_never_sent(doi):
    f = fake(records={REC["doi"]: REC},
             finds={NUMBERED: (REC["doi"], "crossref-biblio")})
    r = check_entry(dict(E_DOI, doi=doi), f)
    assert [a for n, a in f.calls if n in ("record", "registered")] == [REC["doi"]]
    assert [a.get("doi") for n, a in f.calls if n == "find"] == [None]
    assert r.verdict == "ok-loose"
    assert "printed DOI could not be read reliably" in r.differences
    assert "could not be read reliably" in r.reason


def test_readable_doi_shapes_are_used():
    for doi in ("10.1000/test.25", "10.1107/S2059798319011471",
                "10.1016/s0022-2836(05)80269-4", "10.48550/arxiv.2207.12657"):
        f = fake(records={doi: dict(REC, doi=doi)})
        check_entry(dict(E_DOI, doi=doi), f)
        assert ("record", doi) in f.calls


def test_unreadable_doi_found_nowhere_is_not_found_and_says_why():
    r = check_entry(dict(E_DOI, doi=LEGEND_DOI), fake())
    assert r.verdict == "not-found"
    assert "could not be read reliably" in r.reason
    line = format_report(CheckRun([r], True)).splitlines()[2]
    assert line == ("[1] No matching record was found in Crossref or OpenAlex "
                    "(the printed DOI could not be read reliably, so it was "
                    "not used).")


def test_unreadable_doi_on_a_book_is_not_checked_and_says_why():
    e = {"n": 4, "text": "Drenth, J. (2007). Principles of Protein X-ray "
                         "Crystallography. Springer, New York.", "doi": LEGEND_DOI}
    f = fake()
    r = check_entry(e, f)
    assert r.verdict == "not-checked" and f.calls == []
    assert "could not be read reliably" in r.reason


def _finder_texts(f):
    return [a["text"] for n, a in f.calls if n == "find"]


def test_finder_text_stops_at_a_heading_after_the_reference():
    tail = (" Figure legends Figure 1. Overall structure of the secret "
            "complex determined in this confidential work.")
    f = fake()
    check_entry({"n": 25, "text": NUMBERED + tail, "doi": None}, f)
    assert _finder_texts(f) == [NUMBERED]
    f = fake()
    check_entry({"n": 25, "text": NUMBERED + " Table 1. Data collection for "
                 "the confidential crystal form.", "doi": None}, f)
    assert _finder_texts(f) == [NUMBERED]


@pytest.mark.parametrize("text", [
    "Hahn, T. (2005). International Tables for Crystallography. Acta Cryst. "
    "A61, 1-10.",
    "Smith, J. (2020). Funding of science in Europe. Sci. Policy 12, 1-10.",
    "Smith, J. (2020). Data availability statements in biology. "
    "PLoS Biol. 18, e300.",
])
def test_finder_text_keeps_heading_words_inside_a_title(text):
    f = fake()
    check_entry({"n": 1, "text": text, "doi": None}, f)
    assert _finder_texts(f) == [text]


def test_finder_text_is_at_most_500_characters():
    text = NUMBERED + " " + "unheaded words " * 60
    f = fake()
    check_entry({"n": 1, "text": text, "doi": None}, f)
    assert _finder_texts(f) == [text[:500]]


def test_doi_with_trailing_characters_is_loose_not_unregistered():
    e = dict(E_DOI, doi=REC["doi"] + "64")      # a margin number glued on
    r = check_entry(e, fake(registered={e["doi"]: False}, records={REC["doi"]: REC},
                            finds={NUMBERED: (REC["doi"], "crossref-biblio")}))
    assert r.verdict == "ok-loose"
    assert "DOI printed or extracted with trailing characters" in r.differences
    assert REC["doi"] in r.reason


def test_trailing_characters_need_the_same_paper():
    e = dict(E_DOI, doi="10.5555/other64")
    r = check_entry(e, fake(records={"10.5555/other": OTHER},
                            finds={NUMBERED: ("10.5555/other", "crossref-biblio")}))
    assert r.verdict == "doi-not-found"


def _openalex_unavailable(f):
    def record(doi):
        f.calls.append(("record", doi))
        raise RecordUnavailable("OpenAlex paused (test)")
    f.record = record
    return f


def test_openalex_paused_and_doi_unregistered_is_doi_not_found():
    f = _openalex_unavailable(fake(registered={"10.5555/bogus": False}))
    r = check_entry(dict(E_DOI, doi="10.5555/bogus"), f)
    assert r.verdict == "doi-not-found"
    assert f.calls.count(("registered", "10.5555/bogus")) == 1


def test_openalex_paused_unregistered_and_search_incomplete_is_unchecked():
    f = _openalex_unavailable(fake(
        registered={"10.5555/bogus": False},
        finds={NUMBERED: [metrics.LookupFailed("OpenAlex paused")]}))
    assert check_entry(dict(E_DOI, doi="10.5555/bogus"), f).verdict == "unchecked"


def test_openalex_paused_unregistered_but_cut_short_is_still_loose():
    e = dict(E_DOI, doi=REC["doi"] + "64")
    f = fake(registered={e["doi"]: False},
             finds={NUMBERED: (REC["doi"], "crossref-biblio")})

    def record(doi):
        f.calls.append(("record", doi))
        if doi == e["doi"]:
            raise RecordUnavailable("OpenAlex paused (test)")
        return REC
    f.record = record
    r = check_entry(e, f)
    assert r.verdict == "ok-loose"


def test_openalex_paused_and_doi_registered_is_unchecked_and_says_why():
    f = _openalex_unavailable(fake(registered={"10.5555/known": True}))
    r = check_entry(dict(E_DOI, doi="10.5555/known"), f)
    assert r.verdict == "unchecked"
    assert "registered" in r.reason and "could not be fetched" in r.reason


def test_openalex_paused_and_doi_org_down_is_unchecked():
    f = _openalex_unavailable(fake(fail={"registered"}))
    assert check_entry(dict(E_DOI, doi="10.5555/x"), f).verdict == "unchecked"


@pytest.mark.parametrize("registered,verdict", [(False, "doi-not-found"),
                                                (True, "unchecked")])
def test_live_record_asks_doi_org_when_openalex_cannot_be_asked(
        sources, finders, monkeypatch, registered, verdict):
    crossref, openalex, calls = sources

    def paused(doi):
        calls.append(("openalex", doi))
        raise metrics.LookupFailed("OpenAlex paused")
    monkeypatch.setattr(metrics, "fetch_work_by_doi", paused)
    asked = []
    monkeypatch.setattr(metrics, "doi_registered",
                        lambda doi: asked.append(doi) or registered)
    r = check_entry(dict(E_DOI, doi="10.5555/bogus"), Lookups.live())
    assert r.verdict == verdict
    assert calls == [("crossref", "10.5555/bogus"), ("openalex", "10.5555/bogus")]
    assert asked == ["10.5555/bogus"]
    if registered:
        assert "could not be fetched" in r.reason


def test_live_record_with_crossref_down_does_not_ask_doi_org(no_network,
                                                             monkeypatch):
    asked = []
    monkeypatch.setattr(metrics, "doi_registered",
                        lambda doi: asked.append(doi) or False)
    with pytest.raises(metrics.LookupFailed):
        Lookups.live().record(REC["doi"])
    assert asked == []


def test_openalex_only_retraction_says_so():
    r = check_entry(E_DOI, fake(records={REC["doi"]: dict(REC, is_retracted=True)}))
    assert r.verdict == "retracted"
    assert r.retraction["source"] == "openalex"
    assert r.reason == "The cited paper is marked as retracted in OpenAlex."
    rec = dict(REC, crossmark={"type": "retraction", "label": "Retracted",
                               "year": 2022, "doi": "10.5555/ret"})
    r = check_entry(E_DOI, fake(records={REC["doi"]: rec}))
    assert r.retraction["source"] == "crossref"
    assert r.reason == "The cited paper was retracted in 2022 (notice: 10.5555/ret)."


def test_loose_match_upgraded_to_retracted_keeps_its_differences():
    e = {"n": 31, "text": "Jumper, J. et al. (2021). Nature 596, 583.", "doi": None}
    rec = dict(REC, crossmark={"type": "retraction", "label": "Retracted",
                               "year": 2022, "doi": "10.5555/ret"})
    r = check_entry(e, fake(records={REC["doi"]: rec},
                            finds={e["text"]: (REC["doi"], "author-year")}))
    assert r.verdict == "retracted"
    assert r.differences == [
        "no title printed; matched on surname, year, volume, page"]


# --- final review I3: only positive evidence of an article is searched ---

@pytest.mark.parametrize("text", [
    "Stryer, L. (1995). Biochemistry, 4th ed. New York: W. H. Freeman.",
    "DeLano, W. L. (2002). The PyMOL Molecular Graphics System. DeLano "
    "Scientific, San Carlos, CA.",
    "R Core Team (2021). R: A language and environment for statistical "
    "computing. R Foundation for Statistical Computing, Vienna, Austria.",
    "Drenth, J. (2007). Principles of Protein X-ray Crystallography. "
    "Springer, New York.",
    "International Tables for Crystallography (2006). Vol. F. Dordrecht: "
    "Kluwer.",
])
def test_books_and_software_are_not_checked_and_not_searched(text):
    f = fake()
    r = check_entry({"n": 1, "text": text, "doi": None}, f)
    assert r.verdict == "not-checked" and f.calls == []


def test_a_preprint_without_a_doi_is_searched():
    text = ("Evans, R. et al. (2021). Protein complex prediction with "
            "AlphaFold-Multimer. bioRxiv.")
    f = fake()
    r = check_entry({"n": 1, "text": text, "doi": None}, f)
    assert [n for n, _ in f.calls] == ["find"]
    assert r.verdict == "not-found"


# --- re-review: an unreadable DOI leaves no trace in any lookup ------------

GLUED = ("10.1000/test.25figurelegendsfigure1.overallstructureofthesecret"
         "complexdeterminedinthisconfidentialworkat2.1angstromresolution")


@pytest.mark.parametrize("text,hit", [
    # The reviewer's probe entry: the search finds nothing.
    ("Smith, J. (2019). A title of some length here. J. Invented Res. 25, "
     "125–135. https://doi.org/" + GLUED, None),
    # The search finds the paper, so record and retraction batch run too.
    (NUMBERED + " https://doi.org/" + GLUED, REC["doi"]),
])
def test_unreadable_doi_reaches_no_lookup_at_all(text, hit):
    query = " ".join(text.split(" https://doi.org/")[0].split())
    f = fake(records={REC["doi"]: REC},
             finds={query: (hit, "crossref-biblio")} if hit else None)
    run = check_entries([{"n": 25, "text": text, "doi": GLUED}], f)
    assert [a["text"] for n, a in f.calls if n == "find"] == [query]
    assert f.calls, "the entry was looked up"
    for name, arg in f.calls:
        assert "figurelegends" not in str(arg), name
    if hit:
        assert run.results[0].verdict == "ok-loose"
        assert ("retracted", [REC["doi"]]) in f.calls


def test_a_readable_doi_keeps_the_links_in_the_finder_text():
    text = NUMBERED + " https://doi.org/10.1000/test.25"
    f = fake(registered={"10.1000/test.25": False})
    check_entry({"n": 25, "text": text, "doi": "10.1000/test.25"}, f)
    assert [a["text"] for n, a in f.calls if n == "find"] == [text]
