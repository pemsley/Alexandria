"""same_paper: exact and loose agreement between a printed reference and a record."""
import subprocess
import sys

import pytest

from alexandria.ref_check import same_paper, looks_like_article

REC = dict(title="Highly accurate protein structure prediction with AlphaFold",
           year=2021, authors=["John Jumper", "Richard Evans"],
           first_author="John Jumper", volume="596", pages="583-589",
           doi="10.1038/s41586-021-03819-2")
NUMBERED = ("Jumper, J. et al. Highly accurate protein structure prediction "
            "with AlphaFold. Nature 596, 583–589 (2021).")
TITLELESS = "Jumper, J. et al. (2021). Nature, 596, 583–589."


def test_exact():
    m = same_paper(NUMBERED, REC, printed_doi=REC["doi"])
    assert m.same and m.exact and m.differences == []


def test_different_paper_is_not_same():
    other = dict(REC, title="A survey of cryo-EM methods", first_author="Ann Jones",
                 authors=["Ann Jones"])
    assert not same_paper(NUMBERED, other, printed_doi="10.1/x").same


def test_year_off_by_one_is_loose():
    m = same_paper(NUMBERED, dict(REC, year=2022), printed_doi=REC["doi"])
    assert m.same and not m.exact and not m.year_differs
    assert m.differences == ["year printed 2021, record 2022"]


def test_year_off_by_three_is_details_differ():
    m = same_paper(NUMBERED, dict(REC, year=2018), printed_doi=REC["doi"])
    assert m.same and m.year_differs and not m.exact


def test_no_year_printed_is_loose():
    text = NUMBERED.replace(" (2021)", "")
    m = same_paper(text, REC, printed_doi=REC["doi"])
    assert m.same and not m.exact and "no year printed" in m.differences


def test_partial_title_is_loose():
    text = NUMBERED.replace("Highly accurate protein", "Accurate protein")
    m = same_paper(text, REC, printed_doi=REC["doi"])
    assert m.same and not m.exact and any("title" in d for d in m.differences)


@pytest.mark.parametrize("text", [
    NUMBERED.upper(),
    NUMBERED.replace("prediction", "predic-\ntion"),
    NUMBERED.replace("AlphaFold", "<i>AlphaFold</i>"),
])
def test_case_hyphenation_markup_stay_exact(text):
    assert same_paper(text, REC, printed_doi=REC["doi"]).exact


def test_diacritics():
    rec = dict(REC, first_author="Isabel Usón", authors=["Isabel Usón"])
    assert same_paper(NUMBERED.replace("Jumper, J.", "Uson, I."), rec,
                      printed_doi=REC["doi"]).same


def test_surname_first_form_and_particles():
    rec = dict(REC, first_author="Berg, Anna van der", authors=["Berg, Anna van der"])
    text = NUMBERED.replace("Jumper, J.", "van der Berg, A.")
    assert same_paper(text, rec, printed_doi=REC["doi"]).same
    rec2 = dict(REC, first_author="Anna Smith-Jones", authors=["Anna Smith-Jones"])
    assert same_paper(NUMBERED.replace("Jumper, J.", "Smith-Jones, A."), rec2,
                      printed_doi=REC["doi"]).same


def test_surname_must_be_whole_word():
    rec = dict(REC, first_author="John Jump", authors=["John Jump"])
    assert not same_paper(NUMBERED, rec, printed_doi=REC["doi"]).same


def test_consortium_author_is_capped_at_loose():
    rec = dict(REC, first_author="wwPDB Consortium", authors=["wwPDB Consortium"])
    m = same_paper(NUMBERED.replace("Jumper, J. et al.", "wwPDB Consortium."), rec,
                   printed_doi=REC["doi"])
    assert m.same and not m.exact and "organisation as author" in m.differences


def test_record_without_authors_is_loose():
    m = same_paper(NUMBERED, dict(REC, authors=[], first_author=""),
                   printed_doi=REC["doi"])
    assert m.same and not m.exact and "organisation as author" in m.differences


def test_titleless_needs_volume_and_page():
    assert same_paper(TITLELESS, REC, printed_doi=REC["doi"]).exact
    assert not same_paper(TITLELESS, dict(REC, volume="601", pages="12-20"),
                          printed_doi=REC["doi"]).same


def test_titleless_record_without_volume_is_loose():
    m = same_paper(TITLELESS, dict(REC, volume="", pages=""),
                   printed_doi=REC["doi"])
    assert m.same and not m.exact
    assert m.differences == ["record has no volume or pages; "
                             "matched on surname and year"]


def test_titleless_found_by_search_is_loose():
    m = same_paper(TITLELESS, REC, found_by_search=True)
    assert m.same and not m.exact
    assert "no title printed; matched on surname, year, volume, page" in m.differences


def test_search_hit_with_exact_title_is_exact():
    assert same_paper(NUMBERED, REC, found_by_search=True).exact


@pytest.mark.parametrize("text,expected", [
    (NUMBERED, True), (TITLELESS, True),
    ("Emsley, P. (2010). PhD thesis, University of York.", False),
    ("The PyMOL Molecular Graphics System, Version 2.0, Schrödinger, LLC.", False),
    ("https://github.com/example/tool (accessed 3 May 2024).", False),
    ("Rupp, B. (2009). Biomolecular Crystallography. New York: Garland Science Press.", False),
    ("https://example.org/page", False),
    ("Smith, J. (2020). Something. J. Biol. Chem. 12, 34-56 https://doi.org/10.1/x", True),
    ("x1.", False),
])
def test_looks_like_article(text, expected):
    assert looks_like_article(text) is expected


def test_import_leaves_gtk_out():
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys, alexandria.ref_check; print('gi' in sys.modules)"],
        capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
