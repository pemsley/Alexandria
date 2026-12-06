"""Strict lookups: a failed request is not "no such paper"."""

import io
import json
import threading
import time
import urllib.error

import pytest

from alexandria import metrics as M


class _Resp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(M, "_HTTP_MAX_RETRIES", 0)
    monkeypatch.setattr(M, "_HTTP_BACKOFF_BASE", 0)
    monkeypatch.setattr(M, "_crossref_throttle", lambda: None)
    monkeypatch.setattr(M, "_openalex_paused_until", 0.0)


def _patch(monkeypatch, handler):
    monkeypatch.setattr(M.urllib.request, "urlopen",
                        lambda req, timeout=None: handler(req))


def _raise_net(req):
    raise urllib.error.URLError("no route")


def _raise_404(req):
    raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO())


@pytest.fixture
def no_net(monkeypatch):
    _patch(monkeypatch, _raise_net)


@pytest.fixture
def http_404(monkeypatch):
    _patch(monkeypatch, _raise_404)


@pytest.fixture
def openalex_json(monkeypatch):
    _patch(monkeypatch, lambda req: _Resp({
        "id": "https://openalex.org/W1",
        "doi": "https://doi.org/10.1/x",
        "title": "T",
        "is_retracted": True,
        "type": "article",
        "abstract_inverted_index": {"Hello": [0], "world": [1]},
    }))


@pytest.fixture
def handle_json(monkeypatch):
    def handler(req):
        if "known" in req.full_url and "unknown" not in req.full_url:
            return _Resp({"responseCode": 1})
        if "unknown" in req.full_url:
            return _Resp({"responseCode": 100})
        raise urllib.error.URLError("down")
    _patch(monkeypatch, handler)


@pytest.fixture
def capture_request(monkeypatch):
    class Box:
        headers = None
    box = Box()

    def handler(req):
        box.headers = dict(req.headers)
        return _Resp({"responseCode": 1})
    _patch(monkeypatch, handler)
    return box


@pytest.fixture
def capture_urls(monkeypatch):
    urls = []

    def handler(req):
        urls.append(req.full_url)
        return _Resp({"results": []})
    _patch(monkeypatch, handler)
    return urls


def test_default_mode_still_returns_none_on_network_error(no_net):
    assert M._fetch_crossref_work_message("10.1/x") is None


def test_strict_mode_raises_on_network_error(no_net):
    with M.strict_lookups(), pytest.raises(M.LookupFailed):
        M._fetch_crossref_work_message("10.1/x")


def test_strict_mode_404_is_still_no_match(http_404):
    with M.strict_lookups():
        assert M._fetch_crossref_work_message("10.1/x") is None


def test_strict_mode_raises_on_server_error(monkeypatch):
    def h(req):
        raise urllib.error.HTTPError(req.full_url, 503, "x", {},
                                     io.BytesIO())
    _patch(monkeypatch, h)
    assert M._fetch_crossref_work_message("10.1/x") is None
    with M.strict_lookups(), pytest.raises(M.LookupFailed):
        M._fetch_crossref_work_message("10.1/x")


def test_strict_mode_raises_while_openalex_paused(monkeypatch):
    monkeypatch.setattr(M, "_openalex_paused_until", time.monotonic() + 60)
    assert M.fetch_work_by_doi("10.1/x") is None
    with M.strict_lookups(), pytest.raises(M.LookupFailed):
        M.fetch_work_by_doi("10.1/x")


@pytest.mark.parametrize("finder", [
    lambda: M.find_doi_by_citation("Smith J (2019) A title. J Mol Biol 1, 2."),
    lambda: M.find_doi_by_author_year("Smith", 2019, journal="J Mol Biol"),
    lambda: M.find_doi("A reasonably long title", year=2019, author_names=["Smith"]),
    lambda: M.find_doi_by_title_search("A reasonably long title"),
])
def test_finders_propagate_lookup_failed(no_net, finder):
    with M.strict_lookups(), pytest.raises(M.LookupFailed):
        finder()


def test_strict_mode_is_per_thread(no_net):
    result = []

    def other():
        result.append(M._fetch_crossref_work_message("10.1/x"))

    with M.strict_lookups():
        t = threading.Thread(target=other)
        t.start()
        t.join()
        with pytest.raises(M.LookupFailed):
            M._fetch_crossref_work_message("10.1/x")
    assert result == [None]


def test_strict_mode_ends_with_the_context(no_net):
    with M.strict_lookups():
        with M.strict_lookups():
            pass
        with pytest.raises(M.LookupFailed):
            M._fetch_crossref_work_message("10.1/x")
    assert M._fetch_crossref_work_message("10.1/x") is None


def test_fetch_work_by_doi_carries_retraction_abstract_type(openalex_json):
    w = M.fetch_work_by_doi("10.1/x")
    assert w["is_retracted"] is True and w["type"] == "article"
    assert w["abstract"] == "Hello world"


def test_crossref_record_has_unknown_retraction():
    w = M._work_from_crossref_message(
        {"DOI": "10.1/x", "title": ["T"], "type": "journal-article"})
    assert w["is_retracted"] is None and w["abstract"] is None
    assert w["type"] == "journal-article"


def test_published_doi_from_message():
    msg = {"relation": {"is-preprint-of": [
        {"id-type": "doi", "id": "10.1/PUB"}]}}
    assert M.published_doi_from_message(msg) == "10.1/pub"
    assert M.published_doi_from_message({}) is None


def test_doi_registered(handle_json):
    assert M.doi_registered("10.1/known") is True
    assert M.doi_registered("10.1/unknown") is False
    with pytest.raises(M.LookupFailed):
        M.doi_registered("10.1/neterr")


def test_doi_registered_404_is_unregistered(http_404):
    assert M.doi_registered("10.1/x") is False


def test_doi_registered_odd_response_code_is_a_failure(monkeypatch):
    _patch(monkeypatch, lambda req: _Resp({"responseCode": 200}))
    with pytest.raises(M.LookupFailed):
        M.doi_registered("10.1/x")


def test_doi_registered_sends_no_mailto(capture_request):
    M.doi_registered("10.1/known")
    ua = capture_request.headers["User-agent"]
    assert ua.startswith("alexandria/") and "mailto" not in ua


def test_retracted_dois_batches_of_50(capture_urls):
    M.retracted_dois(["10.1/a%d" % i for i in range(120)])
    assert len(capture_urls) == 3


def test_retracted_dois_asks_for_200_works_per_batch_of_50(capture_urls):
    """OpenAlex can hold two works for one DOI: a page of 50 for 50 DOIs
    could drop one, and with it a retraction."""
    M.retracted_dois(["10.1/a%d" % i for i in range(50)])
    assert len(capture_urls) == 1
    assert "per-page=200" in capture_urls[0]
    assert capture_urls[0].count("10.1/a") == 50


def test_retracted_dois_empty_sends_nothing(capture_urls):
    assert M.retracted_dois([]) == set()
    assert capture_urls == []


def test_retracted_dois_returns_normalised_retracted_only(monkeypatch):
    _patch(monkeypatch, lambda req: _Resp({"results": [
        {"doi": "https://doi.org/10.1/a", "is_retracted": True},
        {"doi": "https://doi.org/10.1/b", "is_retracted": False}]}))
    assert M.retracted_dois(["https://doi.org/10.1/a", "10.1/b"]) == {"10.1/a"}


def test_retracted_dois_raises_on_failure(no_net):
    with pytest.raises(M.LookupFailed):
        M.retracted_dois(["10.1/a"])


def test_retracted_dois_returns_callers_mixed_case_spelling(monkeypatch):
    _patch(monkeypatch, lambda req: _Resp({"results": [
        {"doi": "https://doi.org/10.1107/s0907444910007493",
         "is_retracted": True}]}))
    inp = "10.1107/S0907444910007493"
    assert inp in M.retracted_dois([inp])


def test_failed_sources_lookup_is_not_cached(monkeypatch, no_net):
    monkeypatch.setattr(M, "_SOURCE_ID_CACHE", {})
    assert M._resolve_journal_source_ids("J Mol Biol") == []
    assert M._SOURCE_ID_CACHE == {}
    with M.strict_lookups(), pytest.raises(M.LookupFailed):
        M.find_doi_by_author_year("Smith", 2019, journal="J Mol Biol")
