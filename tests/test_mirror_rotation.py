"""Offline regression coverage for the noninteractive download lanes."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

from scansci_pdf import config, domain_db, sources
from scansci_pdf.sources import libgen, mirrors, scibban, scihub

DOI = "10.1000/test"
REN = "http://www.sci-hub.ren"


@pytest.fixture
def options(tmp_path, monkeypatch):
    monkeypatch.setattr(mirrors, "is_suspicious_pdf", lambda p: p.stat().st_size < 50000)
    return dict(config.DEFAULT_CONFIG, cache_dir=str(tmp_path / "cache"), use_tor_for_scihub=False,
                scihub_domains=[f"https://{i}.example" for i in range(5)] + [REN, REN + "/"])


def write_pdf(path, length=60000):
    path.write_bytes(b"%PDF-1.7" + b"x" * length + b"%%EOF")
    return {"success": True, "file": str(path), "source": "test"}


def test_reaches_ren_after_three_misses_and_rejects_preview(options, tmp_path, monkeypatch):
    assert config.DEFAULT_SCIHUB_DOMAINS.count(REN) == 1
    assert len(set(config.DEFAULT_SCIHUB_DOMAINS)) == len(config.DEFAULT_SCIHUB_DOMAINS)
    calls = []
    options["scihub_browser_workers"] = 1

    def attempt(doi, domain, path, cfg, use_tor, notes):
        calls.append(domain)
        if domain == "https://0.example":
            return write_pdf(path, 2000)
        if domain == REN:
            return dict(write_pdf(path), source=f"Sci-Hub({REN})")
        raise TimeoutError("private diagnostic")

    monkeypatch.setattr(scihub, "try_scihub_domain", attempt)
    monkeypatch.setattr(scihub, "_probe_scihub_domains", lambda cfg: pytest.fail("unnecessary probe"))
    out = tmp_path / "winner.pdf"
    result = scihub.try_scihub(DOI, out, options)
    assert result["success"] and result["source"] == f"Sci-Hub({REN})"
    assert calls == options["scihub_domains"][:-1]
    assert out.stat().st_size > 50000 and not list(tmp_path.glob(".mirror*"))
    stats = domain_db.load_stats(options)
    assert stats[REN]["success"] == 1 and stats[calls[0]]["fail"] == 1


def test_custom_mirrors_wall_cooldown_and_errors(options, tmp_path, monkeypatch):
    options["scihub_domains"] = ["https://blocked.example", "https://other.example"]
    domain_db.set_wall_state("blocked.example", options, last_solve=time.time(), walls=1,
                             cooldown_until=time.time() + 120)
    calls = []

    def attempt(doi, domain, *args):
        calls.append(domain)
        raise TimeoutError("private diagnostic")

    monkeypatch.setattr(scihub, "try_scihub_domain", attempt)
    result = scihub.try_scihub(DOI, tmp_path / "out.pdf", options)
    assert calls == ["https://other.example"]
    assert "other.example: TimeoutError" in result["reason"] and "private" not in result["reason"]


def test_late_worker_cannot_overwrite_winner(options, tmp_path):
    release = threading.Event()
    started = threading.Event()
    calls = []

    def attempt(host, path, notes):
        calls.append(host)
        if host == "https://slow.example":
            started.set()
            release.wait(3)
            path.with_suffix(".pdf.part").write_bytes(b"partial")
            return write_pdf(path, 70000)
        assert started.wait(2)
        return write_pdf(path)

    out = tmp_path / "winner.pdf"
    hosts = ["https://slow.example", REN, "https://unused.example"]
    with ThreadPoolExecutor(2) as pool:
        try:
            result, _ = mirrors.race_mirrors(hosts, out, options, pool, 2, time.monotonic() + 4, attempt)
            assert result["success"]
        finally:
            release.set()
    assert set(calls) == set(hosts[:2]) and out.stat().st_size < 70000
    assert not list(tmp_path.glob(".mirror*"))


def test_libgen_reports_every_miss(options, tmp_path, monkeypatch):
    def attempt(doi, q, mirror, path, cfg, tor, notes):
        notes.append("http_403")

    monkeypatch.setattr(libgen, "_try_libgen_mirror", attempt)
    result = libgen.try_libgen(DOI, tmp_path / "paper.pdf", options)
    assert not result["success"] and result["reason"].count("http_403") == len(libgen.LIBGEN_MIRRORS)


@pytest.mark.parametrize("settings", [{"download_strategy": "legal_only"}, {"scihub_enabled": False}])
def test_opt_out_skips_all_grey_sources(options, settings, tmp_path, monkeypatch):
    options.update(settings)
    monkeypatch.setattr(scibban, "download_pdf", lambda *a, **kw: pytest.fail("grey request"))
    monkeypatch.setattr(scihub, "_race_pool", lambda *a: pytest.fail("grey request"))
    monkeypatch.setattr(libgen, "_try_libgen_mirror", lambda *a, **kw: pytest.fail("grey request"))
    assert not {label for _, label in sources._build_free_sources(DOI, options)} & sources._GREY_DOWNLOAD_SOURCES
    for fn in (scihub.try_scihub, libgen.try_libgen, scibban.try_scibban):
        assert fn(DOI, tmp_path / "paper.pdf", options) is None


def test_scibban_escapes_doi_and_preserves_source(options, tmp_path, monkeypatch):
    def download(url, path, cfg, source, **kwargs):
        assert url == "https://sci.bban.top/pdf/10.1000/test%28a%29%3F.pdf"
        return dict(write_pdf(path), source=source)

    monkeypatch.setattr(scibban, "download_pdf", download)
    result = scibban.try_scibban(DOI + "(a)?", tmp_path / "out.pdf", options)
    assert result["doi"] == DOI + "(a)?" and result["source"] == "SciBban"


def test_embedded_link_and_metadata_fallback(options, tmp_path, monkeypatch):
    page = requests.Response()
    page.url = REN + "/" + DOI
    page.status_code = 200
    page._content_consumed = True
    page._content = (
        b'<meta name="citation_pdf_url" content="/fallback.pdf">'
        b'<object data="https://cdn.example/paper.pdf?ref=1"></object>'
        b'<a href="https://cdn.example/paper.pdf?ref=1">PDF</a>'
    )
    calls = []

    def download(url, path, *args, **kwargs):
        calls.append(url)
        if url.endswith("fallback.pdf"):
            return write_pdf(path)

    monkeypatch.setattr(scihub, "fetch", lambda *args, **kwargs: page)
    monkeypatch.setattr(scihub, "download_pdf_from_scihub", download)
    result = scihub.try_scihub_domain(DOI, REN, tmp_path / "out.pdf", options)
    assert result["success"]
    assert calls == ["https://cdn.example/paper.pdf?ref=1", REN + "/fallback.pdf"]


def test_cancelled_race_does_not_submit_requests(options, tmp_path):
    stop = threading.Event()
    stop.set()
    options["_mirror_stop"] = stop
    with ThreadPoolExecutor(1) as pool:
        result, reason = mirrors.race_mirrors(
            [REN], tmp_path / "out.pdf", options, pool, 1, time.monotonic() + 5,
            lambda *args: pytest.fail("submitted after cancellation"),
        )
    assert result is None and "1 not started" in reason
