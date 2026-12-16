import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scansci_pdf import citation, identifiers, network, sources
from scansci_pdf.sources import openalex

DOI = "10.1016/j.fuel.2026.123456"


@pytest.mark.parametrize("oa_hit", [True, False])
def test_oa_download_completes_before_carsi_starts(monkeypatch, tmp_path, oa_hit):
    config = {"cache_dir": str(tmp_path), "carsi_enabled": True, "carsi_idp_name": "华中科技大学",
              "download_strategy": "fastest", "scihub_enabled": True}
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sources, "load_config", lambda: config)
    monkeypatch.setattr(sources, "is_legal_only_profile", lambda: False)
    monkeypatch.setattr(citation, "fetch_metadata", lambda *args: None)
    monkeypatch.setattr(sources, "cache_get", lambda *_: {"success": True, "source": "Sci-Hub", "file": str(tmp_path / "old.pdf")})
    (tmp_path / "old.pdf").write_bytes(b"old cache")
    attempted = []

    def race(tiers, _doi, _dir, output, *args, **kwargs):
        labels = [label for lane, _, _ in tiers for _, label in lane]
        attempted.append(labels)
        if "OpenAlexOA" in labels and not oa_hit:
            return None
        return {"success": True, "file": str(output), "source": "OpenAlexOA" if oa_hit else "CARSI-Browser"}

    monkeypatch.setattr(sources, "_run_tiers_parallel", race)
    assert (result := sources.download(DOI, tmp_path / "outputs", strategy="oa_first", scihub_enabled=False,
                                       _validated=True, rename=False))["open_access_attempted"]
    assert "OpenAlexOA" in attempted[0] and set(attempted[0]) <= sources._OPEN_ACCESS_SOURCE_LABELS
    assert attempted[1:] == ([] if oa_hit else [["CARSI"]])
    assert result["source"] == ("OpenAlexOA" if oa_hit else "CARSI-Browser")


def test_oa_race_removes_a_pdf_from_a_provider_that_finishes_late(monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()
    cleaned = threading.Event()
    unlink = Path.unlink

    def unlink_and_notify(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if "_OpenAIRE_" in path.name and path.suffix == ".pdf":
            cleaned.set()

    def try_source(_source, _doi, path, _config, label, **_kwargs):
        if label == "OpenAIRE":
            started.set()
            assert release.wait(5)
        else:
            assert started.wait(5)
        path.write_bytes(label.encode())
        return {"success": True, "file": str(path), "source": label}

    monkeypatch.setattr(sources, "_neg_blocked", lambda *_: False)
    monkeypatch.setattr(sources, "_try_source", try_source)
    monkeypatch.setattr(Path, "unlink", unlink_and_notify)
    output = tmp_path / "article.pdf"
    tiers = [([(None, "OpenAlexOA"), (None, "OpenAIRE")], "Free", 15)]
    try:
        result = sources._run_tiers_parallel(
            tiers, DOI, tmp_path, output, {"race_mode": "full"}, False, 15,
            isolate_outputs=True,
        )
        assert result["source"] == "OpenAlexOA"
        assert output.read_bytes() == b"OpenAlexOA"
    finally:
        release.set()
    assert cleaned.wait(5)
    assert list(tmp_path.glob("*.pdf")) == [output]


def test_indexed_oa_pdf_may_use_repository_url_without_pdf_suffix(monkeypatch, tmp_path):
    url = "https://repository.example.org/download/article-file/1234"
    payload = {"open_access": {"is_oa": True, "oa_url": "https://repository.example.org/landing"},
               "best_oa_location": {"pdf_url": url}}
    monkeypatch.setattr(openalex, "fetch_json", lambda *args: payload)
    monkeypatch.setattr(openalex, "polite_delay", lambda *_: None)
    download = Mock(return_value={"success": True})
    monkeypatch.setattr(openalex, "download_pdf", download)

    path = tmp_path / "paper.pdf"
    assert openalex.try_openalex_oa(DOI, path, {})["doi"] == DOI
    download.assert_called_once_with(url, path, {}, "OpenAlexOA", require_pdf_like_url=False)


@pytest.mark.parametrize("url,history,expected", [
    ("https://publisher.example.org/missing", [object()], True),
    ("https://doi.org/10.1016/missing", [], False),
])
def test_publisher_404_after_doi_redirect_does_not_discard_the_registered_doi(monkeypatch, url, history, expected):
    response = SimpleNamespace(status_code=404, url=url, history=history)
    monkeypatch.setattr(network, "thread_session", lambda: Mock(head=Mock(return_value=response)))
    assert identifiers.validate_doi(DOI)[0] is expected
