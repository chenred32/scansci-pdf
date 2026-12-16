"""Regression tests for mirror health, MCP diagnostics and source-specific cache reads."""

import json
import time
from unittest.mock import Mock

import pytest
import requests

from scansci_pdf import config, domain_db, server, sources
from scansci_pdf.sources import scihub

DOI = "10.1016/example"
MIRROR = "https://mirror.example"


@pytest.fixture
def options(tmp_path, monkeypatch):
    cfg = dict(config.DEFAULT_CONFIG, output_dir=str(tmp_path), cache_dir=str(tmp_path / "cache"),
               scihub_domains=[MIRROR], use_tor_for_scihub=False, auto_rename=False,
               scihub_browser_first=False, download_strategy="scihub_only")
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sources, "load_config", cfg.copy)
    monkeypatch.setattr(server, "load_config", cfg.copy)
    monkeypatch.setattr("scansci_pdf.identifiers.validate_doi", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(scihub, "_is_browser_available", lambda config: False)
    domain_db.set_probe_timestamp(cfg)
    return cfg


def test_download_rehabilitates_unreachable_mirror(options):
    domain_db.update_probe(MIRROR, False, 99999, options)
    domain_db.record_result(MIRROR, True, options)
    stats = domain_db.load_stats(options)[MIRROR]
    assert stats["reachable"] is True and stats["avg_latency_ms"] < 99999
    domain_db.record_result(MIRROR, False, options)
    assert domain_db.load_stats(options)[MIRROR]["reachable"] is True


def test_all_probes_failed_retry_once_per_mirror(options, monkeypatch):
    options["scihub_domains"].append(MIRROR + "/")
    domain_db.update_probe(MIRROR, False, 99999, options)
    domain_db.set_probe_timestamp(options, time.time() - 360)
    probe = Mock(return_value=(MIRROR, True, 12))
    monkeypatch.setattr(scihub, "_probe_single_domain", probe)
    scihub._probe_scihub_domains(options)
    scihub._probe_scihub_domains(options)
    probe.assert_called_once()


@pytest.mark.parametrize("prior,read_cache,hit", [
    ("institutional:browser:Elsevier", True, False),
    ("Sci-Hub(example)", True, True),
    ("Sci-Hub(example)", False, False),
])
def test_live_check_and_source_filter(options, tmp_path, monkeypatch, prior, read_cache, hit):
    old = tmp_path / "old.pdf"
    old.write_bytes(b"old")
    sources.cache_set(DOI, {"success": True, "file": str(old), "source": prior}, options)
    response = requests.Response()
    response.status_code = 403
    response.headers["Server"] = "cloudflare"
    fetch = Mock(return_value=response)
    monkeypatch.setattr(scihub, "fetch", fetch)
    result = json.loads(server.scansci_pdf_download(DOI, strategy="scihub_only", use_cache=read_cache))
    assert result["success"] is hit
    if hit:
        assert result["cached"] and result["source"] == prior
        fetch.assert_not_called()
    else:
        fetch.assert_called_once()
        assert result["doi_url"] == "https://doi.org/" + DOI
        assert "mirror.example: http_403_challenge" in result["source_failures"][0]["reason"]
        assert "hint" not in result
    assert old.read_bytes() == b"old"


def test_batch_rejects_institutional_resume_and_preserves_failure(options, tmp_path, monkeypatch):
    old = tmp_path / "old.pdf"
    old.write_bytes(b"old")
    sources._save_progress("sample", DOI, {"success": True, "source": "CARSI", "file": str(old)})
    monkeypatch.setattr(scihub, "fetch", Mock(side_effect=requests.Timeout("sensitive")))
    monkeypatch.setattr(sources, "_batch_institutional_phase", lambda *a, **kw: pytest.fail("login"))
    result = sources.batch_download([DOI], str(tmp_path), batch_id="sample")
    assert result["failed"] == 1 and result["skipped_completed"] == 0
    report = json.loads((tmp_path / "download_results.json").read_text(encoding="utf8"))
    reason = report["entries"][0]["source_failures"][0]["reason"]
    assert "network(Timeout)" in reason and "sensitive" not in reason


def test_default_preserves_mirror_failure(options, monkeypatch):
    options["download_strategy"] = "oa_grey"
    monkeypatch.setattr(sources, "_build_free_sources", lambda *a: [(scihub.try_scihub, "Sci-Hub")])
    monkeypatch.setattr(scihub, "fetch", Mock(side_effect=requests.ConnectionError()))
    result = json.loads(server.scansci_pdf_download(DOI))
    assert result["action"] == "manual_download"
    assert "network(ConnectionError)" in result["source_failures"][0]["reason"]


def test_slow_probe_does_not_cancel_doi_attempt(options, monkeypatch, tmp_path):
    domain_db.set_probe_timestamp(options, time.time() - 20000)
    monkeypatch.setattr(scihub, "_probe_single_domain", Mock(return_value=(MIRROR, False, 99999)))
    monkeypatch.setattr(scihub, "as_completed", Mock(side_effect=TimeoutError))
    attempt = Mock(return_value=None)
    monkeypatch.setattr(scihub, "try_scihub_domain", attempt)
    result = scihub.try_scihub(DOI, tmp_path / "test.pdf", options)
    assert result["error_type"] == "scihub_failed"
    attempt.assert_called_once()


def test_mirrors_keep_separate_reasons(options, monkeypatch, tmp_path):
    options["scihub_domains"] = [MIRROR, "https://backup.example"]

    def respond(doi, domain, path, config, use_tor, fail_notes):
        fail_notes.append("no_pdf_link" if domain == MIRROR else "pdf_download_failed")

    monkeypatch.setattr(scihub, "try_scihub_domain", respond)
    result = scihub.try_scihub(DOI, tmp_path / "test.pdf", options)
    assert "mirror.example: no_pdf_link" in result["reason"]
    assert "backup.example: pdf_download_failed" in result["reason"]
