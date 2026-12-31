"""LibGen source with multi-mirror failover."""

from __future__ import annotations

import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ..network import polite_delay
from ..pdf_utils import download_pdf, fail
from .mirrors import race_mirrors

_HTTP_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="libgen-http")

LIBGEN_MIRRORS = [
    "https://libgen.li",
    "https://libgen.bz",
    "https://libgen.gs",
    "https://libgen.rs",
    "https://libgen.st",
]


def try_libgen(doi: str, output_path: Path, config: dict[str, Any], use_tor: bool = False) -> dict[str, Any] | None:
    if not config.get("scihub_enabled", True) or config.get("download_strategy") == "legal_only":
        return None
    q = urllib.parse.quote(doi, safe="")
    if config.get("download_strategy") == "oa_grey":
        def attempt(mirror: str, path: Path, notes: list[str]) -> dict[str, Any] | None:
            return _try_libgen_mirror(doi, q, mirror, path, config, use_tor, notes)

        http_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="libgen-http")
        try:
            result, reason = race_mirrors(
                LIBGEN_MIRRORS, output_path, config, http_pool, 2,
                config.get("_mirror_deadline", time.monotonic() + 43), attempt,
            )
        finally:
            http_pool.shutdown(wait=False, cancel_futures=True)
        return result or fail(doi, "LibGen: " + reason, error_type="libgen_failed")
    for mirror in LIBGEN_MIRRORS:
        result = _try_libgen_mirror(doi, q, mirror, output_path, config, use_tor=use_tor)
        if result:
            return result
    return None


def _try_libgen_mirror(
    doi: str, q: str, mirror: str, output_path: Path, config: dict[str, Any], use_tor: bool = False,
    notes: list[str] | None = None,
) -> dict[str, Any] | None:
    url = f"{mirror}/ads.php?doi={q}"
    # Slow-CDN lane: floor the timeouts (users run 3/7s for source racing —
    # the booksdl CDN drips and 503s) and allow a longer stream deadline.
    config = {
        **config,
        "connect_timeout": max(int(config.get("connect_timeout", 3)), 10),
        "read_timeout": max(int(config.get("read_timeout", 7)), 30),
        "download_deadline_seconds": max(int(config.get("download_deadline_seconds", 60)), 180),
    }
    # The li/bz frontends serve EMPTY 200 responses (Content-Length: 0) to
    # cookieless one-shot requests — the flow then finds no get.php link and
    # silently misses. Warm a session on the homepage first and hit ads.php
    # with its cookies + Referer; the page then renders normally
    # (field-verified 2026-09: li via proxy, bz also direct).
    session = None
    try:
        import requests

        from ..network import USER_AGENT

        session = requests.Session()
        session.trust_env = False
        session.headers.update({"User-Agent": USER_AGENT})
        proxy = str(config.get("network_proxy", "") or "")
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}
        try:
            session.get(f"{mirror}/", timeout=(3, 4) if notes is not None else (10, 15))
        except Exception:
            pass  # warm-up is best effort — ads.php sometimes works bare
        if config.get("_mirror_stop") and config["_mirror_stop"].is_set():
            return None
        resp = session.get(url, headers={"Referer": f"{mirror}/"},
                           timeout=(4, 6) if notes is not None else (10, 25))

        if notes is not None and resp.status_code >= 400:
            notes.append(f"http_{resp.status_code}")
            return None

        # Fallback to browser on Cloudflare/403
        if resp.status_code in (403, 503):
            if config.get("download_strategy") == "oa_grey":
                return None
            from ..browser_engine import solve_url, is_available
            if is_available(config):
                result = solve_url(url, config)
                if result:
                    solution = result.get("solution", {})
                    if solution.get("status", 0) < 400:
                        html = solution.get("response", "")
                    else:
                        return None
                else:
                    return None
            else:
                return None
        else:
            if resp.status_code >= 400:
                return None
            html = resp.text
        # booksdl CDN rotates nodes and 503s most requests (field 2026-09:
        # ~1-in-4 serves the PDF) — retry the same link a few times.
        for match in re.finditer(r'''href=["']([^"']*get\.php[^"']+)["']''', html, re.I):
            dl_path = match.group(1)
            dl_url = urllib.parse.urljoin(url, dl_path)
            result = None
            # During the timed multi-mirror race give other hosts a chance
            # before spending the whole budget on retries at one CDN.
            for attempt in range(1 if notes is not None else 4):
                polite_delay(config)
                result = download_pdf(dl_url, output_path, config, "LibGen",
                                      require_pdf_like_url=False, use_tor=use_tor)
                if result:
                    break
                if notes is None:
                    time.sleep(2 + 2 * attempt)
            if result:
                result["doi"] = doi
                result["identifier"] = doi
                return result
        for match in re.finditer(r'''href=["']([^"']*\.pdf[^"']*)["']''', html, re.I):
            dl_path = match.group(1)
            if "get.php" in dl_path or dl_path.endswith(".pdf"):
                dl_url = urllib.parse.urljoin(url, dl_path)
                polite_delay(config)
                result = download_pdf(dl_url, output_path, config, "LibGen", require_pdf_like_url=False, use_tor=use_tor)
                if result:
                    result["doi"] = doi
                    result["identifier"] = doi
                    return result
        if notes is not None:
            notes.append("no_pdf" if html else "empty_response")
    except Exception as exc:
        if notes is not None:
            notes.append(f"network({type(exc).__name__})")
    finally:
        if hasattr(session, "close"):
            session.close()
    return None
