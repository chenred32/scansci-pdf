"""Tests for the ScanSci Find <-> scansci-pdf bridge: download result
write-back, preprint fallback retries, fallback-map building, and the
discovery gate (light budgets, email precheck, structured timeouts)."""

import json
import subprocess

import pytest

from scansci_pdf.discovery import build_preprint_fallbacks
from scansci_pdf.sources import _apply_preprint_fallbacks, _write_download_results


class TestDownloadResultsWriteBack:
    def test_write_download_results_persists_entries(self, tmp_path):
        results = [
            {"success": True, "identifier": "10.1000/x", "doi": "10.1000/x", "source": "Sci-Hub(se)", "file": "x.pdf", "cached": False},
            {"success": False, "identifier": "10.1000/y", "doi": "10.1000/y", "error_type": "paywall", "reason": "login required"},
        ]

        _write_download_results(results, tmp_path)

        payload = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
        assert payload["total"] == 2
        assert payload["succeeded"] == 1
        assert payload["entries"][0]["source"] == "Sci-Hub(se)"
        assert payload["entries"][1]["error_type"] == "paywall"

    def test_write_download_results_handles_missing_output_dir(self, tmp_path):
        _write_download_results([], tmp_path / "nested" / "out")
        assert (tmp_path / "nested" / "out" / "download_results.json").exists()

    def test_lane_cli_writes_complete_report(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        from scansci_pdf.main import app

        queue = tmp_path / "input.txt"
        queue.write_text("10.1000/a\n10.1000/b\n", encoding="utf-8")
        out = tmp_path / "custom"
        monkeypatch.setattr("scansci_pdf.config.load_config", lambda: {"download_strategy": "legal_only"})
        rows = [
            {"success": True, "doi": "10.1000/a", "source": "oa_url"},
            {"status": "auth_required", "paper": {"doi": "10.1000/b", "full_text": "private"}},
        ]
        monkeypatch.setattr("scansci_pdf.pipeline.run_lanes", lambda *a, **kw: rows)
        cmd = CliRunner().invoke(app, ["batch", str(queue), "--output", str(out)])
        assert cmd.exit_code == 0, cmd.exception
        report = json.loads((out / "download_results.json").read_text(encoding="utf-8"))
        assert report["total"] == 2 and report["succeeded"] == 1
        assert report["entries"][1]["identifier"] == "10.1000/b"
        assert report["entries"][1]["error_type"] == "login_required"
        assert "private" not in json.dumps(report)

    def test_institutional_cli_retains_requested_identifier(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from typer.testing import CliRunner
        from scansci_pdf.institutional.models import FetchResult
        from scansci_pdf.main import app

        queue = tmp_path / "input.txt"
        queue.write_text("10.1000/a\n", encoding="utf-8")
        monkeypatch.setattr("scansci_pdf.config.load_config", lambda: {"download_strategy": "legal_only"})
        monkeypatch.setattr("scansci_pdf.institutional.config_adapter.ConfigAdapter.load", lambda: SimpleNamespace(_config={}))
        fetcher = SimpleNamespace(
            fetch_with_result=lambda doi: FetchResult(status="auth_required", quality="none"),
            close=lambda: None,
        )
        monkeypatch.setattr("scansci_pdf.institutional.fetcher.PaperFetcher", lambda cfg: fetcher)
        cmd = CliRunner().invoke(app, ["batch", str(queue), "--no-lanes", "--output", str(tmp_path)])
        assert cmd.exit_code == 0, cmd.exception
        report = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
        assert report["entries"][0]["identifier"] == "10.1000/a"
        assert report["entries"][0]["error_type"] == "login_required"

    def test_institutional_text_only_is_not_a_pdf(self, tmp_path):
        file = tmp_path / "fixture.pdf"
        file.write_bytes(b"%PDF-1.4" + b" " * 1200 + b"%%EOF")
        rows = [
            {"status": "success", "paper": {"doi": "10.1000/a", "pdf_path": str(file)}},
            {"status": "success", "paper": {"doi": "10.1000/b", "full_text": "text"}},
        ]
        _write_download_results(rows, tmp_path)
        payload = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
        assert [r["success"] for r in payload["entries"]] == [True, False]


class TestManifestWriteBack:
    def test_manifest_includes_batch_entries_and_legacy_results(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner
        from scansci_pdf.main import app

        manifest = tmp_path / "oa_manifest.json"
        rows = [
            {"identifier": "10.1000/x", "download_status": "eligible", "pdf_url": "https://example.org/x.pdf"},
            {"identifier": "10.1000/y", "download_status": "skipped"},
        ]
        manifest.write_text(json.dumps({"entries": rows}), encoding="utf-8")

        def direct(url, path, config, source):
            path.write_bytes(b"%PDF-1.4" + b" " * 1200 + b"%%EOF")
            return {"success": True, "source": source, "file": str(path), "size_kb": 1.2}

        monkeypatch.setattr("scansci_pdf.config.load_config", lambda: {"download_strategy": "legal_only"})
        monkeypatch.setattr("scansci_pdf.pdf_utils.download_pdf", direct)
        monkeypatch.setattr("scansci_pdf.sources._update_doi_index", lambda *a, **kw: None)
        monkeypatch.setattr("scansci_pdf.sources.download", lambda *a, **kw: {"success": False, "error": "timeout"})
        out = tmp_path / "pdfs"
        cmd = CliRunner().invoke(app, ["manifest", str(manifest), "--output", str(out)])
        assert cmd.exit_code == 0, cmd.exception
        report = json.loads((out / "download_results.json").read_text(encoding="utf-8"))
        assert json.loads(cmd.stdout) == report
        assert report["service"] == "scansci-pdf"
        assert report["total"] == 2
        assert report["succeeded"] == report["failed"] == report["direct_downloads"] == 1
        assert report["results"][0]["size_kb"] == 1.2
        assert report["entries"][0]["identifier"] == "10.1000/x"
        assert report["entries"][0]["source"] == "oa_manifest"
        assert report["entries"][1]["identifier"] == "10.1000/y"
        assert report["entries"][1]["reason"] == "timeout"
        assert not list(out.glob("*.tmp"))


class TestPreprintFallbacks:
    def test_failed_doi_retries_with_preprint_arxiv_id(self, monkeypatch, tmp_path):
        calls = []
        results = {"10.1000/x": {"success": False, "identifier": "10.1000/x", "reason": "failed"}}
        progress_saved = {}

        def fake_download(identifier, output_dir=None, **kwargs):
            calls.append((identifier, kwargs))
            return {"success": True, "identifier": "2401.00001", "doi": "", "file": "preprint.pdf", "source": "arXiv"}

        def fake_save(batch_id, ident, result):
            progress_saved[ident] = result

        monkeypatch.setattr("scansci_pdf.sources.download", fake_download)
        monkeypatch.setattr("scansci_pdf.sources._save_progress", fake_save)

        _apply_preprint_fallbacks(
            {"10.1000/x": ["2401.00001"]}, ["10.1000/x"], results, "batch-1",
            output_dir=tmp_path, scihub_enabled=True, use_tor=False, use_vpnsci=True,
        )

        assert calls == [("2401.00001", {"scihub_enabled": True, "use_tor": False, "use_vpnsci": False, "_institutional": False})]
        assert results["10.1000/x"]["success"] is True
        assert results["10.1000/x"]["preprint_fallback"] == "2401.00001"
        assert progress_saved["10.1000/x"]["preprint_fallback"] == "2401.00001"

    def test_successful_dois_are_not_retried(self, monkeypatch):
        def fake_download(identifier, **kwargs):
            raise AssertionError("fallback must not run for successful identifiers")

        monkeypatch.setattr("scansci_pdf.sources.download", fake_download)

        results = {"10.1000/x": {"success": True, "identifier": "10.1000/x"}}
        _apply_preprint_fallbacks({"10.1000/x": ["2401.00001"]}, ["10.1000/x"], results, "batch-1", output_dir=None, scihub_enabled=True, use_tor=False, use_vpnsci=True)
        assert results["10.1000/x"]["success"] is True

    def test_fallback_failure_keeps_original_result(self, monkeypatch):
        monkeypatch.setattr(
            "scansci_pdf.sources.download",
            lambda identifier, output_dir=None, **kwargs: {"success": False, "identifier": identifier, "reason": "not found"},
        )

        results = {"10.1000/x": {"success": False, "identifier": "10.1000/x", "reason": "failed"}}
        _apply_preprint_fallbacks({"10.1000/x": ["2401.00001"]}, ["10.1000/x"], results, "batch-1", output_dir=None, scihub_enabled=True, use_tor=False, use_vpnsci=True)
        assert results["10.1000/x"].get("preprint_fallback") is None


class TestBuildPreprintFallbacks:
    def test_builds_map_from_download_queue(self, tmp_path):
        (tmp_path / "download_queue.json").write_text(
            json.dumps(
                [
                    {"identifier": "10.1000/x", "preprint_identifiers": [{"type": "arxiv", "value": "2401.00001", "url": ""}]},
                    {"identifier": "10.1000/y"},
                    {"identifier": "10.1000/z", "preprint_identifiers": [{"type": "arxiv", "value": "2401.00002", "url": ""}]},
                ]
            ),
            encoding="utf-8",
        )

        fallbacks = build_preprint_fallbacks(tmp_path)

        assert fallbacks == {"10.1000/x": ["2401.00001"], "10.1000/z": ["2401.00002"]}

    def test_returns_empty_map_without_queue(self, tmp_path):
        assert build_preprint_fallbacks(tmp_path) == {}


class TestDiscoveryGate:
    """DISCOVERY-01: light budgets, Unpaywall email precheck, structured errors."""

    def test_resolve_oa_blocked_without_email(self, monkeypatch):
        from scansci_pdf import discovery

        monkeypatch.setattr(discovery, "_build_env", lambda: {"OPENALEX_API_KEY": "x"})
        payload = discovery.resolve_oa([{"doi": "10.1000/x"}])
        assert payload["status"] == "blocked_configuration"
        assert payload["provider"] == "unpaywall"
        assert payload["stage"] == "resolve_oa"
        assert "hint" in payload

    def test_resolve_oa_proceeds_with_email(self, monkeypatch):
        from scansci_pdf import discovery

        monkeypatch.setattr(discovery, "_build_env", lambda: {"UNPAYWALL_EMAIL": "a@b.com"})
        monkeypatch.setattr(
            discovery, "_identify_pipeline",
            lambda command, candidates, **kw: {"status": "ok", "command": command},
        )
        payload = discovery.resolve_oa([{"doi": "10.1000/x"}])
        assert payload["status"] == "ok"  # did not short-circuit at the email gate

    def test_light_timeout_is_shorter_than_systematic_budget(self):
        from scansci_pdf import discovery

        assert discovery.LIGHT_TIMEOUT < discovery.DEFAULT_TIMEOUT
        assert discovery.LIGHT_TIMEOUT == 45

    def test_timeout_raises_structured_discovery_timeout_error(self, monkeypatch):
        from scansci_pdf import discovery
        from scansci_pdf.discovery import DiscoveryTimeoutError

        def slow_run(cmd, *a, **kw):
            raise subprocess.TimeoutExpired(cmd, timeout=kw.get("timeout", 45))

        # Stub the PATH lookup: the gate would otherwise fail with
        # DiscoveryUnavailableError wherever scansci-find is not installed
        # (e.g. CI), masking the timeout path under test.
        monkeypatch.setattr(discovery, "_cli_path", lambda: "/fake/bin/scansci-find")
        monkeypatch.setattr(discovery.subprocess, "run", slow_run)
        with pytest.raises(DiscoveryTimeoutError) as excinfo:
            discovery.verify([{"doi": "10.1000/x"}])
        err = excinfo.value
        assert err.timeout_seconds == discovery.LIGHT_TIMEOUT
        assert err.retryable is True
        assert "verify" in err.command

    def test_timeout_error_fields_survive_server_wrapper(self, monkeypatch):
        """server.py maps DiscoveryTimeoutError to a structured payload."""
        from scansci_pdf import discovery, server

        def slow_run(cmd, *a, **kw):
            raise subprocess.TimeoutExpired(cmd, timeout=kw.get("timeout", 45))

        monkeypatch.setattr(discovery, "_cli_path", lambda: "/fake/bin/scansci-find")
        monkeypatch.setattr(discovery.subprocess, "run", slow_run)
        payload = json.loads(server.scansci_pdf_verify_identifiers('[{"doi": "10.1000/x"}]'))
        assert payload.get("stage") == "discovery"
        assert payload["timeout_seconds"] == discovery.LIGHT_TIMEOUT
        assert payload["retryable"] is True
        assert payload["fallback_used"] is False
