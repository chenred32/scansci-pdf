"""Chinese public records, title ranking and links shared by search and download."""

from __future__ import annotations

import os
import re
import threading
import unicodedata
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import requests

from .cache import cache_get, cache_set
from .chinese import (
    has_cjk, is_chinese_doi, normalize_cn_text, normalize_doi_loose,
    normalize_title_for_match, parse_journal_meta,
)

DATABASES = {"cnki.net": "cnki", "wanfangdata.com.cn": "wanfang", "cqvip.com": "cqvip"}
JOURNALS = (
    "mtxb.com.cn", "hgjz.cip.com.cn", "epjournal.csee.org.cn", "rlhxxb.sxicc.ac.cn",
    "sciengine.com", "rlfd.cbpt.cnki.net", "powerengineering.org.cn",
    "castjournals.cast.org.cn", "hanspub.org",
)
_ARTICLE_ROUTES = {
    "10.13225/j.cnki.jccs.": "https://www.mtxb.com.cn/article/doi/{}",
    "10.16085/j.issn.1000-6613.": "https://hgjz.cip.com.cn/CN/{}",
    "10.13334/j.0258-8013.pcsee.": "https://epjournal.csee.org.cn/zh/article/doi/{}/",
}
_REFERENCE_LOCK = threading.Lock()


def journal_page(doi: str) -> str:
    for prefix, template in _ARTICLE_ROUTES.items():
        if doi.lower().startswith(prefix):
            return template.format(quote(doi, safe="/"))
    return ""


def public_source(url: str) -> str:
    """Only approved public domains are eligible for automatic enrichment."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or parsed.username or parsed.port not in (None, 443, 80):
            return ""
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    for domain in JOURNALS:
        if host == domain or host.endswith("." + domain):
            return "cn_journal"
    for domain, name in DATABASES.items():
        if host == domain or host.endswith("." + domain):
            return name
    return ""


def doi_from_article_url(url: str) -> str:
    """Accept DOI paths on article and PDF pages, never DOIs in arbitrary query strings."""
    if not public_source(url):
        return ""
    path = unquote(urlsplit(url).path).rstrip("/")
    match = re.search(r"/(10\.\d{4,9}/[-a-z0-9._;():]+)$", path, re.I)
    if not match:
        return ""
    return match[1].lower().removesuffix(".pdf").rstrip(".")


def _key(text: str) -> str:
    text = normalize_cn_text(text).lower()
    text = re.sub(r"char[\s_-]*(?:nitrogen|n(?![a-z]))|(?:煤焦|焦炭|焦)[\s_-]*n(?![a-z])", "焦炭氮", text)
    text = text.replace("煤焦氮", "焦炭氮").replace("煤焦中氮", "焦炭氮")
    text = text.replace("conversion", "转化").replace("precipitation", "析出").replace("氮的转化", "氮转化")
    return normalize_title_for_match(text)


def relevance(query: str, row: dict[str, Any]) -> float:
    """Use adjacent characters, not isolated frequent characters such as 化."""
    key = _key(query)
    title = _key(row.get("title") or "")
    if not key or not title:
        return 0
    if key in title:
        literal = normalize_title_for_match(query) in normalize_title_for_match(row["title"])
        return (4 if key == title else 3) + (0.25 if literal else 0)
    context = _key(row.get("abstract") or row.get("snippet") or "")
    if len(key) <= 2:
        return 1 if key in context else 0
    pairs = {key[i:i + 2] for i in range(len(key) - 1)}
    title_hits = sum(pair in title for pair in pairs)
    hits = sum(pair in title or pair in context for pair in pairs)
    if "焦炭氮" in key:
        # Chinese papers also use separated forms such as 煤焦燃烧过程中氮的转化.
        body = title + context
        if not re.search(r"焦炭|煤焦|焦氮", body) or "氮" not in body:
            return 0
        if "转化" in key and not re.search(r"转化|析出|释放|生成|迁移|氧化|还原", body):
            return 0
        if "焦炭氮" in title or ("煤焦" in title and "氮" in title):
            return 2 + title_hits / len(pairs)
        if "焦炭" in title and "氮" in title:
            return 1.8
        if not re.search(r"煤|焦|燃烧|氮|热解", title):
            return 0
    if hits * 2 < len(pairs) and key not in context:
        return 0
    return (title_hits + hits) / len(pairs)


def rank_chinese(query: str, rows: list[dict], sort: str | None = None) -> list[dict]:
    scored = [(relevance(query, row), row) for row in rows]
    scored = [(score, row) for score, row in scored if score > 0]
    field = {"publication_date": "year", "cited_by_count": "cited_by_count"}.get(sort)
    scored.sort(key=lambda pair: (int(pair[1].get(field) or 0) if field else 0, pair[0]), reverse=True)
    return [row for _, row in scored]


def search_public(query: str, domains: tuple[str, ...]) -> tuple[str, list[dict]]:
    """Supplement Scholar with indexed public titles, never authenticated database searches."""
    key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not key:
        return "missing_key", []
    sites = " OR ".join("site:" + domain for domain in domains)
    try:
        response = requests.get(
            "https://serpapi.com/search.json",
            params={"engine": "google", "q": f"{query} ({sites})", "hl": "zh-cn", "num": 10, "api_key": key},
            timeout=(4, 12), allow_redirects=False,
        )
        if response.status_code != 200:
            return f"http_{response.status_code}", []
        data = response.json()
        if not isinstance(data, dict) or data.get("error"):
            return "provider_error", []
    except (requests.RequestException, ValueError):
        return "unavailable", []
    records = []
    for item in data.get("organic_results") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("link") or "")
        source = public_source(url)
        title = normalize_cn_text(item.get("title") or "")
        title = re.sub(r"\s*[-_]\s*(?:CNKI|中国知网|维普网|万方数据).*?$", "", title, flags=re.I)
        if not source or len(title) < 6 or "..." in title or "www." in title.lower():
            continue
        if not has_cjk(title) or any(word in title for word in ("期刊列表", "期刊导航", "征稿启事")):
            continue
        row = {"title": title, "url": url, "source": source, "year": 0, "authors": [],
               "snippet": normalize_cn_text(item.get("snippet") or "")[:450],
               "doi": doi_from_article_url(url), "is_oa": None, "oa_url": "", "cited_by_count": 0}
        if relevance(query, row):
            records.append(row)
    return "ok", records


def front_doi(text: str) -> str:
    """Identify the article DOI near the start of a paper, ignoring reference lists."""
    text = unicodedata.normalize("NFKC", text[:4000]).lower()
    text = re.split(r"参考文献|references\b", text)[0]
    text = re.sub(r"(?<=[./])\s+(?=[a-z0-9])", "", text)
    # A legacy Chinese journal font maps the ISSN separator to a capital G.
    text = re.sub(r"(j\.issn\.\d{4})g(?=\d{3}[\dx]\.)", r"\1-", text)
    match = re.search(r"(?:doi\s*(?:编号)?\s*[\]:：]?\s*|doi\.org/)(10\.\d{4,9}/[-a-z0-9._;():]+)", text)
    return match[1].rstrip(".;") if match else ""


_BYLINE = re.compile(r"^([\u3400-\u9fff]{2,4})\s*\d*[*†]?\s*[,、]")


def front_title(text: str, embedded: str = "") -> str:
    """Recover a verified journal PDF's title when the TSV has only a DOI and URL."""
    embedded = normalize_cn_text(embedded)
    key = normalize_title_for_match(embedded)
    if has_cjk(embedded) and len(key) >= 6 and key in normalize_title_for_match(text[:2500]):
        return embedded
    lines = [normalize_cn_text(line) for line in text.splitlines()[:12] if line.strip()]
    for heading, byline in zip(lines, lines[1:]):
        if 6 <= len(heading) <= 100 and has_cjk(heading) and _BYLINE.match(byline):
            return heading
    return ""


def first_author(text: str, title: str) -> str:
    """Read the article's citation or the byline following its Chinese title."""
    citation = re.search(r"文章引用:\s*([\u3400-\u9fff]{2,4})\s*,", normalize_cn_text(text[:1000]))
    if citation:
        return citation[1]
    lines = [normalize_cn_text(line) for line in text.splitlines()[:16] if line.strip()]
    for heading, byline in zip(lines, lines[1:]):
        if normalize_title_for_match(heading) != normalize_title_for_match(title):
            continue
        name = _BYLINE.match(byline)
        if name:
            return name[1]
    return ""


def _pdf_meta(content: bytes, row: dict) -> dict:
    import pymupdf

    try:
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            if pdf.is_repaired or len(pdf) < 2:
                return row
            text = pdf[0].get_text()
    except (RuntimeError, ValueError, IndexError):
        return row
    title = normalize_title_for_match(row["title"])
    if len(title) < 6 or title not in normalize_title_for_match(text[:1300]):
        return row
    doi = front_doi(text)
    if doi and not row.get("doi"):
        row["doi"] = doi
    if not doi or doi == row.get("doi"):
        row.update(is_oa=True, oa_url=row["url"])
        if author := first_author(text, row["title"]):
            row["authors"] = [author]
        if year := re.search(r"\.((?:19|20)\d{2})\.", doi):
            row["year"] = int(year[1])
    return row


def read_public_meta(row: dict) -> dict:
    """Trust structured citation metadata only when the page agrees with the record."""
    url = row.get("url") or ""
    source = public_source(url)
    if not source or row.get("doi") or "/download" in urlsplit(url).path.lower():
        return row
    pdf_link = re.search(r"\.pdf$|/pdf/", urlsplit(url).path, re.I)
    if pdf_link and source != "cn_journal":
        return row
    try:
        with requests.get(url, timeout=(3, 5), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return row
            max_bytes = 8 * 1024 * 1024 if pdf_link else 768 * 1024
            content = bytearray()
            for chunk in response.iter_content(65536):
                if len(content) + len(chunk) > max_bytes:
                    return row
                content.extend(chunk)
            if pdf_link and content.startswith(b"%PDF-"):
                return _pdf_meta(bytes(content), row)
            encoding = "gb18030" if (response.encoding or "").lower() in ("gbk", "gb2312", "gb18030") else "utf-8"
            meta = parse_journal_meta(content.decode(encoding, "replace"))
    except (requests.RequestException, ValueError):
        return row
    if not meta or normalize_title_for_match(meta["title"][0]) != normalize_title_for_match(row["title"]):
        return row
    doi = normalize_doi_loose(meta.get("DOI", "")).lower()
    if row.get("doi") and doi and doi != row["doi"]:
        return row
    if re.fullmatch(r"10\.\d{4,9}/[^\s<>]+", doi):
        row["doi"] = doi
    if meta.get("published-print"):
        row["year"] = meta["published-print"]["date-parts"][0][0]
    if meta.get("container-title"):
        row["journal"] = meta["container-title"][0]
    return row


def reference_for(doi: str, config: dict) -> dict:
    if not config.get("cache_dir"):
        return {}
    record = cache_get("cn-reference:" + doi, config)
    return record if isinstance(record, dict) else {}


def remember_records(rows: list[dict], config: dict) -> None:
    """Carry public links across MCP calls. These are hints, never a PDF cache hit."""
    if not config.get("cache_dir"):
        return
    for row in rows:
        doi = row.get("doi") or ""
        if not doi or not (is_chinese_doi(doi) or has_cjk(row.get("title") or "") or row.get("journal_url")
                           or public_source(row.get("pdf_url") or "") == "cn_journal"):
            continue
        with _REFERENCE_LOCK:
            saved = reference_for(doi, config)
            for field in ("title", "journal_url", "database_url", "pdf_url"):
                value = row.get(field)
                if not value:
                    continue
                if field == "title":
                    if not saved.get("title") or has_cjk(value):
                        saved[field] = value
                elif public_source(value) and not re.search(r"[?&](?:v|token|signature|apikey|key)=", value, re.I):
                    saved[field] = value
            if row.get("authors") and isinstance(row["authors"][0], str):
                name = row["authors"][0]
                if re.fullmatch(r"[\u3400-\u9fff]{2,5}", name):
                    saved["first_author"] = name
            if saved:
                try:
                    cache_set("cn-reference:" + doi, saved, config)
                except OSError:
                    pass


def remember_queue_links(lines: list[str], config: dict) -> None:
    """Keep an exported, public journal URL usable when the next MCP process starts."""
    hints = []
    for line in lines:
        fields = line.strip().split("\t")
        if len(fields) < 3 or public_source(fields[2]) != "cn_journal":
            continue
        doi = normalize_doi_loose(fields[0])
        if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
            hints.append({"doi": doi, "pdf_url": fields[2]})
    remember_records(hints, config)


def add_links(row: dict) -> None:
    doi, url = row.get("doi") or "", row.get("url") or ""
    if doi:
        row["doi_url"] = "https://doi.org/" + quote(doi, safe="/")
    source = public_source(url)
    if source == "cn_journal":
        if re.search(r"\.pdf$|/pdf/", urlsplit(url).path, re.I):
            row["pdf_url"] = url
        else:
            row["journal_url"] = url
    elif source:
        row["database_url"] = url
    if not row.get("journal_url") and (landing := journal_page(doi)):
        row["journal_url"] = landing
    if not row.get("database_url") and "/j.cnki." in doi.lower():
        row["database_url"] = "https://link.cnki.net/doi/" + quote(doi, safe="/")
    if not doi and not row.get("url"):
        row["search_url"] = "https://scholar.google.com/scholar?q=" + quote('"' + row["title"] + '"')
