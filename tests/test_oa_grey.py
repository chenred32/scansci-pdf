import json
from unittest.mock import Mock

import pytest

from scansci_pdf import config, network, pdf_utils, server, sources
from scansci_pdf.sources import scihub


@pytest.fixture
def automatic(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    settings = config.load_config()
    settings.update(cache_dir=str(tmp_path / "cache"), output_dir=str(tmp_path), carsi_enabled=True,
                    auto_rename=False, batch_stagger_seconds=0)
    assert settings["download_strategy"] == "oa_grey"
    monkeypatch.setattr(sources, "load_config", settings.copy)
    monkeypatch.setattr(server, "load_config", settings.copy)
    session = Mock()
    session.head.return_value.status_code = 302
    monkeypatch.setattr(network, "thread_session", lambda: session)
    for name in ("get_publisher_fast_sources", "_batch_institutional_phase", "_build_institutional_sources"):
        monkeypatch.setattr(sources, name, lambda *a, **kw: pytest.fail("publisher route invoked"))
    return session


@pytest.mark.parametrize("winner,grey", [("OpenAlexOA", True), ("Sci-Hub", True), ("SciBban", True),
                                         ("LibGen", True), (None, True), (None, False)])
def test_default_order_and_manual_result(automatic, monkeypatch, tmp_path, winner, grey):
    attempts = []

    def race(tiers, doi, folder, path, options, *args, **kwargs):
        labels = [label for fn, label in tiers[0][0]]
        attempts.append(labels)
        assert not scihub._is_browser_available(options)
        if winner in labels:
            path.write_bytes(b"test")
            return {"success": True, "source": winner, "file": str(path), "doi": doi}

    monkeypatch.setattr(sources, "_run_tiers_parallel", race)
    doi = "10.1016/test(01)1"
    result = json.loads(server.scansci_pdf_download("https://doi.org/" + doi, str(tmp_path),
                                                   scihub_enabled=grey, use_vpnsci=True))
    assert automatic.head.call_args.kwargs["allow_redirects"] is False
    assert "OpenAlexOA" in attempts[0] and set(attempts[0]) <= sources._OPEN_ACCESS_SOURCE_LABELS
    assert attempts[1:] == ([["Sci-Hub", "LibGen", "SciBban"]] if grey and winner != "OpenAlexOA" else [])
    if winner:
        assert result["success"] and result["source"] == winner
    else:
        assert result["doi"] == doi and result["doi_url"] == "https://doi.org/10.1016/test%2801%291"
        assert not result["success"] and "agent_hint" not in result and "hint" not in result


def test_batch_queue_never_triggers_institutional_lanes(automatic, monkeypatch, tmp_path):
    monkeypatch.setattr(sources, "_run_tiers_parallel", lambda *a, **kw: None)
    ids = ["10.1016/test1", "10.1007/test2", "10.1002/test3"]
    rows = [ids[0] + "\tinstitution\thttps://example.org/article", *ids]
    result = json.loads(server.scansci_pdf_batch_download(rows, output_dir=str(tmp_path), lanes=True))
    assert result["failed"] == 3 and result["skipped_duplicates"] == 1
    assert result["manual_downloads"] == ["https://doi.org/" + doi for doi in ids]
    report = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
    assert [row["doi_url"] for row in report["entries"]] == result["manual_downloads"]


def test_aggregator_cannot_route_to_elsevier(automatic, monkeypatch, tmp_path):
    monkeypatch.setattr(pdf_utils, "fetch", lambda *a, **kw: pytest.fail("publisher request"))
    for host in ("api.elsevier.com", "www.sciencedirect.com", "doi.org"):
        assert pdf_utils.download_pdf(f"https://{host}/file.pdf", tmp_path / "out.pdf",
                                      config.load_config(), "OpenAIRE") is None


def test_previous_download_cannot_override_source_preferences(automatic):
    options = config.load_config()
    assert not sources._index_strategy_compatible({"source": "CARSI-Browser"}, options)
    assert sources._index_strategy_compatible({"source": "Sci-Hub(example)"}, options)
    options["scihub_enabled"] = False
    assert not sources._index_strategy_compatible({"source": "Sci-Hub(example)"}, options)


def test_invalid_doi_is_not_presented_as_a_manual_download(automatic, tmp_path):
    automatic.head.return_value.status_code = 404
    automatic.head.return_value.history = []
    report = sources.batch_download(["10.1016/missing"], tmp_path)
    assert report["manual_downloads"] == []
    assert report["skipped_invalid"] == 1
    assert "Invalid DOI" in report["results"][0]["reason"]


def test_batch_resume_keeps_only_eligible_successes(automatic, tmp_path):
    path = tmp_path / "article.pdf"
    path.write_bytes(b"test")
    doi = "10.1016/test"
    sources._save_progress("sample", doi, {"file": str(path), "doi": doi, "success": True, "source": "OpenAlexOA"})
    report = sources.batch_download([doi], tmp_path, batch_id="sample")
    assert report["manual_downloads"] == []
    assert report["skipped_completed"] == 1
    automatic.head.assert_not_called()
