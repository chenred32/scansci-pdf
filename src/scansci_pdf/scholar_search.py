"""Search OpenAlex and Crossref, then supplement with Google Scholar via SerpApi."""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest
from typing import Any
from urllib.parse import urlsplit

import requests

from .chinese import has_cjk, normalize_title_for_match
from . import cn_literature as cn
from .config import load_config
from .identifiers import normalize_doi
from .search import _merge_search_results, _search_crossref, _search_ncpssd, _search_openalex

_DOI_PATTERN = re.compile(r"10\.\d{4,9}/[^\s<>]+", re.IGNORECASE)


def _doi(value: str) -> str:
    value = value.strip()
    if value.lower().startswith(("https://", "http://")):
        try:
            url = urlsplit(value)
        except ValueError:
            return ""
        if url.hostname not in ("doi.org", "dx.doi.org"):
            return ""
        value = url.path.lstrip("/")
    value = normalize_doi(value).lower()
    return value if _DOI_PATTERN.fullmatch(value) else ""


def _google_scholar(
    query: str, limit: int, year_from: int | None, year_to: int | None,
) -> tuple[str, list[dict[str, Any]]]:
    key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not key:
        return "missing_key", []
    params: dict[str, Any] = {"engine": "google_scholar", "q": query, "num": limit, "api_key": key}
    if year_from:
        params["as_ylo"] = year_from
    if year_to:
        params["as_yhi"] = year_to
    try:
        response = requests.get("https://serpapi.com/search.json", params=params, timeout=(5, 20), allow_redirects=False)
        if response.status_code != 200:
            return f"http_{response.status_code}", []
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("error"):
            return "provider_error", []
    except (requests.RequestException, ValueError):
        # Exception messages from the HTTP client can contain the API key.
        return "unavailable", []

    rows = []
    for hit in payload.get("organic_results") or []:
        if not isinstance(hit, dict) or not hit.get("title"):
            continue
        link = str(hit.get("link") or "")
        publication = hit.get("publication_info") or {}
        years = re.findall(r"\b(?:19|20)\d{2}\b", str(publication.get("summary") or ""))
        cited = (hit.get("inline_links") or {}).get("cited_by") or {}
        rows.append({
            "title": str(hit["title"]), "doi": _doi(str(hit.get("doi") or "")) or _doi(link) or cn.doi_from_article_url(link),
            "url": link, "year": int(years[-1]) if years else 0,
            "authors": [author["name"] for author in publication.get("authors") or []
                        if isinstance(author, dict) and author.get("name")],
            "cited_by_count": cited["total"] if isinstance(cited.get("total"), int) else 0, "abstract": "",
            "is_oa": False, "oa_url": "", "source": "google_scholar",
        })
    return "ok", rows


def _match_title(row: dict[str, Any], candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    title = normalize_title_for_match(row["title"])
    if not title:
        return None
    matches = {}
    for candidate in candidates:
        doi = _doi(str(candidate.get("doi") or ""))
        if not doi or normalize_title_for_match(candidate.get("title") or "") != title:
            continue
        if row.get("year") and candidate.get("year") and abs(int(row["year"]) - int(candidate["year"])) > 1:
            continue
        matches[doi] = candidate
    return next(iter(matches.values())) if len(matches) == 1 else None


def resolve_chinese_title(row: dict) -> dict | None:
    """An exact, unambiguous title match is required for Chinese DOI completion."""
    title = row["title"].strip()
    if len(normalize_title_for_match(title)) < 6:
        return None
    candidates = _search_crossref(title, 5, title_only=True)
    candidates += _search_openalex(title, 5)
    return _match_title(row, candidates)


def _chinese_supplement(
    query: str, limit: int, year_from: int | None, year_to: int | None,
    sort: str | None, primary_rows: list[dict], statuses: dict,
) -> dict[str, Any]:
    config = load_config()
    scholar_limit = max(1, min(20, int(config.get("google_scholar_limit") or 5)))
    with ThreadPoolExecutor(max_workers=6) as pool:
        ncpssd = pool.submit(_search_ncpssd, query, limit, year_from, year_to)
        databases = pool.submit(cn.search_public, query, tuple(cn.DATABASES))
        journals = pool.submit(cn.search_public, query, cn.JOURNALS)
        status, scholar = _google_scholar(query, scholar_limit, year_from, year_to)
        db_status, db_rows = databases.result()
        journal_status, journal_rows = journals.result()
        local = ncpssd.result()
        counts = {"ncpssd": len(local), "google_scholar": len(scholar), "public_databases": len(db_rows),
                  "journal_sites": len(journal_rows)}
        statuses.update(public_databases={"status": db_status}, journal_sites={"status": journal_status})
        public = cn.rank_chinese(query, db_rows + journal_rows)
        # A bilingual article may be indexed under its English title only.
        # Join on its exact registered journal URL instead of translating the title.
        articles = {row["url"]: row for row in public if not row["doi"] and row["source"] == "cn_journal"}
        if articles:
            from .citation import fetch_metadata

            lookups = {
                pool.submit(fetch_metadata, row["doi"], config): row
                for row in primary_rows[:25] if not has_cjk(row.get("title") or "") and cn.relevance(query, row)
            }
            for future, row in lookups.items():
                metadata = future.result() or {}
                landing = (metadata.get("resource") or {}).get("primary", {}).get("URL")
                if landing in articles and _doi(metadata.get("DOI") or "") == row["doi"]:
                    articles[landing]["doi"] = row["doi"]
                    row["title"] = articles[landing]["title"]
                    row["journal_url"] = landing
        # Only read a bounded number of relevant, public citation pages or PDFs.
        jobs = [pool.submit(cn.read_public_meta, row) for row in public[:6]]
        for job in jobs:
            job.result()
        candidates = primary_rows + local + public + scholar
        for row in candidates:
            row["doi"] = _doi(str(row.get("doi") or "")) or cn.doi_from_article_url(row.get("url") or "")
            cn.add_links(row)
        known = [row for row in candidates if row["doi"]]
        pending = []
        for row in scholar + local + public:
            if row["doi"]:
                continue
            if match := _match_title(row, known):
                row["doi"] = match["doi"]
            elif len(pending) < 6 and has_cjk(row["title"]):
                pending.append((row, pool.submit(resolve_chinese_title, row)))
        for row, future in pending:
            if match := future.result():
                row.update(doi=_doi(match["doi"]), year=row.get("year") or match.get("year"),
                           source=row["source"] + "+" + match.get("source", "metadata"))

    def in_range(row):
        year = int(row.get("year") or 0)
        return (not year_from or year >= year_from) and (not year_to or 0 < year <= year_to)

    eligible = [row for row in candidates if in_range(row)]
    for row in eligible:
        cn.add_links(row)
    ranked = cn.rank_chinese(query, eligible, sort)
    verified = [row for row in ranked if row["doi"]]
    merged = _merge_search_results(verified, [])
    unresolved = _merge_search_results([row for row in ranked if not row["doi"]], [])
    cn.remember_records(merged[:limit], config)
    return {
        "results": merged[:limit], "source_counts": counts, "source_status": statuses,
        "google_scholar_status": status, "scholar_dois_resolved": sum(bool(row["doi"]) for row in scholar),
        "duplicates_merged": len(verified) - len(merged), "unique_dois": len(merged),
        "unresolved_scholar": [row for row in scholar if not row["doi"] and in_range(row)],
        "unresolved_chinese": unresolved[:limit], "filtered_out": len(eligible) - len(ranked),
    }


def search_with_google_scholar(
    query: str, limit: int = 10, year_from: int | None = None, year_to: int | None = None, sort: str | None = None,
) -> dict[str, Any]:
    """Keep a single record per confirmed DOI and report unresolved Scholar hits separately."""
    limit = max(1, min(limit, 50))
    openalex_status: dict[str, Any] = {}
    crossref_status: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        alex = pool.submit(_search_openalex, query, limit, year_from, year_to, sort, diagnostics=openalex_status)
        crossref = pool.submit(_search_crossref, query, limit, year_from, year_to, diagnostics=crossref_status)
        openalex_rows, crossref_rows = alex.result(), crossref.result()
        primary_rows = []
        for pair in zip_longest(openalex_rows, crossref_rows):
            for row in pair:
                if row and (doi := _doi(str(row.get("doi") or ""))):
                    primary_rows.append({**row, "doi": doi})
        if has_cjk(query):
            report = _chinese_supplement(query, limit, year_from, year_to, sort, primary_rows,
                                         {"openalex": openalex_status, "crossref": crossref_status})
            report["source_counts"].update(openalex=len(openalex_rows), crossref=len(crossref_rows))
            return report
        primary = _merge_search_results(primary_rows, [])
        primary_dois = {row["doi"] for row in primary}

        scholar_limit = max(1, min(20, int(load_config().get("google_scholar_limit") or 5)))
        status, scholar_rows = _google_scholar(query, scholar_limit, year_from, year_to)
        unresolved = []
        resolved = []
        pending = []
        for row in scholar_rows:
            if row["doi"]:
                resolved.append(row)
            elif match := _match_title(row, primary):
                resolved.append({**row, "doi": _doi(match["doi"])})
            else:
                future = pool.submit(_search_crossref, row["title"], 5, title_only=True)
                pending.append((row, future))
        for row, future in pending:
            if match := _match_title(row, future.result()):
                resolved.append({**match, "doi": _doi(match["doi"]), "source": "crossref+google_scholar"})
            else:
                unresolved.append({"title": row["title"], "url": row.get("url", ""), "year": row["year"]})

    merged = _merge_search_results(primary, resolved)
    primary = [row for row in merged if row["doi"] in primary_dois]
    extra = [row for row in merged if row["doi"] not in primary_dois]
    # Leave room for useful new Scholar hits while retaining the primary ranking.
    extra_slots = min(limit // 3, len(extra)) if primary else limit
    if sort in ("cited_by_count", "publication_date"):
        field = "year" if sort == "publication_date" else sort
        primary.sort(key=lambda row: int(row.get(field) or 0), reverse=True)
        extra.sort(key=lambda row: int(row.get(field) or 0), reverse=True)
    results = (primary[:limit - extra_slots] + extra)[:limit]
    if sort in ("cited_by_count", "publication_date"):
        results.sort(key=lambda row: int(row.get(field) or 0), reverse=True)
    return {
        "results": results,
        "source_counts": {"openalex": len(openalex_rows), "crossref": len(crossref_rows), "google_scholar": len(scholar_rows)},
        "source_status": {"openalex": openalex_status, "crossref": crossref_status},
        "google_scholar_status": status,
        "scholar_dois_resolved": len(resolved),
        "duplicates_merged": len(primary_rows) + len(resolved) - len(merged),
        "unique_dois": len(merged),
        "unresolved_scholar": unresolved,
    }
