"""A PDF's /Title is written by whatever laid the page out, so for
scans and typeset proofs it is often a production artefact rather
than the paper's name. These only reach the card when there is no
DOI to enrich from — the scanned-paper case, where the card can
least afford a line of gibberish.

Real examples: Watson & Crick (Nature 1953) carries `171-4356indd.indd`;
4 of 19 PDFs in one working library carried a typesetter's page
marker such as `jm6c00865 1..15`.
"""

import pytest

from alexandria.extract import looks_like_production_artefact_title as rejects


@pytest.mark.parametrize("title", [
    "171-4356indd.indd",            # Watson & Crick, Nature 1953
    "Microsoft Word - draft.doc",
    "jm6c00865 1..15",              # ACS typesetter page marker
    "jm6c00996 1..33",
    "manuscript 1..11",
    "manuscript",
    "Untitled",
    "untitled document",
    "no job name",
])
def test_artefacts_are_rejected(title):
    assert rejects(title) is True


@pytest.mark.parametrize("title", [
    "Molecular Structure of Nucleic Acids",
    "Attention is All you Need",
    "MolProbity: all-atom structure validation for macromolecules",
    "Suppl Fig 1 (020307)",         # a supplement's real caption
    "Bandicoot: C++ Library for GPU Linear Algebra",
    # Has spaces, so the filename-shape test must not fire even
    # though it ends in an artefact extension.
    "Reading and writing .doc files with Python",
])
def test_real_titles_survive(title):
    assert rejects(title) is False


def test_empty_and_none_are_not_artefacts():
    assert rejects("") is False
    assert rejects(None) is False


def test_watson_crick_pdf_falls_back_to_the_filename(tmp_path):
    """End-to-end: the file's own metadata asserts an InDesign
    filename, and nothing should carry that through to the record."""
    import os
    from alexandria import extract
    pdf = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "watson-and-crick-molecular-structure-of-nucleic-acids"
        "-Nature-1953-171737a0.pdf")
    if not os.path.isfile(pdf):
        pytest.skip("sample PDF not present")
    rec = extract.extract_from_pdf(pdf)
    assert rec["title"] != "171-4356indd.indd"
    assert not rec["title"]
