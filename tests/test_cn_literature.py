import json
from unittest.mock import Mock

import pymupdf
import pytest

from scansci_pdf import cn_literature as cn, scholar_search as scholar, search, sources
from scansci_pdf.sources import cn_journal


def test_ranking_distinguishes_char_n_from_unrelated_conversion():
    rows = [{"title": title} for title in (
        "煤炭企业数字化转型", "小学数学的转化思想", "焦化厂煤炭生产",
        "O₂/CO₂气氛下基于反应面积的Char-N转化模型的建立", "在流化床燃烧条件下焦炭氮转化的实验研究",
        "鼓泡床焦炭型氮氧化物生成的试验与模型研究",
    )]
    result = cn.rank_chinese("焦炭氮转化", rows)
    assert len(result) == 3 and result[0] == rows[4]
    assert rows[3] in result and rows[5] in result
    assert cn.rank_chinese("煤粉", [{"title": "常压煤粉锅炉"}])


def test_public_links_are_scoped_to_the_article():
    doi = "10.13225/j.cnki.jccs.2015.1566"
    assert cn.doi_from_article_url("https://mtxb.com.cn/cn/article/pdf/preview/" + doi + ".PDF#p1") == doi
    assert not cn.doi_from_article_url("https://mtxb.com.cn.evil.invalid/doi/" + doi)
    assert not cn.doi_from_article_url("https://mtxb.com.cn/article?references=" + doi)
    assert not cn.public_source("https://mtxb.com.cn:bad/record")
    assert not cn.public_source("https://mtxb.com.cn@127.0.0.1")
    assert cn.public_source("https://d.wanfangdata.com.cn/periodical/abc") == "wanfang"
    assert cn.public_source("https://qikan.cqvip.com/article") == "cqvip"


def test_front_doi_extraction_is_conservative():
    assert cn.front_doi("[ＤＯＩ 编号]１０．３９６９／ｊ．\nissn.1002G3364.2014.06.060") == "10.3969/j.issn.1002-3364.2014.06.060"
    assert not cn.front_doi("随机文字\n参考文献\nDOI:10.1000/unrelated")
    assert cn.first_author("煤焦燃烧试验\n王甲1,刘乙2", "煤焦燃烧试验") == "王甲"
    assert cn.first_author("另一篇论文\n王甲1,刘乙2", "煤焦燃烧试验") == ""
    assert cn.first_author("文章引用：李甲乙，张乙. 煤粉燃烧", "煤粉燃烧") == "李甲乙"


def test_tsv_without_title_uses_the_verified_pdf_header(monkeypatch, tmp_path):
    import scansci_pdf.citation as citation

    title = "预热对煤中氮转化的影响研究"
    text = title + "\n庄国霖１，汪华剑２，姚　斌３"
    assert cn.front_title(text, "万方数据知识服务平台") == title
    assert cn.front_title("标题无关的内容\n没有署名", title) == ""
    assert cn.front_title("文章引用: 李甲乙, 吕乙. 煤粉氮的\n转化研究[J]", "煤粉氮的转化研究") == "煤粉氮的转化研究"
    path = tmp_path / "paper.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((60, 50), text, fontname="china-s")
        doc.save(path)
    monkeypatch.setattr(citation, "fetch_metadata", lambda *_: {
        "title": ["万方数据知识服务平台"], "author": [{"family": "无"}], "year": 2014,
    })
    result = {"source": "CNJournal", "file": str(path)}
    sources._auto_rename(result, "10.3969/test", {})
    assert result["title"] == title and "庄国霖2014_" in result["file"]


def test_chinese_crossref_name_order(monkeypatch):
    item = {"DOI": "10.12677/test", "title": ["煤粉燃烧"], "author": [{"family": "李", "given": "甲乙"}]}
    response = Mock(status_code=200, json=Mock(return_value={"message": {"items": [item]}}))
    monkeypatch.setattr(search, "_plain_session", lambda: Mock(get=Mock(return_value=response)))
    assert search._search_crossref("煤粉燃烧")[0]["authors"] == ["李甲乙"]


def test_public_queue_roundtrip(tmp_path):
    from scansci_pdf.paperlist import parse_paper_list

    settings = {"cache_dir": str(tmp_path)}
    url = "https://pdf.hanspub.org/fixture.pdf"
    path = tmp_path / "papers.txt"
    path.write_text(f"# identifier\tchannel\toa_url\n10.12677/test\tauto\t{url}\n煤焦燃烧过程中的氮转化\n",
                    encoding="utf-8")
    entries = parse_paper_list(str(path))
    assert entries[0].doi == "10.12677/test" and entries[1].title == "煤焦燃烧过程中的氮转化"
    cn.remember_queue_links([e.raw for e in entries], settings)
    assert cn.reference_for("10.12677/TEST", settings)["pdf_url"] == url
    cn.remember_queue_links(["10.12677/test\tauto\thttps://localhost/fixture.pdf"], settings)
    assert cn.reference_for("10.12677/test", settings)["pdf_url"] == url


def test_chinese_title_resolution_does_not_guess_between_editions(monkeypatch):
    from scansci_pdf.resolver import resolve_title_to_doi

    title = "煤焦燃烧过程中的氮转化"
    monkeypatch.setattr(scholar, "_search_openalex", lambda *a: [{"title": title, "doi": "10.1234/b"}])
    monkeypatch.setattr(scholar, "_search_crossref", lambda *a, **k: [{"title": title, "doi": "10.1234/a"}])
    assert resolve_title_to_doi(title, {}) is None
    monkeypatch.setattr(scholar, "_search_openalex", lambda *a: [])
    assert resolve_title_to_doi(title, {}) == "10.1234/a"


def test_exported_tsv_preserves_oa_link_and_title_only_rows(tmp_path):
    from scansci_pdf.paperlist import parse_paper_list
    from scansci_pdf.pipeline import QueueEntry, write_queue

    url = "https://castjournals.cast.org.cn/joweb/rlfd/CN/PDF/123"
    path = write_queue([QueueEntry(identifier="10.3969/abc", oa_url=url)], tmp_path / "检索结果.tsv")
    entries = parse_paper_list(path)
    settings = {"cache_dir": str(tmp_path)}
    cn.remember_queue_links([e.raw for e in entries], settings)
    assert cn.reference_for("10.3969/abc", settings)["pdf_url"] == url

    path.write_text("题名\tDOI\n煤焦燃烧过程中氮转化的试验研究\t\n", encoding="utf-8")
    entry, = parse_paper_list(path)
    assert not entry.doi and entry.title == "煤焦燃烧过程中氮转化的试验研究"


def test_chinese_supplement_and_cross_call_manual_links(monkeypatch, tmp_path):
    cfg = {"cache_dir": str(tmp_path), "download_strategy": "oa_grey", "scihub_enabled": True}
    doi = "10.13225/j.cnki.jccs.2025.0100"
    title = "焦炭氮转化的试验研究"
    monkeypatch.setattr(scholar, "load_config", cfg.copy)
    monkeypatch.setattr(scholar, "_search_openalex", lambda *a, **kw: [])
    monkeypatch.setattr(scholar, "_search_crossref", lambda *a, **kw: [])
    monkeypatch.setattr(scholar, "_search_ncpssd", lambda *a: [
        {"title": title, "year": 2025, "doi": doi.upper(), "source": "ncpssd"},
    ])
    monkeypatch.setattr(scholar, "_google_scholar", lambda *a: ("ok", [
        {"title": title, "year": 2025, "doi": "", "source": "google_scholar",
         "url": "https://mtxb.com.cn/article/pdf/preview/" + doi + ".pdf"},
        {"title": "煤焦氮转化的后续实验", "year": 2023, "doi": "", "source": "google_scholar", "url": ""},
    ]))
    monkeypatch.setattr(cn, "search_public", lambda *a: ("ok", []))
    report = scholar.search_with_google_scholar("焦炭氮转化")
    assert report["unique_dois"] == 1 and report["duplicates_merged"] == 1
    assert report["scholar_dois_resolved"] == 1
    assert report["unresolved_chinese"][0]["search_url"].startswith("https://scholar.google.com/")
    assert "CNJournal" in dict((name, fn) for fn, name in sources._build_free_sources(doi, cfg))
    handoff = sources._manual_download(doi, cfg)
    assert handoff["title"] == title and handoff["journal_url"].endswith(doi)
    assert handoff["database_url"] == "https://link.cnki.net/doi/" + doi
    assert handoff["pdf_url"].endswith(doi + ".pdf")
    sources._write_download_results([handoff], tmp_path)
    report = json.loads((tmp_path / "download_results.json").read_text(encoding="utf-8"))
    assert report["entries"][0]["database_url"] == handoff["database_url"]
    cfg["cn_journal_direct"] = False
    assert all(name != "CNJournal" for _, name in sources._build_free_sources(doi, cfg))


@pytest.mark.parametrize("printed,success", [("10.3969/test", True), ("10.3969/test-other", False)])
def test_journal_download_validates_identity_before_publishing(monkeypatch, tmp_path, printed, success):
    cfg = {"cache_dir": str(tmp_path)}
    doi = "10.3969/test"
    link = "https://castjournals.cast.org.cn/joweb/rlfd/CN/PDF/123"
    cn.remember_records([{"title": "焦炭氮转化", "doi": doi, "pdf_url": link}], cfg)
    with pymupdf.open() as doc:
        doc.new_page().insert_text((60, 40), "DOI: " + printed)
        doc.new_page().insert_text((60, 40), "Second page")
        content = doc.tobytes()
    response = Mock(status_code=200, url=link, headers={"Content-Type": "application/pdf"})
    response.iter_content.return_value = [content]
    monkeypatch.setattr(cn_journal, "_session", lambda cfg: Mock(get=Mock(return_value=response)))
    monkeypatch.setattr(cn_journal, "resolve_chinese_doi", lambda *a: Mock(landing_url="", urls=[], title=""))
    path = tmp_path / "paper.pdf"
    result = cn_journal.try_cn_journal_direct(doi, path, cfg)
    assert bool(result) is success and path.exists() is success
    assert not list(tmp_path.glob("*.part"))
