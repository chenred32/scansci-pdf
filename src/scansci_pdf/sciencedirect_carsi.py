"""Save and reuse a Huazhong University ScienceDirect browser session."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from .config import DATA_DIR
from .log import get_logger
from .session_store import CookieStore

HUST_CARSI_PORTAL = "https://idp.hust.edu.cn/idp/"
_SCIENCEDIRECT_HOME = "https://www.sciencedirect.com/"
_HUST_NAMES = {"华中科技大学", "huazhong university of science and technology", "hust"}
_SESSION_DOMAINS = ("sciencedirect.com", "elsevier.com")
_HUST_BANNER = re.compile(
    r"\bbrought to you by\s*:?\s*(?:huazhong university of science and technology|华中科技大学)",
    re.IGNORECASE,
)
log = get_logger()


def is_hust_sciencedirect(publisher: str, config: dict[str, Any]) -> bool:
    school = str(config.get("carsi_idp_name") or "").strip().casefold()
    return publisher == "sciencedirect" and school in _HUST_NAMES


def _belongs_to_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def _publisher_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        cookie for cookie in cookies
        if isinstance(cookie.get("name"), str) and isinstance(cookie.get("value"), str)
        and any(
            _belongs_to_domain(str(cookie.get("domain") or "").lstrip(".").lower(), domain)
            for domain in _SESSION_DOMAINS
        )
    ]


def _store(config: dict[str, Any]) -> CookieStore:
    cache_dir = Path(config.get("cache_dir") or DATA_DIR / "cache")
    return CookieStore(cache_dir / "carsi_cookies" / "sciencedirect.json")


def load_session_cookies(config: dict[str, Any]) -> list[dict[str, Any]]:
    return _publisher_cookies(_store(config).load())


def save_session_cookies(context: Any, config: dict[str, Any]) -> int:
    cookies = _publisher_cookies(context.cookies())
    if not cookies:
        return 0
    # CookieStore also filters expired cookies. Keep a previous session if all
    # cookies from the new snapshot expired while the browser was open.
    return len(_store(config).save(cookies, preserve_if_empty=True))


def _is_sciencedirect_page(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and _belongs_to_domain(parsed.hostname or "", "sciencedirect.com")


def has_hust_access(page: Any) -> bool:
    if not _is_sciencedirect_page(page.url):
        return False
    try:
        text = page.locator("body").inner_text(timeout=2_000)
    except Exception:
        return False
    return bool(_HUST_BANNER.search(re.sub(r"\s+", " ", text)))


def open_hust_context(config: dict[str, Any]) -> Any:
    """Use ScanSci-PDF's existing publisher profile for login and downloads."""
    from .browser_engine import get_persistent_context
    from .publisher_batch import _resolve_profile_dir

    return get_persistent_context(_resolve_profile_dir(config), {**config, "browser_headless": False})


def _open_home_with_hust_access(page: Any) -> bool:
    page.goto(_SCIENCEDIRECT_HOME, wait_until="domcontentloaded", timeout=20_000)
    for _ in range(5):
        if has_hust_access(page):
            return True
        page.wait_for_timeout(1_000)
    return False


def _click_article_pdf(page: Any) -> bytes | None:
    """Capture the publisher's View PDF action, including a new tab or download."""
    link = page.get_by_role("link", name=re.compile(r"^(?:view|download) pdf$", re.IGNORECASE)).first
    if not link.is_visible():
        return None

    context = page.context
    downloads: list[Any] = []
    responses: list[Any] = []
    tabs = [page]
    on_download = downloads.append

    def watch_tab(tab: Any) -> None:
        tabs.append(tab)
        tab.on("download", on_download)

    def watch_response(response: Any) -> None:
        if response.status == 200 and "application/pdf" in response.headers.get("content-type", "").lower():
            responses.append(response)

    page.on("download", on_download)
    context.on("page", watch_tab)
    context.on("response", watch_response)
    try:
        link.click(timeout=5_000)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if downloads:
                return Path(downloads[0].path()).read_bytes()
            if responses:
                try:
                    content = responses.pop(0).body()
                except Exception:
                    # Attachment responses may be owned by the download event.
                    continue
                if content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:]:
                    return content
            page.wait_for_timeout(250)
    except Exception as exc:
        log.debug("[CARSI] Could not capture the PDF link action (%s).", type(exc).__name__)
    finally:
        context.remove_listener("response", watch_response)
        context.remove_listener("page", watch_tab)
        for tab in tabs:
            tab.remove_listener("download", on_download)
    return None


def capture_article_pdf(
    page: Any, doi: str, config: dict[str, Any], *, article_url: str = "",
) -> bytes | None:
    """Read and identify the publisher's full article in this browser context."""
    import pymupdf

    from .publisher_batch import DownloadResult, PaperRecord, PublisherBatchDownloader
    from .publisher_pdf_router import extract_elsevier_pii
    from .publisher_profiles import ELSEVIER_PROFILE

    def article_landing(pii: str) -> str:
        return f"{_SCIENCEDIRECT_HOME}science/article/pii/{pii}"

    candidate_pii = extract_elsevier_pii(article_url)
    doi_url = f"https://doi.org/{quote(doi, safe='/')}"
    target = article_landing(candidate_pii) if candidate_pii else doi_url
    try:
        response = page.goto(target, wait_until="domcontentloaded", timeout=25_000)
    except Exception as exc:
        if not re.search(r"net::ERR_ABORTED|interrupted by another navigation", str(exc), re.IGNORECASE):
            raise
        page.wait_for_load_state("domcontentloaded", timeout=10_000)
        response = None
    article_url = page.url
    if not _is_sciencedirect_page(article_url) and urlparse(article_url).hostname == "linkinghub.elsevier.com":
        # Linking Hub may return an HTML interstitial instead of redirecting.
        candidate_pii = extract_elsevier_pii(article_url)
        if candidate_pii:
            response = page.goto(article_landing(candidate_pii), wait_until="domcontentloaded", timeout=30_000)
            article_url = page.url
    if not _is_sciencedirect_page(article_url):
        log.info("[CARSI] Could not open the ScienceDirect article (host %s, HTTP %s).",
                 urlparse(article_url).hostname, getattr(response, "status", None))
        return None
    if response is not None and not response.ok:
        challenge = response.headers.get("cf-mitigated") == "challenge"
        if challenge:
            log.info("[CARSI] 请在打开的 ScienceDirect 窗口完成网站验证，程序会等待文章页加载。")
        try:
            # Let the browser finish any publisher-side navigation before
            # treating the initial response as an article-access failure.
            page.locator('meta[name="citation_doi"]').wait_for(
                state="attached", timeout=120_000 if challenge else 8_000,
            )
        except Exception:
            log.info("[CARSI] ScienceDirect article access returned HTTP %s.", response.status)
            return None

    title = page.title()
    result = DownloadResult(doi=doi, status="pending", article_url=article_url, title=title)
    downloader = PublisherBatchDownloader(config, profile=ELSEVIER_PROFILE, pdf_timeout_sec=15)
    content = _click_article_pdf(page)
    if content is None:
        content, _, _ = downloader._capture_pdf(page, doi, result)
    if not content or not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]:
        log.info("[CARSI] ScienceDirect did not return a complete PDF for the article.")
        return None
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        if pdf.page_count < 2 or pdf.is_repaired:
            log.info("[CARSI] ScienceDirect returned a preview or damaged PDF.")
            return None
        text = "\n".join(pdf[n].get_text() for n in range(min(2, pdf.page_count)))
    if not downloader._text_matches_record(text, PaperRecord(doi), fallback_title=title):
        log.info("[CARSI] PDF did not match the requested article.")
        return None
    return content


def download_with_saved_session(
    doi: str, output_path: Path, config: dict[str, Any], *, article_url: str = "",
) -> dict[str, Any] | None:
    """Restore the authorized publisher session in the app's browser profile."""
    from .pdf_utils import success

    cookies = load_session_cookies(config)
    if not cookies:
        log.info("[CARSI] ScienceDirect session missing or its cookies expired. Run CARSI login first.")
        return None

    # In Playwright, omitting expires means a session cookie. Passing 0 would
    # expire it immediately. Keep the browser's other cookie attributes.
    browser_cookies = [{k: v for k, v in cookie.items() if k != "expires" or v > 0} for cookie in cookies]
    context = None
    try:
        context = open_hust_context(config)
        page = context.new_page()
        if not _open_home_with_hust_access(page):
            context.add_cookies(browser_cookies)
            if not _open_home_with_hust_access(page):
                log.info("[CARSI] ScienceDirect did not recognize HUST after session restore.")
                return None
        # Let the homepage finish loading the publisher's session and links.
        page.wait_for_timeout(5_000)
        log.info("[CARSI] ScienceDirect recognized HUST after session restore.")
        content = capture_article_pdf(page, doi, config, article_url=article_url)
        if content is None:
            log.info("[CARSI] Saved ScienceDirect session did not yield the requested full PDF.")
            return None
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(content)
        try:
            save_session_cookies(context, config)
        except OSError:
            log.info("[CARSI] The PDF was saved, but the cookie cache could not be refreshed.")
        return {**success(doi, output_path, "CARSI-Browser"), "session_reused": True}
    except Exception as exc:
        error_code = re.search(r"net::ERR_[A-Z_]+", str(exc))
        log.info("[CARSI] ScienceDirect session reuse failed (%s).",
                 error_code.group() if error_code else type(exc).__name__)
        return None
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                log.debug("[CARSI] ScienceDirect browser already closed.")
