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


# --- fix round 1: probes from the review, with the reviewer's strings ---

def _same(text, rec=REC, **kw):
    return same_paper(text, rec, printed_doi=kw.pop("printed_doi", REC["doi"]), **kw)


def test_frankenstein_vancouver_is_not_exact():
    text = ("Jumper J, Evans R, Pritzel A. Protein complex prediction with "
            "AlphaFold-Multimer. Nature. 2021;596:583-9.")
    m = _same(text)
    assert not m.exact
    assert not m.same or any("title" in d for d in m.differences)


def test_vancouver_partial_title_is_not_exact():
    text = ("Jumper J, Evans R. Accurate protein structure prediction with "
            "AlphaFold. Nature. 2021;596:583-9.")
    m = _same(text)
    assert m.same and not m.exact
    assert any(d.startswith("title:") for d in m.differences)


def test_titled_entry_wrong_volume_stays_exact():
    # Deliberate non-goal (ruling R1): volume and pages are not compared
    # when the entry prints a title; formats differ too much between sources.
    text = NUMBERED.replace("596, 583–589", "601, 12–20")
    assert _same(text).exact


def test_voltage_title_is_not_exact():
    rec = dict(REC, title="Voltage sensing in ion channels")
    text = ("Jumper, J. et al. Voltage sensing in potassium channels. "
            "Nature 596, 583–589 (2021).")
    m = _same(text, rec)
    assert m.same and not m.exact
    assert "title: 3 of 4 words match" in m.differences


def test_triazole_title_is_not_exact():
    rec = dict(REC, title="Synthesis of 1,2,4-triazoles by copper catalysis")
    text = ("Jumper, J. et al. Synthesis of 1,2,3-triazoles by copper "
            "catalysis. Nature 596, 583–589 (2021).")
    assert not _same(text, rec).exact


def test_record_without_title_is_not_exact():
    m = _same(NUMBERED, dict(REC, title=""))
    assert not m.exact and "record has no title" in m.differences


def test_unknown_shape_unmatched_title_is_loose_with_numbers():
    text = "Jumper J, Evans R. Something else entirely here. Nature. 2021;596:583-9."
    m = _same(text)
    assert m.same and not m.exact
    assert "title not found; matched on surname, year, volume, page" in m.differences
    other = _same(text.replace("596:583-9", "601:12-20"))
    assert not other.same and other.differences


def test_iucr_titleless():
    rec = dict(REC, title="Features and development of Coot", year=2010,
               authors=["Paul Emsley", "Bernhard Lohkamp"], first_author="Paul Emsley",
               volume="66", pages="486-501")
    text = ("Emsley, P., Lohkamp, B., Scott, W. G. & Cowtan, K. (2010). "
            "Acta Cryst. D66, 486–501.")
    m = _same(text, rec)
    assert m.same and m.exact
    assert _same(text.replace("D66", "Nature, D66"), rec).same


def test_jmb_titleless():
    rec = dict(REC, year=2020, authors=["Jo Smith"], first_author="Jo Smith",
               volume="432", pages="100-110")
    m = _same("Smith, J. (2020). J. Mol. Biol. 432, 100–110.", rec)
    assert m.same and m.exact


def test_aps_titleless():
    rec = dict(REC, title="Features and development of Coot", year=2010,
               authors=["Paul Emsley"], first_author="Paul Emsley",
               volume="66", pages="486-501")
    text = ("P. Emsley, B. Lohkamp, W. G. Scott, and K. Cowtan, "
            "Acta Cryst. D 66, 486 (2010).")
    m = _same(text, rec)
    assert m.same and m.exact


def test_titleless_missing_numbers_on_entry_is_not_same_with_reason():
    m = _same(TITLELESS, dict(REC, volume="601", pages="12-20"))
    assert not m.same
    assert m.differences == ["volume 601 and page 12 not printed"]


@pytest.mark.parametrize("text", [
    "Smith, J. Biosynthesis of haem in bacteria. J. Biol. Chem. 12, 34-56 (2020).",
    "Smith, J. A hypothesis about folding. J. Biol. Chem. 12, 34-56 (2020).",
    "Smith, J. Conversion 3 of ligands. J. Biol. Chem. 12, 34-56 (2020).",
])
def test_looks_like_article_keeps_real_titles(text):
    assert looks_like_article(text) is True


def test_looks_like_article_still_rejects_thesis_and_version():
    assert looks_like_article("Emsley, P. (2010). A thesis on things, York.") is False
    assert looks_like_article("Schrodinger LLC, PyMOL version 2.0 software.") is False


def test_titleless_record_without_numbers_and_year_is_loose():
    rec = dict(REC, volume="", pages="")
    m = _same("Jumper, J. et al. Nature, 596, 583–589.", rec)
    assert m.same and not m.exact and not m.year_differs
    assert "matched on surname only" in " ".join(m.differences)
    m = _same(TITLELESS, dict(rec, year=2015))
    assert m.same and m.year_differs and not m.exact


def test_titleless_record_without_year_is_loose():
    m = _same(TITLELESS, dict(REC, year=None))
    assert m.same and not m.exact


def test_transliterated_surname():
    rec = dict(REC, first_author="Jens Møller", authors=["Jens Møller"])
    assert _same(NUMBERED.replace("Jumper, J.", "Moller, J."), rec).same
    rec = dict(REC, first_author="Anna Łukasz", authors=["Anna Łukasz"])
    assert _same(NUMBERED.replace("Jumper, J.", "Lukasz, A."), rec).same


def test_non_latin_surname_is_not_an_organisation():
    rec = dict(REC, first_author="Ли Ван", authors=["Ли Ван"])
    m = _same(NUMBERED.replace("Jumper, J.", "Ван, Л."), rec)
    assert m.same and "organisation as author" not in m.differences


def test_linebreak_at_real_hyphen_is_exact():
    rec = dict(REC, title="Cryo-EM structure of the thing")
    text = ("Jumper, J. et al. Cryo-\nEM structure of the thing. "
            "Nature 596, 583–589 (2021).")
    assert _same(text, rec).exact


def test_extra_printed_words_are_not_exact():
    text = NUMBERED.replace("AlphaFold.", "AlphaFold bound to things.")
    m = _same(text)
    assert m.same and not m.exact
    assert "title: 3 extra words printed" in m.differences


def test_title_needs_word_boundary():
    rec = dict(REC, title="Prediction with AlphaFo")
    assert not _same(NUMBERED, rec).exact


def test_surname_absent_says_why():
    m = _same(NUMBERED, dict(REC, first_author="Ann Jones", authors=["Ann Jones"]))
    assert not m.same and m.differences == ["surname Jones not printed"]
