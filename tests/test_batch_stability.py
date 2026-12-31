"""Offline regression tests for batch rate-limiting, mirror health, and stability."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fitz
import pytest
import requests

from scansci_pdf import config, domain_db, identifiers, network, pdf_utils, sources
from scansci_pdf.sources import mirrors, scihub


def _make_pdf_bytes(pages: int = 2, min_size: int = 60_000) -> bytes:
    doc = fitz.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"Page {i + 1}")
    if min_size and len(doc.tobytes()) < min_size:
        blob = os.urandom(min_size)
        xref = doc.get_new_xref()
        doc.update_object(xref, f"<< /Type /EmbeddedFile /Length {len(blob)} >>")
        doc.update_stream(xref, blob, compress=False)
    return doc.tobytes()


def test_http_only_scihub_avoids_global_race_pool_starvation(tmp_path: Path, monkeypatch):
    """6 concurrent oa_grey try_scihub calls must not queue behind the 3-thread browser pool."""
    scihub._shutdown_scihub_pool()
    monkeypatch.setattr(scihub, "_is_browser_available", lambda cfg: False)
    monkeypatch.setattr(scihub, "_race_pool", lambda cfg: pytest.fail("browser pool must not be used"))

    pdf_bytes = _make_pdf_bytes(pages=2, min_size=60_000)

    def fake_attempt(doi, domain, path, cfg, use_tor, notes):
        time.sleep(0.25)
        path.write_bytes(pdf_bytes)
        return {"success": True, "file": str(path), "source": f"Sci-Hub({domain})"}

    monkeypatch.setattr(scihub, "try_scihub_domain", fake_attempt)
    cfg = dict(
        config.DEFAULT_CONFIG,
        download_strategy="oa_grey",
        cache_dir=str(tmp_path / "cache"),
        scihub_domains=["https://m0.example"],
        scihub_browser_workers=3,
        use_tor_for_scihub=False,
    )

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(
                lambda i: scihub.try_scihub(f"10.1000/p{i}", tmp_path / f"p{i}.pdf", cfg),
                range(6),
            )
        )
    elapsed = time.monotonic() - t0

    assert all(r and r.get("success") for r in results)
    assert elapsed < 1.2, f"HTTP-only calls serialized: took {elapsed:.2f}s"
    assert scihub._RACE_POOL is None


def test_mirror_and_cdn_host_concurrency_caps():
    assert network._get_host_concurrency("sci-hub.vg", {}) == 2
    assert network._get_host_concurrency("www.sci-hub.ren", {}) == 2
    assert network._get_host_concurrency("WWW.SCI-HUB.REN:443", {}) == 2
    assert network._get_host_concurrency("sci.bban.top", {}) == 2
    assert network._get_host_concurrency("libgen.li", {}) == 2
    assert network._get_host_concurrency("mirror.libgen.example", {}) == 2
    assert network._get_host_concurrency("sci-hub.vg", {"host_concurrency": {"sci-hub.vg": 1}}) == 1


def test_download_pdf_cookie_path_acquires_and_releases_host_lease(tmp_path: Path, monkeypatch):
    events: list[str] = []

    class _FakeSession:
        def get(self, url, **kwargs):
            events.append("get")
            raise RuntimeError("boom")

    monkeypatch.setattr(network, "domain_rate_limit", lambda url: events.append("rate_limit"))
    monkeypatch.setattr(network, "host_concurrency_acquire", lambda url, cfg: events.append("acquire") or object())
    monkeypatch.setattr(network, "host_concurrency_release", lambda url, cfg, lease: events.append("release"))
    monkeypatch.setattr(network, "thread_session", lambda *a, **kw: _FakeSession())

    result = pdf_utils.download_pdf(
        "https://sci.bban.top/pdf/10.1000/x.pdf",
        tmp_path / "out.pdf",
        {},
        "Sci-Hub",
        require_pdf_like_url=False,
        cookies={"sid": "1"},
    )
    assert result is None
    assert events == ["rate_limit", "acquire", "get", "release"]


def test_content_misses_do_not_blacklist_healthy_mirror(tmp_path: Path, monkeypatch):
    mirror = "https://sci-hub.vg"
    cfg = dict(
        config.DEFAULT_CONFIG,
        download_strategy="oa_grey",
        cache_dir=str(tmp_path / "cache"),
        scihub_domains=[mirror],
        scihub_browser_workers=1,
        use_tor_for_scihub=False,
    )
    monkeypatch.setattr(scihub, "_is_browser_available", lambda c: False)
    pdf_bytes = _make_pdf_bytes(pages=2, min_size=60_000)

    def attempt(doi, domain, path, c, use_tor, notes):
        if doi.endswith("/miss404"):
            notes.append("http_404")
            return None
        if doi.endswith("/notinlib"):
            notes.append("not_in_library")
            return None
        path.write_bytes(pdf_bytes)
        return {"success": True, "file": str(path), "source": f"Sci-Hub({domain})"}

    monkeypatch.setattr(scihub, "try_scihub_domain", attempt)

    for i in range(6):
        r1 = scihub.try_scihub(f"10.1000/{i}/miss404", tmp_path / f"m{i}.pdf", cfg)
        r2 = scihub.try_scihub(f"10.1000/{i}/notinlib", tmp_path / f"n{i}.pdf", cfg)
        assert not r1["success"] and not r2["success"]

    stats = domain_db.load_stats(cfg)
    assert stats.get(mirror, {}).get("fail_streak", 0) == 0

    ok = scihub.try_scihub("10.1000/ok", tmp_path / "ok.pdf", cfg)
    assert ok["success"] and ok["source"] == f"Sci-Hub({mirror})"


def test_try_scihub_domain_reports_not_in_library_for_article_not_found(tmp_path: Path, monkeypatch):
    resp = requests.Response()
    resp.url = "https://sci-hub.vg/10.1000/missing"
    resp.status_code = 200
    resp._content_consumed = True
    resp._content = b"<html><body><p>Unfortunately, article not found.</p></body></html>"
    monkeypatch.setattr(scihub, "fetch", lambda *a, **kw: resp)

    notes: list[str] = []
    result = scihub.try_scihub_domain(
        "10.1000/missing",
        "https://sci-hub.vg",
        tmp_path / "out.pdf",
        {"download_strategy": "oa_grey", "scihub_browser_first": False},
        fail_notes=notes,
    )
    assert result is None
    assert notes == ["not_in_library"]


def test_preview_pdf_rejection_reports_pages_and_size(tmp_path: Path):
    preview_bytes = _make_pdf_bytes(pages=1, min_size=60_000)
    recorded: list[tuple[str, bool]] = []

    def attempt(mirror, path, notes):
        path.write_bytes(preview_bytes)
        return {"success": True, "file": str(path), "source": f"Sci-Hub({mirror})"}

    with ThreadPoolExecutor(max_workers=1) as pool:
        result, reason = mirrors.race_mirrors(
            ["https://sci-hub.vg"],
            tmp_path / "out.pdf",
            {},
            pool,
            1,
            time.monotonic() + 5,
            attempt,
            record=lambda m, ok: recorded.append((m, ok)),
        )

    assert result is None
    assert "sci-hub.vg: invalid_or_preview_pdf(1p, " in reason
    assert "KB)" in reason
    assert recorded == [("https://sci-hub.vg", False)]


@pytest.mark.parametrize("grey_cap,expected_peak", [(None, 4), (2, 2)])
def test_grey_batch_workers_cap_and_zero_stagger(tmp_path: Path, monkeypatch, grey_cap, expected_peak):
    cfg = dict(
        config.DEFAULT_CONFIG,
        download_strategy="oa_grey",
        batch_workers=10,
        batch_stagger_seconds=0.0,
        batch_transient_retry=False,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path / "cache"),
    )
    if grey_cap is not None:
        cfg["grey_batch_workers"] = grey_cap
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sources, "load_config", cfg.copy)
    monkeypatch.setattr(identifiers, "validate_doi", lambda *a, **kw: (True, "ok"))

    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def fake_download(ident, output_dir=None, **kwargs):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            time.sleep(0.15)
            return {"success": True, "identifier": ident, "doi": ident, "source": "Sci-Hub(https://sci-hub.vg)"}
        finally:
            with lock:
                state["active"] -= 1

    monkeypatch.setattr(sources, "download", fake_download)
    dois = [f"10.1000/cap{i}" for i in range(8)]
    t0 = time.monotonic()
    summary = sources.batch_download(dois, output_dir=tmp_path, batch_id=f"cap-{grey_cap}")
    elapsed = time.monotonic() - t0

    assert summary["succeeded"] == 8
    assert state["peak"] == expected_peak
    assert elapsed < 2.0


def test_selective_transient_batch_retry(tmp_path: Path, monkeypatch):
    cfg = dict(
        config.DEFAULT_CONFIG,
        download_strategy="oa_grey",
        batch_workers=4,
        batch_stagger_seconds=0.0,
        batch_transient_retry=True,
        batch_retry_wait_seconds=0.0,
        batch_retry_delay_seconds=0.0,
        output_dir=str(tmp_path),
        cache_dir=str(tmp_path / "cache"),
    )
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sources, "load_config", cfg.copy)
    monkeypatch.setattr(identifiers, "validate_doi", lambda *a, **kw: (True, "ok"))

    calls: list[str] = []
    calls_lock = threading.Lock()

    def fake_download(ident, output_dir=None, **kwargs):
        with calls_lock:
            calls.append(ident)
            count = calls.count(ident)
        if ident == "10.1000/ok":
            return {"success": True, "identifier": ident, "doi": ident, "source": "Sci-Hub(https://sci-hub.vg)"}
        if ident == "10.1000/transient":
            if count == 1:
                return {
                    "success": False,
                    "identifier": ident,
                    "doi": ident,
                    "error_type": "manual_download",
                    "reason": "No automatic PDF available",
                    "doi_url": f"https://doi.org/{ident}",
                    "source_failures": [
                        {
                            "source": "Sci-Hub",
                            "error_type": "scihub_failed",
                            "reason": "Sci-Hub: sci-hub.vg: http_403; www.sci-hub.ren: http_403_challenge",
                        }
                    ],
                }
            return {
                "success": True,
                "identifier": ident,
                "doi": ident,
                "source": "Sci-Hub(https://sci-hub.vg)",
                "file": str(tmp_path / "recovered.pdf"),
            }
        if ident == "10.1000/miss404":
            return {
                "success": False,
                "identifier": ident,
                "doi": ident,
                "error_type": "manual_download",
                "reason": "No automatic PDF available",
                "doi_url": f"https://doi.org/{ident}",
                "source_failures": [
                    {
                        "source": "Sci-Hub",
                        "error_type": "scihub_failed",
                        "reason": "Sci-Hub: sci-hub.vg: http_404; www.sci-hub.ren: http_403_challenge",
                    }
                ],
            }
        if ident == "10.1000/preview":
            return {
                "success": False,
                "identifier": ident,
                "doi": ident,
                "error_type": "manual_download",
                "reason": "No automatic PDF available",
                "doi_url": f"https://doi.org/{ident}",
                "source_failures": [
                    {
                        "source": "Sci-Hub",
                        "error_type": "scihub_failed",
                        "reason": "Sci-Hub: sci-hub.vg: invalid_or_preview_pdf(1p, 25.0KB)",
                    }
                ],
            }
        raise AssertionError(f"unexpected doi {ident}")

    monkeypatch.setattr(sources, "download", fake_download)
    dois = ["10.1000/ok", "10.1000/transient", "10.1000/miss404", "10.1000/preview"]
    summary = sources.batch_download(dois, output_dir=tmp_path, batch_id="retry-selective")

    assert summary["succeeded"] == 2
    assert summary["failed"] == 2
    assert summary["retried"] == 1
    assert summary["recovered"] == 1
    assert calls.count("10.1000/transient") == 2
    assert calls.count("10.1000/ok") == 1
    assert calls.count("10.1000/miss404") == 1
    assert calls.count("10.1000/preview") == 1

    report = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
    by_doi = {entry["doi"]: entry for entry in report["entries"]}
    assert by_doi["10.1000/transient"]["success"] is True
    assert by_doi["10.1000/miss404"]["success"] is False
    assert by_doi["10.1000/preview"]["success"] is False
