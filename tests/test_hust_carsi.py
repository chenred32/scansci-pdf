from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf
import pytest

from scansci_pdf import browser_login, sciencedirect_carsi, server
from scansci_pdf.publisher_batch import PublisherBatchDownloader

DOI = "10.1016/j.example.2026.012345"
ARTICLE = "https://www.sciencedirect.com/science/article/pii/S1234567890"
BANNER = "Brought to you by:\nHuazhong University of Science and Technology"


@pytest.fixture
def config(tmp_path):
    return {"cache_dir": str(tmp_path), "carsi_enabled": True, "carsi_idp_name": "华中科技大学"}


def page_with_text(url, text):
    page = Mock()
    page.url = url
    page.title.return_value = "Test Article - ScienceDirect"
    page.locator.return_value.inner_text.return_value = text
    page.is_closed.return_value = False
    page.goto.return_value = None
    page.get_by_role.return_value.first.is_visible.return_value = False
    return page


def session_cookie(domain, expires=-1):
    return {
        "name": "example", "value": "test", "domain": domain, "path": "/", "expires": expires,
        "sameSite": "None", "secure": True, "httpOnly": True,
    }


def test_login_rejects_public_page_and_unrelated_hostname():
    assert sciencedirect_carsi.has_hust_access(page_with_text(ARTICLE, BANNER))
    assert not sciencedirect_carsi.has_hust_access(page_with_text(ARTICLE, "Access through your organization"))
    assert not sciencedirect_carsi.has_hust_access(page_with_text("https://sciencedirect.com.example.org", BANNER))


def test_hust_login_saves_only_publisher_cookies(monkeypatch, config):
    landing = page_with_text(ARTICLE, BANNER)
    context = Mock(pages=[landing])
    context.new_page.return_value = landing
    context.cookies.return_value = [session_cookie(".sciencedirect.com"), session_cookie("idp.hust.edu.cn")]
    monkeypatch.setattr(browser_login, "_HAS_BROWSER", True)
    monkeypatch.setattr(sciencedirect_carsi, "open_hust_context", Mock(return_value=context))
    assert browser_login.carsi_login("sciencedirect", config, login_url="", domains=[])
    context.close.assert_called_once()
    assert sciencedirect_carsi.load_session_cookies(config) == [session_cookie(".sciencedirect.com", expires=0)]


@pytest.mark.parametrize("closed", [True, False])
def test_close_or_login_timeout_preserves_previous_session(monkeypatch, config, closed):
    previous = session_cookie(".sciencedirect.com")
    sciencedirect_carsi.save_session_cookies(SimpleNamespace(cookies=lambda: [previous]), config)
    landing = page_with_text(ARTICLE, "Access through your organization")
    landing.is_closed.return_value = closed
    context = Mock(pages=[landing])
    context.new_page.return_value = landing
    monkeypatch.setattr(browser_login, "_HAS_BROWSER", True)
    monkeypatch.setattr(sciencedirect_carsi, "open_hust_context", Mock(return_value=context))
    monkeypatch.setattr(browser_login, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 2])))

    assert not browser_login.carsi_login("sciencedirect", config, login_url="", domains=[], max_wait=1)
    context.cookies.assert_not_called()
    assert sciencedirect_carsi.load_session_cookies(config) == [session_cookie(".sciencedirect.com", expires=0)]


@pytest.mark.parametrize("profile_logged_in", [True, False])
def test_hust_uses_profile_session_or_restores_saved_cookie(monkeypatch, config, tmp_path, profile_logged_in):
    session = session_cookie(".sciencedirect.com")
    context = Mock()
    context.cookies.return_value = [session]
    context.new_page.return_value = page_with_text("https://www.sciencedirect.com/", BANNER)
    sciencedirect_carsi.save_session_cookies(Mock(cookies=Mock(return_value=[session])), config)
    monkeypatch.setattr(sciencedirect_carsi, "open_hust_context", Mock(return_value=context))
    monkeypatch.setattr(sciencedirect_carsi, "_open_home_with_hust_access", Mock(side_effect=[profile_logged_in, True]))
    monkeypatch.setattr(sciencedirect_carsi, "capture_article_pdf", Mock(return_value=b"test pdf"))
    output = tmp_path / "new_mcp_process" / "article.pdf"

    result = sciencedirect_carsi.download_with_saved_session(DOI, output, dict(config))
    assert result["source"] == "CARSI-Browser" and result["session_reused"]
    if profile_logged_in:
        context.add_cookies.assert_not_called()
    else:
        context.add_cookies.assert_called_once_with([{k: v for k, v in session.items() if k != "expires"}])
    assert output.read_bytes() == b"test pdf"
    context.close.assert_called_once()


def test_expired_replacement_preserves_valid_session(config):
    good = session_cookie(".sciencedirect.com")
    expired = session_cookie(".elsevier.com", expires=1)
    sciencedirect_carsi.save_session_cookies(Mock(cookies=Mock(return_value=[good])), config)
    assert sciencedirect_carsi.save_session_cookies(Mock(cookies=Mock(return_value=[expired])), config) == 0
    assert sciencedirect_carsi.load_session_cookies(config) == [session_cookie(".sciencedirect.com", expires=0)]


@pytest.mark.parametrize("pages, matching, accepted", [(1, True, False), (2, False, False), (2, True, True)])
def test_verification_requires_full_matching_pdf(monkeypatch, config, pages, matching, accepted):
    with pymupdf.open() as pdf:
        for _ in range(pages):
            pdf.new_page().insert_text((30, 30), DOI if matching else "An unrelated paper")
        body = pdf.tobytes()
    monkeypatch.setattr(PublisherBatchDownloader, "_capture_pdf", Mock(return_value=(body, ARTICLE, None)))
    page = page_with_text(ARTICLE, BANNER)
    result = sciencedirect_carsi.capture_article_pdf(page, DOI, config)
    assert (result is not None) == accepted


def test_verification_uses_sciencedirect_article_when_linkinghub_stops(monkeypatch, config):
    page = page_with_text("https://doi.org/" + DOI, BANNER)
    destinations = iter(["https://linkinghub.elsevier.com/retrieve/pii/S1234567890", ARTICLE])

    def navigate(*args, **kwargs):
        page.url = next(destinations)

    page.goto.side_effect = navigate
    monkeypatch.setattr(PublisherBatchDownloader, "_capture_pdf", Mock(return_value=(None, "", None)))
    assert sciencedirect_carsi.capture_article_pdf(page, DOI, config) is None
    assert [call.args[0] for call in page.goto.call_args_list] == ["https://doi.org/" + DOI, ARTICLE]


def test_publisher_challenge_waits_for_manual_verification(config):
    page = page_with_text(ARTICLE, "")
    page.goto.return_value = SimpleNamespace(ok=False, status=403, headers={"cf-mitigated": "challenge"})
    page.locator.return_value.wait_for.side_effect = TimeoutError

    assert sciencedirect_carsi.capture_article_pdf(page, DOI, config, article_url=ARTICLE) is None
    page.locator.return_value.wait_for.assert_called_once_with(state="attached", timeout=120_000)
    page.goto.assert_called_once()


def test_view_pdf_captures_download_from_new_tab(tmp_path):
    page = page_with_text(ARTICLE, BANNER)
    link = page.get_by_role.return_value.first
    link.is_visible.return_value = True
    popup = Mock()
    attachment = tmp_path / "article.pdf"
    attachment.write_bytes(b"%PDF- mock attachment %%EOF")

    def click(*args, **kwargs):
        on_page = next(call.args[1] for call in page.context.on.call_args_list if call.args[0] == "page")
        on_page(popup)
        popup.on.call_args.args[1](SimpleNamespace(path=lambda: attachment))

    link.click.side_effect = click
    assert sciencedirect_carsi._click_article_pdf(page) == attachment.read_bytes()
    popup.remove_listener.assert_called_once()


def test_mcp_forwards_timeout_to_carsi(monkeypatch, config):
    from scansci_pdf.sources.carsi import CARSIClient

    monkeypatch.setattr(server, "load_config", lambda: config)
    login = Mock(return_value=True)
    monkeypatch.setattr(CARSIClient, "login", login)
    server.scansci_pdf_login(kind="carsi", max_wait=123)
    login.assert_called_once_with("sciencedirect", force=True, max_wait=123)


def test_legal_only_download_reuses_hust_session_before_general_sources(monkeypatch, config, tmp_path):
    from scansci_pdf import citation, sources

    sciencedirect_carsi.save_session_cookies(
        SimpleNamespace(cookies=lambda: [session_cookie(".sciencedirect.com")]), config,
    )
    metadata = Mock(return_value=None)
    monkeypatch.setattr(citation, "fetch_metadata", metadata)
    monkeypatch.setattr(sources, "load_config", lambda: config)
    monkeypatch.setattr(sources, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sources, "is_legal_only_profile", lambda: False)
    free = Mock(return_value=[])
    monkeypatch.setattr(sources, "_build_free_sources", free)

    def run(tiers, _doi, _dir, path, *args, **kwargs):
        assert [label for lane, _, _ in tiers for _, label in lane] == ["CARSI"]
        path.write_bytes(b"%PDF- test %%EOF")
        return {"success": True, "file": str(path), "source": "CARSI-Browser", "session_reused": True}

    monkeypatch.setattr(sources, "_run_tiers_parallel", run)
    result = sources.download(DOI, tmp_path / "output", strategy="legal_only", _validated=True, rename=False)
    assert result["source"] == "CARSI-Browser" and result["session_reused"]
    assert not free.called
