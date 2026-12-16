"""Chinese journal official-site direct PDF lane.

Many Chinese journals publish free PDFs on their own websites (Magtech,
``downloadArticleFile.do?attachType=PDF``, ``/CN/article/...`` etc.).  Their
DOIs resolve straight to the journal site — no aggregator subscription is
needed.  This source follows the DOI landing page and scrapes the PDF link.

Aggregator landings (CNKI / Wanfang / VIP / chndoi) are deliberately skipped:
those are handled by their own lanes and would only produce paywall HTML here.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from ..chinese import normalize_doi_loose, normalize_title_for_match, resolve_chinese_doi, response_text
from ..cn_literature import front_doi, journal_page, public_source, reference_for
from ..log import get_logger
from ..network import CHROME_UA, proxy_dict, request_timeout, select_proxy_for_url
from ..pdf_utils import is_pdf_file, success

log = get_logger()

_AGGREGATOR_HOSTS = (
    "cnki.net", "cnki.com.cn", "chndoi.org", "wanfangdata.com.cn",
    "cqvip.com", "ncpssd.cn", "ncpssd.org", "sciencedirect.com", "elsevier.com", "doi.org",
)

_PDF_MARKERS = (
    "attachtype=pdf", "downloadarticlefile", "/pdf/", ".pdf",
    "pdf下载", "下载pdf", "全文下载", "原文下载", "下载全文",
    "pdf全文",
)
_NEGATIVE_MARKERS = (
    "supplement", "supplementary", "figure", "fig.", "table", "cover",
    "logo", "advert", "banner", "share", "weibo", "qrcode",
)


def find_journal_pdf_links(html_text: str, base_url: str) -> list[str]:
    """Return candidate PDF URLs from a Chinese journal landing page.

    Ordered best-first: ``citation_pdf_url`` meta, explicit Magtech
    ``attachType=PDF`` links, then generic PDF links.
    """
    text = html_text or ""
    candidates: list[tuple[int, str]] = []

    for match in re.finditer(
        r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)',
        text, re.I,
    ):
        candidates.append((0, _absolute(match.group(1), base_url)))
    for match in re.finditer(
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']',
        text, re.I,
    ):
        candidates.append((0, _absolute(match.group(1), base_url)))

    soup = BeautifulSoup(text, "html.parser")
    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "mailto:", "#")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        if any(marker in label for marker in _NEGATIVE_MARKERS):
            continue
        if not any(marker in label for marker in _PDF_MARKERS):
            continue
        score = 10
        if "attachtype=pdf" in label or "downloadarticlefile" in label:
            score = 1
        elif href.lower().endswith(".pdf") or ".pdf?" in href.lower():
            score = 2
        candidates.append((score, _absolute(href, base_url)))

    seen: set[str] = set()
    ordered: list[str] = []
    for _, url in sorted(candidates, key=lambda item: item[0]):
        if url not in seen and url.startswith(("http://", "https://")):
            seen.add(url)
            ordered.append(url)
    return ordered


def _absolute(url: str, base_url: str) -> str:
    url = (url or "").strip().replace("&amp;", "&")
    if url.startswith("//"):
        return "https:" + url
    return urljoin(base_url, url)


def _is_aggregator(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == item or host.endswith("." + item) for item in _AGGREGATOR_HOSTS)


def _matches_article(path: Path, doi: str, title: str) -> bool:
    """Reject covers, supplements, and links to other papers on the same page."""
    import pymupdf

    try:
        with pymupdf.open(path) as pdf:
            if pdf.is_repaired or pdf.page_count < 2:
                return False
            text = pdf[0].get_text()
    except (RuntimeError, ValueError, IndexError):
        return False
    printed = front_doi(text)
    if printed:
        return printed.casefold() == doi.casefold()
    expected = normalize_title_for_match(title)
    return len(expected) >= 6 and expected in normalize_title_for_match(text[:1500])


def _session(config: dict[str, Any]) -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.headers.update({
        "User-Agent": CHROME_UA,
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    return session


def _download(session: requests.Session, url: str, referer: str, output_path: Path,
              config: dict[str, Any], doi: str, title: str) -> bool:
    if _is_aggregator(url):
        return False
    proxies = proxy_dict(select_proxy_for_url(url, config))
    try:
        resp = session.get(
            url,
            timeout=max(20, int(request_timeout(config)[1])),
            allow_redirects=True,
            stream=True,
            proxies=proxies,
            headers={"Referer": referer, "Accept": "application/pdf,*/*"},
        )
    except requests.RequestException:
        return False
    if resp.status_code >= 400 or _is_aggregator(resp.url) or "text/html" in resp.headers.get("Content-Type", "").lower():
        resp.close()
        return False
    tmp_path = output_path.with_suffix(output_path.suffix + ".part")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        deadline = time.monotonic() + 35
        with tmp_path.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if time.monotonic() >= deadline:
                    return False
                if chunk:
                    handle.write(chunk)
        if not is_pdf_file(tmp_path) or not _matches_article(tmp_path, doi, title):
            return False
        tmp_path.replace(output_path)
        return True
    except (OSError, requests.RequestException):
        return False
    finally:
        resp.close()
        tmp_path.unlink(missing_ok=True)


def try_cn_journal_direct(
    doi: str,
    output_path: Path,
    config: dict[str, Any],
) -> dict[str, Any] | None:
    """Download a free PDF from a Chinese journal's own website."""
    if not config.get("cn_journal_direct", True):
        return None
    value = normalize_doi_loose(doi)
    if not value:
        return None

    hints = reference_for(value, config)
    session = _session(config)
    title = hints.get("title", "")
    direct = hints.get("pdf_url") or ""
    if public_source(direct) == "cn_journal":
        if _download(session, direct, hints.get("journal_url") or direct, output_path, config, value, title):
            return _journal_success(value, output_path, direct, title)
    resolution = resolve_chinese_doi(value, config)
    title = title or resolution.title
    candidates: list[str] = []
    journal = hints.get("journal_url") or ""
    if public_source(journal) == "cn_journal":
        candidates.append(journal)
    for url in [journal_page(value), resolution.landing_url, *resolution.urls]:
        if url and url not in candidates and not _is_aggregator(url):
            candidates.append(url)

    for landing in candidates:
        # Some Chinese journals register a DOI directly at a PDF
        # (e.g. cjc.ict.ac.cn/online/onlinepaper/....pdf).
        if urlparse(landing).path.lower().endswith(".pdf"):
            if _download(session, landing, landing, output_path, config, value, title):
                return _journal_success(value, output_path, landing, title)
            continue

        proxies = proxy_dict(select_proxy_for_url(landing, config))
        try:
            resp = session.get(
                landing,
                timeout=max(20, int(request_timeout(config)[1])),
                allow_redirects=True,
                proxies=proxies,
            )
        except requests.RequestException:
            continue
        if resp.status_code >= 400 or _is_aggregator(resp.url) or "/captcha/" in resp.url:
            continue

        links = find_journal_pdf_links(response_text(resp), resp.url or landing)
        for link in links[:6]:
            if urlparse(link).hostname != urlparse(resp.url).hostname and public_source(link) != "cn_journal":
                continue
            log.info(f"   [CNJournal] trying PDF link: {link[:100]}")
            if _download(session, link, resp.url or landing, output_path, config, value, title):
                return _journal_success(value, output_path, landing, title)
            time.sleep(0.3)
    return None


def _journal_success(doi: str, output_path: Path, journal_site: str,
                     title: str) -> dict[str, Any]:
    result = success(doi, output_path, "CNJournal")
    result["journal_site"] = journal_site
    if title:
        result["title"] = title
    return result
