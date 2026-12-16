import json
from unittest.mock import Mock

from scansci_pdf import scholar_search, search, server


def paper(doi, title, source, *, year=2018, oa=False):
    return {"doi": doi, "title": title, "source": source, "year": year, "is_oa": oa,
            "oa_url": "https://repository.example.org/article.pdf" if oa else ""}


def test_primary_dois_are_normalized_and_scholar_adds_only_verified_dois(monkeypatch):
    target = "10.1234/char-a"
    extra = "10.1234/char-b"
    same_title = "10.1234/other-version"
    primary = [paper("https://doi.org/10.1234/CHAR-A", "Char nitrogen conversion", "openalex", oa=True)]
    crossref = [paper("doi:10.1234/char-a", "Char nitrogen conversion", "crossref"),
                paper(same_title, "Char nitrogen conversion", "crossref", year=2022)]
    scholar = [paper("", "Char nitrogen conversion", "google_scholar"),
               paper("", "Oxidation of char nitrogen", "google_scholar"),
               paper("", "A title without a confirmed DOI", "google_scholar")]
    calls = []

    def crossref_search(text, *args, title_only=False, **kwargs):
        if not title_only:
            return crossref
        calls.append(text)
        return [paper(extra, text, "crossref")] if text == "Oxidation of char nitrogen" else []

    monkeypatch.setattr(scholar_search, "_search_openalex", lambda *args, **kwargs: primary)
    monkeypatch.setattr(scholar_search, "_search_crossref", crossref_search)
    monkeypatch.setattr(scholar_search, "_google_scholar", lambda *args: ("ok", scholar))
    monkeypatch.setattr(scholar_search, "load_config", lambda: {"google_scholar_limit": 5})

    result = scholar_search.search_with_google_scholar("char nitrogen", limit=6)

    rows = {row["doi"]: row for row in result["results"]}
    assert set(rows) == {target, extra, same_title}
    assert rows[target]["source"] == "openalex+crossref+google_scholar"
    assert rows[target]["is_oa"] and rows[target]["oa_url"].endswith(".pdf")
    assert rows[extra]["source"] == "crossref+google_scholar"
    assert result["duplicates_merged"] == 2
    assert result["scholar_dois_resolved"] == 2
    assert result["unresolved_scholar"][0]["title"] == "A title without a confirmed DOI"
    assert set(calls) == {"Oxidation of char nitrogen", "A title without a confirmed DOI"}


def test_ambiguous_scholar_title_does_not_choose_a_doi():
    hit = paper("", "One identical title", "google_scholar")
    candidates = [paper("10.1234/a", hit["title"], "crossref"), paper("10.1234/b", hit["title"], "crossref")]
    assert scholar_search._match_title(hit, candidates) is None


def test_scholar_uses_existing_environment_key_and_returns_safe_status(monkeypatch):
    get = Mock(return_value=Mock(status_code=429))
    monkeypatch.setattr(scholar_search.requests, "get", get)
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    assert scholar_search._google_scholar("char", 5, None, None) == ("missing_key", [])
    get.assert_not_called()

    monkeypatch.setenv("SERPAPI_API_KEY", "fixture-key")
    assert scholar_search._google_scholar("char", 5, 2014, 2020) == ("http_429", [])
    assert get.call_args.kwargs["params"] == {
        "api_key": "fixture-key", "engine": "google_scholar", "num": 5, "q": "char", "as_ylo": 2014, "as_yhi": 2020,
    }


def test_crossref_pdf_link_does_not_establish_oa(monkeypatch):
    item = {"DOI": "10.1234/subscription", "title": ["Subscriber access"],
            "published": {"date-parts": [[2018]]},
            "link": [{"URL": "https://publisher.example.org/article.pdf", "content-type": "application/pdf"}]}
    get = Mock(return_value=Mock(status_code=200, json=Mock(return_value={"message": {"items": [item]}})))
    monkeypatch.setattr(search, "_plain_session", lambda: Mock(get=get))
    record = search._search_crossref("Subscriber access", title_only=True)[0]
    assert record["source"] == "crossref" and record["year"] == 2018
    assert not record["is_oa"] and not record["oa_url"]
    assert get.call_args.kwargs["params"]["query.title"] == "Subscriber access"


def test_openalex_reports_quota_failure_without_returning_false_hits(monkeypatch):
    response = Mock(status_code=429, headers={"Retry-After": "3600"}, json=Mock(return_value={"reason": "daily_budget"}))
    monkeypatch.setattr(search, "_plain_session", lambda: Mock(get=Mock(return_value=response)))
    monkeypatch.setattr(search, "load_config", lambda: {})
    status = {}
    assert search._search_openalex("char", diagnostics=status) == []
    assert status == {"status": "http_429", "reason": "daily_budget", "retry_after_seconds": 3600}


def test_mcp_keyword_search_dispatches_to_the_supplement_workflow(monkeypatch):
    remote = Mock(return_value={"results": [], "google_scholar_status": "ok"})
    monkeypatch.setattr(scholar_search, "search_with_google_scholar", remote)
    result = json.loads(server.scansci_pdf_search("char nitrogen", limit=8, google_scholar=True))
    assert result["google_scholar_status"] == "ok"
    remote.assert_called_once_with("char nitrogen", 8, None, None, None)
