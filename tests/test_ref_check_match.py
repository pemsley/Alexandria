"""same_paper: exact and loose agreement between a printed reference and a record."""
import subprocess
import sys

import pytest

from alexandria.ref_check import same_paper, looks_like_article

# Complete as a real record is (ruling 5: on the titleless path a word the
# record does not explain makes the match loose): the journal, and every
# author the entries below print.
REC = dict(title="Highly accurate protein structure prediction with AlphaFold",
           year=2021, authors=["John Jumper", "Richard Evans", "Alexander Pritzel"],
           first_author="John Jumper", journal="Nature", volume="596",
           pages="583-589", doi="10.1038/s41586-021-03819-2")
NUMBERED = ("Jumper, J. et al. Highly accurate protein structure prediction "
            "with AlphaFold. Nature 596, 583–589 (2021).")
TITLELESS = "Jumper, J. et al. (2021). Nature, 596, 583–589."
# The Coot paper as Crossref lists it: every author and the journal, which
# is what lets an entry's names and journal abbreviation be explained.
COOT = dict(title="Features and development of Coot", year=2010,
            authors=["Paul Emsley", "Bernhard Lohkamp", "William G. Scott",
                     "Kevin Cowtan"],
            first_author="Paul Emsley",
            journal="Acta Crystallographica Section D Biological Crystallography",
            volume="66", pages="486-501", doi="10.1107/S0907444910007493")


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
    # "Jump" is not found in "Jumper". With the title printed in full that
    # is a loose match naming the author (final review I2), never exact.
    rec = dict(REC, first_author="John Jump", authors=["John Jump"])
    m = same_paper(NUMBERED, rec, printed_doi=REC["doi"])
    assert not m.exact
    assert "record's first author John Jump not printed" in m.differences


def test_consortium_author_is_capped_at_loose():
    rec = dict(REC, first_author="wwPDB Consortium", authors=["wwPDB Consortium"])
    m = same_paper(NUMBERED.replace("Jumper, J. et al.", "wwPDB Consortium."), rec,
                   printed_doi=REC["doi"])
    assert m.same and not m.exact and "organisation as author" in m.differences


def test_record_without_authors_is_loose():
    m = same_paper(NUMBERED, dict(REC, authors=[], first_author=""),
                   printed_doi=REC["doi"])
    assert m.same and not m.exact and "record lists no authors" in m.differences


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
    assert ("record title not found among the printed words; "
            "year, volume and page agree") in m.differences
    other = _same(text.replace("596:583-9", "601:12-20"))
    assert not other.same and other.differences


def test_iucr_titleless():
    text = ("Emsley, P., Lohkamp, B., Scott, W. G. & Cowtan, K. (2010). "
            "Acta Cryst. D66, 486–501.")
    m = _same(text, COOT)
    assert m.same and m.exact
    assert _same(text.replace("D66", "Nature, D66"), COOT).same


def test_jmb_titleless():
    rec = dict(REC, year=2020, authors=["Jo Smith"], first_author="Jo Smith",
               journal="Journal of Molecular Biology", volume="432",
               pages="100-110")
    m = _same("Smith, J. (2020). J. Mol. Biol. 432, 100–110.", rec)
    assert m.same and m.exact


def test_aps_titleless():
    text = ("P. Emsley, B. Lohkamp, W. G. Scott, and K. Cowtan, "
            "Acta Cryst. D 66, 486 (2010).")
    m = _same(text, COOT)
    assert m.same and m.exact


def test_titleless_missing_numbers_on_entry_is_not_same_with_reason():
    m = _same(TITLELESS, dict(REC, volume="601", pages="12-20"))
    assert not m.same
    assert m.differences == ["volume 601 and page 12 not among the numbers printed"]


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
    # Ruling round 2: with no title, volume or page to compare, a year two
    # or more away is the only evidence besides the surname, and it disagrees.
    m = _same(TITLELESS, dict(rec, year=2015))
    assert not m.same and not m.exact
    assert m.differences == ["year printed 2021, record 2015; nothing else to compare"]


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
    assert ("2 words printed that are not in the record: bound, things"
            in m.differences)


def test_title_needs_word_boundary():
    rec = dict(REC, title="Prediction with AlphaFo")
    assert not _same(NUMBERED, rec).exact


def test_surname_absent_says_why():
    # Another title as well: a surname alone would now be loose (I2).
    m = _same(NUMBERED, dict(REC, first_author="Ann Jones", authors=["Ann Jones"],
                             title="A survey of cryo-EM methods"))
    assert not m.same and m.differences == ["surname Jones not printed"]


# --- fix round 2: the controller's cases (evidence, no style parsing) ---

AF_DOI = "10.1038/s41586-021-03819-2"
MULTIMER = "Protein complex prediction with AlphaFold-Multimer"
MULTIMER_AGREES = ("title differs from record (3 of 6 words match); "
                   "year, volume and page agree")


@pytest.mark.parametrize("text", [
    # 1-5: a sibling paper's title over the AlphaFold paper's numbers
    "Jumper J, Evans R, Pritzel A. {}. Nature 596:583-589 (2021).".format(MULTIMER),
    "Jumper, J. (2021) {}, Nature, 596, 583–589.".format(MULTIMER),
    "Jumper, J. et al. {}. Nature 596, 583–589 (2021). https://doi.org/{}".format(
        MULTIMER, AF_DOI),
    "Jumper, J. et al. {}. Nature 596, 583–589 (2021). doi:{}".format(MULTIMER, AF_DOI),
    "J. Jumper, R. Evans, {}, Nature 596 (2021) 583–589.".format(MULTIMER),
    "Jumper, J. (2021). Protein Complex Prediction With AlphaFold-Multimer. "
    "Nature, 596, 583–589.",
])
def test_wrong_title_over_agreeing_numbers_is_loose(text):
    m = _same(text)
    assert m.same and not m.exact
    assert MULTIMER_AGREES in m.differences


def test_one_word_wrong_title_is_not_exact():
    # 6: "Coot" is one of the record title's words, printed without the rest.
    m = _same("Emsley, P. (2010). Coot. Acta Cryst. D66, 486–501.", COOT)
    assert m.same and not m.exact
    assert m.differences == ["title: 1 of 3 words match"]


def test_two_word_wrong_title_is_loose():
    # 6 and ruling 5: two unexplained words are under the three that mean
    # "something else is printed", but titleless is exact only when every
    # printed word is explained.
    m = _same("Emsley, P. (2010). Refmac revisited. Acta Cryst. D66, 486–501.", COOT)
    assert m.same and not m.exact
    assert m.differences == ["2 printed words not explained by the record: "
                             "refmac, revisited"]


@pytest.mark.parametrize("text,rec", [
    # 8-12
    ("Jumper, J., Evans, R. & Pritzel, A. (2021). Nature, 596, 583–589. "
     "https://doi.org/" + AF_DOI, REC),
    ("Jumper, J., Evans, R. & Pritzel, A. (2021). Nature 596, 583–589. "
     "doi:" + AF_DOI, REC),
    ("Jumper, J.; Evans, R. Nature 2021, 596, 583–589.", REC),
    ("J. Jumper, R. Evans, A. Pritzel, Highly accurate protein structure "
     "prediction with AlphaFold. Nature 596, 583–589 (2021).",
     dict(REC, authors=["John Jumper", "Richard Evans", "Alexander Pritzel"])),
    ("J. Jumper et al., Highly accurate protein structure prediction with "
     "AlphaFold. Nature 596, 583–589 (2021).", REC),
])
def test_correct_citation_is_exact(text, rec):
    m = _same(text, rec)
    assert m.same and m.exact and m.differences == []


def test_in_press_without_page_is_loose():
    # 13
    m = _same("Emsley, P., Lohkamp, B., Scott, W. G. & Cowtan, K. (2010). "
              "Acta Cryst. D66, in the press.", COOT)
    assert m.same and not m.exact
    assert m.differences == ["page not printed"]


def test_titleless_without_numbers_is_loose():
    # 14
    m = _same("Jumper, J. et al. (2021). Nature.")
    assert m.same and not m.exact
    assert m.differences == ["volume and page not printed; "
                             "matched on surname and year"]
    m = _same("Jumper, J. et al. (2021). Nature, 596.")
    assert m.same and not m.exact
    assert m.differences == ["page not printed"]


def test_record_without_title_is_loose():
    # 15
    m = _same("Jumper, J. et al. (2021). Highly accurate protein structure "
              "prediction with AlphaFold. Nature.", dict(REC, title=None))
    assert m.same and not m.exact
    assert "record has no title" in m.differences


def test_extra_words_after_the_exact_title():
    # 17: only "friends" is unexplained, and one stray word after an exact
    # title is tolerated; a second is not.
    text = ("Jumper J, Evans R, Pritzel A. Highly accurate protein structure "
            "prediction with AlphaFold and friends. Nature. 2021;596:583-9.")
    assert _same(text).exact
    m = _same(text.replace("and friends", "and good friends"))
    assert m.same and not m.exact
    assert m.differences == ["2 words printed that are not in the record: "
                             "good, friends"]


@pytest.mark.parametrize("text,reason", [
    # 18-20
    ("Jones, A. & Smith, B. (2019). A survey of cryo-EM methods for membrane "
     "proteins. J. Struct. Biol. 205, 1–10.", "surname Jumper not printed"),
    ("Jumper, J. et al. (2021). Nature, 601, 12–20.",
     "volume 596 and page 583 not among the numbers printed"),
    ("Jumper, J. et al. {}. Nature 601, 12–20 (2022).".format(MULTIMER),
     "title not found in entry"),
])
def test_not_same_says_why(text, reason):
    m = _same(text)
    assert not m.same and not m.exact
    assert m.differences == [reason]


# --- fix round 2: found by the implementer's probe (realistic records) ---

# The AlphaFold paper as Crossref lists it: a journal, and the authors an
# entry prints. Against it nothing in a correct entry is left unexplained,
# so a wrong title's words are all that remain.
AF_FULL = dict(REC, journal="Nature", issue="7873",
               authors=["John Jumper", "Richard Evans", "Alexander Pritzel",
                        "Tim Green", "Michael Figurnov", "Olaf Ronneberger"])


@pytest.mark.parametrize("text", [
    "Jumper J, Evans R, Pritzel A. {}. Nature 596:583-589 (2021).".format(MULTIMER),
    "Jumper, J. et al. {}. Nature 596, 583–589 (2021).".format(MULTIMER),
    "Jumper, J. et al. Applying and improving AlphaFold at CASP14. "
    "Nature 596, 583–589 (2021).",
    "Jumper J, Evans R, Pritzel A, et al. Applying and improving AlphaFold "
    "at CASP14. Nature. 2021;596:583-9.",
    "Jumper, J. et al. Accurate structure prediction. Nature 596, 583–589 (2021).",
    "Jumper, J. et al. Structure prediction. Nature 596, 583–589 (2021).",
])
def test_wrong_title_against_a_full_record_is_not_exact(text):
    # Only two of the Multimer title's words are missing from the record's
    # title; the shared ones ("protein", "prediction", "alphafold") are
    # evidence that a title is printed, not words the record explains.
    m = _same(text, AF_FULL)
    assert m.same and not m.exact
    assert any(d.startswith("title") for d in m.differences)


def test_correct_entries_against_a_full_record_stay_exact():
    for text in (NUMBERED, TITLELESS,
                 "Jumper J, Evans R, Pritzel A, et al. Highly accurate protein "
                 "structure prediction with AlphaFold. Nature. 2021 Aug;"
                 "596(7873):583-589. doi: 10.1038/s41586-021-03819-2. "
                 "Epub 2021 Jul 15. PMID: 34265844; PMCID: PMC8371605.",
                 "Jumper, J.; Evans, R.; Pritzel, A. Nature 2021, 596, 583–589."):
        m = _same(text, AF_FULL)
        assert m.same and m.exact, (text, m)


AFDB = dict(title="AlphaFold Protein Structure Database: massively expanding "
                  "the structural coverage of protein-sequence space with "
                  "high-accuracy models", year=2022,
            authors=["Mihaly Varadi", "Stephen Anyango", "Mandar Deshpande"],
            first_author="Mihaly Varadi", journal="Nucleic Acids Research",
            volume="50", issue="D1", pages="D439-D444")
HUMPHREYS = dict(title="Computed structures of core eukaryotic protein complexes",
                 year=2021, authors=["Ian R. Humphreys", "Jimin Pei"],
                 first_author="Ian R. Humphreys", journal="Science",
                 volume="374", issue="6573", pages="eabm4805")


@pytest.mark.parametrize("text,rec", [
    ("Varadi, M. et al. AlphaFold Protein Structure Database. "
     "Nucleic Acids Res. 50, D439–D444 (2022).", AFDB),
    ("Varadi M, Anyango S, Deshpande M, et al. AlphaFold Protein Structure "
     "Database. Nucleic Acids Res. 2022;50(D1):D439-D444.", AFDB),
    ("Humphreys, I. R. et al. Core eukaryotic complexes. Science 374, "
     "eabm4805 (2021).", HUMPHREYS),
])
def test_shortened_title_with_article_number_is_not_accused(text, rec):
    # A page that is not a number ("D439", "eabm4805") is compared as a
    # whole word, so a correct entry that drops a subtitle still has its
    # volume and page to agree on.
    m = _same(text, rec)
    assert m.same and not m.exact
    assert any(d.startswith("title differs from record") for d in m.differences)


def test_article_number_as_page():
    m = _same("Varadi, M., Anyango, S., Deshpande, M. et al. (2022). "
              "Nucleic Acids Res. 50, D439–D444.", AFDB)
    assert m.same and m.exact
    m = _same("Humphreys, I. R., Pei, J. et al. (2021). Science, 374, eabm4806.",
              HUMPHREYS)
    assert not m.same
    assert m.differences == ["page eabm4805 not among the numbers printed"]


@pytest.mark.parametrize("text,rec,expected", [
    # An identifier's digits are not a page printed differently.
    ("Jumper J, et al. Nature. 2021;596. PMID: 34265844; PMCID: PMC8371605.",
     AF_FULL, ["page not printed"]),
    # The record's issue accounts for "(7873)".
    ("Jumper, J. et al. (2021). Nature 596(7873).", AF_FULL, ["page not printed"]),
    # "583-9" abbreviates the last page; no volume is printed.
    ("Jumper J, Evans R, Pritzel A, et al. Nature. 2021;583-9.", AF_FULL,
     ["volume not printed"]),
    # A volume in the 1800-2099 range is not a year printed.
    ("Smith, J. (2020). Biochim. Biophys. Acta 1864, 129–135.",
     dict(title="Some protein", year=2020, authors=["Jo Smith"],
          first_author="Jo Smith", journal="Biochimica et Biophysica Acta",
          volume="1864", pages="129-135"), []),
    ("Smith, J. Biochim. Biophys. Acta 1864, 129–135.",
     dict(title="Some protein", year=2020, authors=["Jo Smith"],
          first_author="Jo Smith", journal="Biochimica et Biophysica Acta",
          volume="1864", pages="129-135"), ["no year printed"]),
])
def test_numbers_the_record_explains(text, rec, expected):
    m = _same(text, rec)
    assert m.same and m.differences == expected


# --- fix round 3: controller ruling round 3 ---------------------------------

CASP14 = dict(title="Applying and improving AlphaFold at CASP14", year=2021,
              authors=["John Jumper", "Richard Evans", "Alexander Pritzel",
                       "Tim Green"], first_author="John Jumper",
              journal="Proteins: Structure, Function, and Bioinformatics",
              volume="89", issue="12", pages="1711-1721")
KRAUS = dict(title="Cryo-EM structures of a lipid flippase in four conformations",
             year=2018, authors=["Lena Kraus", "Martin Weber", "Sara Lindqvist"],
             first_author="Lena Kraus",
             journal="Nature Structural & Molecular Biology",
             volume="25", issue="3", pages="230-238")
KIM = dict(title="Regulation of iron uptake by a two-component system", year=2012,
           authors=["Hyun Kim", "Laura Walsh"], first_author="Hyun Kim",
           journal="Journal of Biological Chemistry", volume="287", issue="14",
           pages="11021-11030")
SIPPL = dict(title="Calculation of conformational ensembles from potentials "
                   "of mean force", year=1990, authors=["Manfred J. Sippl"],
             first_author="Manfred J. Sippl", journal="Journal of Molecular Biology",
             volume="213", issue="4", pages="859-883")
IMOD = dict(title="Computer visualization of three-dimensional image data "
                  "using IMOD", year=1996,
            authors=["James R. Kremer", "David N. Mastronarde", "J. Richard McIntosh"],
            first_author="James R. Kremer", journal="Journal of Structural Biology",
            volume="116", issue="1", pages="71-76")
AF_ALL = dict(AF_FULL, authors=AF_FULL["authors"] + ["David Silver",
                                                     "Andrew W. Senior"])
DIFFERENT_TITLE = ("title differs from record",
                   "record title not found among the printed words")


@pytest.mark.parametrize("text,rec", [
    ("Jumper, J. et al. Protein structure and function. Proteins 89, "
     "1711–1721 (2021).", CASP14),
    ("Jumper J, Evans R, Pritzel A, et al. Protein function prediction with "
     "bioinformatics tools. Proteins. 2021;89(12):1711-1721.", CASP14),
    ("Kraus, L. et al. Structural biology of molecular machines. Nat. Struct. "
     "Mol. Biol. 25, 230–238 (2018).", KRAUS),
    ("Kim, H. & Walsh, L. (2012). Biological chemistry of heme proteins. "
     "J. Biol. Chem. 287, 11021–11030.", KIM),
    ("Varadi, M. et al. Nucleic acid research tools. Nucleic Acids Res. 50, "
     "D439–D444 (2022).", AFDB),
    ("Sippl, M. J. Molecular biology of the gene. J. Mol. Biol. 213, 859–883 "
     "(1990).", SIPPL),
    ("Kremer, J. R., Mastronarde, D. N. & McIntosh, J. R. (1996). Structural "
     "biology of spliceosomes. J. Struct. Biol. 116, 71–76.", IMOD),
    ("Emsley, P. et al. (2010). Crystallographic structure refinement. "
     "Acta Cryst. D66, 486–501.", COOT),
    ("Jumper, J. et al. Silver, green and senior. Nature 596, 583–589 (2021).",
     AF_ALL),
])
def test_title_of_words_the_record_explains_is_not_exact(text, rec):
    # Ruling 1: two or more lowercase content words are a printed title,
    # however well the record's journal and author names explain them.
    m = _same(text, rec)
    assert m.same and not m.exact
    assert any(d.startswith(DIFFERENT_TITLE) for d in m.differences)


def test_lowercase_journal_name_is_the_accepted_cost():
    # Ruling 1's cost: a titleless entry printing its journal in lowercase
    # reads as a printed title. Numbers agree, so it is loose, not accused.
    rec = dict(title="A database of ribosomal RNA modifications", year=2022,
               authors=["John Smith", "Kate Jones"], first_author="John Smith",
               journal="Nucleic Acids Research", volume="50", pages="439-444")
    m = _same("Smith J, Jones K. Nucleic acids research 2022;50:439-444.", rec)
    assert m.same and not m.exact
    assert m.differences == ["record title not found among the printed words; "
                             "year, volume and page agree"]


def test_different_title_with_record_lacking_page():
    # Ruling 2: nothing disagrees and the volume agrees, so loose.
    rec = dict(HUMPHREYS, pages=None)
    m = _same("Humphreys, I. R. et al. Core eukaryotic complexes. Science 374 "
              "(2021).", rec)
    assert m.same and not m.exact
    assert m.differences == ["title differs from record (3 of 6 words match); "
                             "year and volume agree", "record has no page"]
    m = _same("Humphreys, I. R. et al. Core eukaryotic complexes. Science 375 "
              "(2021).", rec)
    assert not m.same and m.differences == ["title not found in entry"]


SHELXT = dict(title="SHELXT – Integrated space-group and crystal-structure "
                    "determination", year=2015, authors=["George M. Sheldrick"],
              first_author="George M. Sheldrick",
              journal="Acta Crystallographica Section A Foundations and Advances",
              volume="71", issue="1", pages="3-8")


def test_journal_section_letter_must_agree():
    # Ruling 3: SHELXL is Acta Cryst. C71, 3-8; SHELXT is A71, 3-8.
    m = _same("Sheldrick, G. M. (2015). Acta Cryst. C71, 3–8.", SHELXT)
    assert not m.same
    assert m.differences == ["journal section C printed, record is section A"]
    m = _same("Sheldrick, G. M. (2015). Acta Cryst. A71, 3–8.", SHELXT)
    assert m.same and m.exact
    m = _same("Sheldrick, G. M. (2015). Acta Cryst. A 71, 3–8.", SHELXT)
    assert m.same and m.exact


@pytest.mark.parametrize("printed,recorded", [
    ("Mueller", "Jürgen Müller"),
    ("Müller", "Jürgen Mueller"),
    ("Müller", "Jürgen Mueller"),       # decomposed u + diaeresis
    ("Schroeder", "Gunnar F. Schröder"),
])
def test_umlaut_transliteration_both_ways(printed, recorded):
    # Ruling 4.
    rec = dict(REC, first_author=recorded, authors=[recorded])
    m = _same(NUMBERED.replace("Jumper", printed), rec)
    assert m.same and m.exact


# --- fix round 4: controller ruling round 4 ---------------------------------

@pytest.mark.parametrize("text,rec", [
    # F1: Title Case and capitals, built from journal and author words.
    ("Jumper, J.; Evans, R.; Pritzel, A. Protein Structure and Function. "
     "Proteins 2021, 89, 1711–1721.", CASP14),
    ("Sippl, M. J. Molecular Biology of the Gene. J. Mol. Biol. 1990, 213, "
     "859–883.", SIPPL),
    ("Emsley, P.; Lohkamp, B.; Scott, W. G.; Cowtan, K. Crystallographic "
     "Structure Refinement. Acta Crystallogr., Sect. D: Biol. Crystallogr. "
     "2010, 66, 486–501.", COOT),
    ("Kim, Hyun, and Laura Walsh. \"Biological Chemistry of Heme Proteins.\" "
     "Journal of Biological Chemistry 287, no. 14 (2012): 11021–11030.", KIM),
    ("Jumper, J. et al. PROTEIN STRUCTURE AND FUNCTION. Proteins 89, "
     "1711–1721 (2021).", CASP14),
])
def test_title_case_wrong_title_is_not_exact(text, rec):
    # Ruling 5: each journal word and name token explains one printed word,
    # and titleless is exact only with nothing left unexplained.
    m = _same(text, rec)
    assert m.same and not m.exact and m.differences


@pytest.mark.parametrize("text,rec", [
    ("Emsley, P., Lohkamp, B., Scott, W. G. & Cowtan, K. (2010). "
     "Acta Cryst. D66, 486–501.", COOT),
    ("Emsley, P.; Lohkamp, B.; Scott, W. G.; Cowtan, K. Acta Crystallogr., "
     "Sect. D: Biol. Crystallogr. 2010, 66, 486–501.", COOT),
    ("Jumper, J.; Evans, R.; Pritzel, A. Nature 2021, 596, 583–589.", AF_FULL),
    ("J. Jumper, R. Evans, A. Pritzel, T. Green, M. Figurnov, O. Ronneberger "
     "and et al., Nature, 2021, 596, 583–589.", AF_FULL),
])
def test_correct_titleless_entries_stay_exact(text, rec):
    m = _same(text, rec)
    assert m.same and m.exact and m.differences == []


def test_one_for_one_names_the_word_left_over():
    # "Protein ... Proteins": the journal's own word takes "proteins".
    m = _same("Jumper, J.; Evans, R.; Pritzel, A. Protein Structure and "
              "Function. Proteins 2021, 89, 1711–1721.", CASP14)
    assert m.differences == ["1 printed word not explained by the record: protein"]


CHEM_EUR_J = dict(title="A family of chiral catalysts for ring opening", year=2019,
                  authors=["Anna Schmidt", "Bruno Ortiz", "Chen Li"],
                  first_author="Anna Schmidt",
                  journal="Chemistry – A European Journal", volume="25",
                  pages="3012-3020")


@pytest.mark.parametrize("text", [
    "Schmidt A, Ortiz B, Li C (2019) Chem Eur J 25:3012–3020",
    "Schmidt A, Ortiz B, Li C. Chem Eur J 25 (2019) 3012–3020",
])
def test_article_in_journal_name_is_not_a_section(text):
    # F2 / ruling 6: "A" in "Chemistry – A European Journal" is no section.
    m = _same(text, CHEM_EUR_J)
    assert m.same and m.exact


JPCB = dict(title="Hydration dynamics at a protein surface", year=2019,
            authors=["Kyung Lee", "Sun Park"], first_author="Kyung Lee",
            journal="The Journal of Physical Chemistry B", volume="123",
            pages="4567-4575")
SECTION_C_NOT_A = "journal section C printed, record is section A"


@pytest.mark.parametrize("text,rec,reason", [
    # F3 / ruling 6: section letters away from the volume.
    ("Sheldrick, G. M. Acta Crystallogr., Sect. C: Struct. Chem. 2015, 71, 3–8.",
     SHELXT, SECTION_C_NOT_A),
    ("G. M. Sheldrick, Acta Crystallogr., Sect. C: Struct. Chem., 2015, 71, 3–8.",
     SHELXT, SECTION_C_NOT_A),
    ("Lee, K.; Park, S. J. Phys. Chem. A 2019, 123, 4567–4575.", JPCB,
     "journal section A printed, record is section B"),
])
def test_section_letter_away_from_the_volume(text, rec, reason):
    m = _same(text, rec)
    assert not m.same and m.differences == [reason]


@pytest.mark.parametrize("text,rec", [
    ("Sheldrick, G. M. Acta Crystallogr., Sect. A: Found. Adv. 2015, 71, 3–8.",
     SHELXT),
    ("G. M. Sheldrick, Acta Crystallogr., Sect. A: Found. Adv., 2015, 71, 3–8.",
     SHELXT),
    ("Lee, K.; Park, S. J. Phys. Chem. B 2019, 123, 4567–4575.", JPCB),
])
def test_section_letter_that_agrees_is_exact(text, rec):
    m = _same(text, rec)
    assert m.same and m.exact


ZAAC = dict(title="Synthesis and structure of a new boron cluster", year=2019,
            authors=["Hans Becker", "Ulrich Vogel"], first_author="Hans Becker",
            journal="Zeitschrift für anorganische und allgemeine Chemie",
            volume="645", pages="1201-1206")
MULTIMER_PREPRINT = dict(title=MULTIMER, year=2021,
                         authors=["Richard Evans", "Michael O'Neill",
                                  "Alexander Pritzel"],
                         first_author="Richard Evans", journal="bioRxiv",
                         volume=None, pages=None)


@pytest.mark.parametrize("text,rec", [
    # F4 / ruling 7: status words and dotted journal abbreviations are not prose.
    ("H. Becker, U. Vogel, Z. anorg. allg. Chem. 2019, in press.", ZAAC),
    ("Jumper, J. et al. (2021). Nature, manuscript under review.", AF_FULL),
    ("R. Evans, ... bioRxiv preprint, posted October 2021.", MULTIMER_PREPRINT),
])
def test_status_words_on_a_titleless_entry_are_not_a_title(text, rec):
    m = _same(text, rec)
    assert m.same


def test_name_particles_are_not_prose():
    rec = dict(title="Crystal structure of a copper(II) complex", year=2019,
               authors=["Nur Aisyah binti Ahmad", "Siti Hajar binti Hassan"],
               first_author="Nur Aisyah binti Ahmad",
               journal="Acta Crystallographica Section E Crystallographic "
                       "Communications", volume="75", pages="123-127")
    m = _same("binti Ahmad, N. A. & binti Hassan, S. H. (2019). Acta Cryst. "
              "E75, 123–127.", rec)
    assert m.same and m.exact


# --- final review I2: a disagreement on the surname alone is loose --------

_TAIL = ("Highly accurate protein structure prediction with AlphaFold. "
         "Nature 596, 583–589 (2021).")


def _person(name, *more):
    return dict(REC, first_author=name, authors=[name] + list(more))


@pytest.mark.parametrize("text,record,author", [
    ("Jumper, J., Evans, R. & Pritzel, A. " + _TAIL,          # given/family swapped
     _person("Jumper John", "Evans Richard"), "Jumper John"),
    ("Berg, A. van der, Evans, R. " + _TAIL,
     _person("Anna van der Berg", "Richard Evans"), "Anna van der Berg"),
    ("García, J., Evans, R. " + _TAIL,
     _person("Juan García López", "Richard Evans"), "Juan García López"),
    ("AlphaFold Consortium. " + _TAIL, REC, "John Jumper"),
    ("Mueller, J., Evans, R. " + _TAIL,                     # record dropped the umlaut
     _person("Jurgen Muller", "Richard Evans"), "Jurgen Muller"),
])
def test_surname_alone_disagreeing_is_loose_with_the_author_named(
        text, record, author):
    m = same_paper(text, record, printed_doi=REC["doi"])
    assert m.same and not m.exact and not m.year_differs
    assert "record's first author {} not printed".format(author) in m.differences


def test_surname_alone_disagreeing_without_a_title_needs_volume_and_page():
    rec = _person("Anna van der Berg", "Richard Evans")
    m = same_paper("Berg, A. van der & Evans, R. (2021). Nature 596, 583–589.",
                   rec, printed_doi=REC["doi"])
    assert m.same and not m.exact
    assert "record's first author Anna van der Berg not printed" in m.differences
    m = same_paper("Berg, A. van der & Evans, R. (2021). Nature 596.", rec,
                   printed_doi=REC["doi"])
    assert not m.same and m.differences == ["surname van der Berg not printed"]


def test_surname_alone_disagreeing_keeps_the_year_rule():
    m = same_paper("Mueller, J., Evans, R. " + _TAIL,
                   dict(_person("Jurgen Muller", "Richard Evans"), year=2015))
    assert m.same and m.year_differs
    assert "year printed 2021, record 2015" in m.differences


def test_wrong_author_and_wrong_title_beside_the_dois_numbers_is_another_paper():
    """The classic Frankenstein copies the DOI's volume and pages; a
    different title and a different first author together are not a
    disagreement on the surname alone."""
    m = same_paper("Smith, A. & Jones, B. (2021). A survey of cryo-EM methods "
                   "for membrane proteins. Nature 596, 583–589.", REC,
                   printed_doi=REC["doi"])
    assert not m.same and m.differences == ["surname Jumper not printed"]


def test_surname_rescue_needs_a_title_of_substance():
    rec = dict(_person("Ann Jones"), title="Introduction", volume="1",
               pages="1-2", journal="J. Struct. Biol.")
    m = same_paper("Smith, J. (2021). Introduction to cryo-EM. J. Struct. "
                   "Biol. 12, 34-56.", rec, found_by_search=True)
    assert not m.same and m.differences == ["surname Jones not printed"]


# --- final review I3: positive evidence of an article ---------------------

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
    "International Tables for Crystallography (2006). Vol. F, ch. 18.4, "
    "pp. 375-381. Dordrecht: Kluwer.",
    "Jumper, J. et al. (2021). Nature, in press.",
    "Smith, J. Things. J. Mol. Biol. 431, 100-110.",           # no year
])
def test_no_volume_and_page_is_not_an_article(text):
    assert looks_like_article(text) is False


@pytest.mark.parametrize("text", [
    NUMBERED, TITLELESS,
    "Jumper J, Evans R. Highly accurate. Nature. 2021;596(7873):583-9.",
    "Jumper, J.; Evans, R. Nature 2021, 596, 583–589.",
    "Emsley, P. et al. (2010). Acta Cryst. D66, 486–501.",
    "Smith, J. Things. J. Mol. Biol. 431 (2019) 100–110.",
    "Smith J. Things. Sci Adv 2021;7:eabc1234.",
    "Smith, J. Things. Phys. Rev. B 99, 014101 (2019).",
    "Smith J (2021) Things. PLoS Comput Biol 17(3): e1008795.",
    "Smith, J. (2019). Things. Nature (London) 596, 583.",
])
def test_volume_and_page_with_a_year_is_an_article(text):
    assert looks_like_article(text) is True


@pytest.mark.parametrize("text", [
    "Evans, R. et al. (2021). Protein complex prediction with "
    "AlphaFold-Multimer. bioRxiv.",
    "Smith, J. (2020). Things. medRxiv 2020.05.10.20097261.",
    "Smith, J. (2022). Things. arXiv:2207.12657.",
    "Smith, J. (2021). Things. ChemRxiv.",
    "Smith, J. (2021). Things. Research Square.",
    "Smith, J. (2020). Things. SSRN.",
    "Smith, J. (2020). Things. Preprint.",
])
def test_a_preprint_with_a_year_is_searched(text):
    assert looks_like_article(text) is True


def test_a_preprint_needs_a_year():
    assert looks_like_article("Smith, J. Things about stuff. bioRxiv.") is False


# --- final review I4: a few stray lowercase words are not a title ---------

_NO_NUMBERS = dict(REC, volume=None, pages=None, issue=None)


@pytest.mark.parametrize("record", [REC, _NO_NUMBERS])
@pytest.mark.parametrize("text,words", [
    ("For recent reviews, see: Jumper, J.; Evans, R. Nature 2021, in press.",
     "recent, reviews"),
    ("Jumper, J., Evans, R. & Pritzel, A. (2021). Nature, early view.",
     "early, view"),
    ("Jumper, J. et al. (2021). Nature, corrected proof.", "corrected, proof"),
])
def test_two_stray_lowercase_words_are_loose_not_another_paper(
        text, words, record):
    m = same_paper(text, record, printed_doi=REC["doi"])
    assert m.same and not m.exact
    assert "2 printed words not explained by the record: " + words \
        in m.differences


@pytest.mark.parametrize("text", [
    "Jumper, J. et al. (2021). Nature 601, early view.",      # volume disagrees
    "Jumper, J. et al. (2015). Nature, early view.",          # year off
    "Jumper, J. et al. (2021). Nature, the early fold view.", # three words
])
def test_stray_lowercase_words_with_something_disagreeing_stay_another_paper(
        text):
    m = same_paper(text, REC, printed_doi=REC["doi"])
    assert not m.same and m.differences == ["title not found in entry"]
