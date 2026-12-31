<div align="center">
  <img src="./assets/brand/scansci-pdf-icon.png" alt="ScanSci PDF" width="96" />
  <h1>ScanSci PDF</h1>

  <a href="https://github.com/chenred32/scansci-pdf"><img alt="chenred32/scansci-pdf" src="https://img.shields.io/badge/GitHub-chenred32%2Fscansci--pdf-24292f?style=flat-square" /></a>
  <a href="./LICENSE"><img alt="License" src="https://img.shields.io/badge/license-MIT-0F766E?style=flat-square" /></a>

  不用懂代码，也不用记命令。把论文题目、链接或清单交给 Agent，它帮你找、帮你下、帮你整理。
</div>

<p align="center">
  <a href="#这是什么">这是什么</a> ·
  <a href="#能做什么">能做什么</a> ·
  <a href="#开始使用">开始使用</a> ·
  <a href="#你会得到什么">你会得到什么</a> ·
  <a href="#使用边界">使用边界</a> ·
  <a href="#进阶参考">进阶参考</a>
</p>

## 这个分支的改动

本版本由 [chenred32](https://github.com/chenred32/scansci-pdf) 独立维护，基于 Rimagination 的 ScanSci PDF。请按[开始使用](#开始使用)安装本仓库的 `main` 分支。PyPI 同名包和历史 Release 可能不包含这里的最新改动。

- 新配置默认使用 `oa_grey`，先查开放全文，未命中时尝试已启用的 Sci-Hub、LibGen 和 SciBban 直链。Sci-Hub 和 LibGen 在剩余时间内依次补入候选镜像，每篇分别最多同时尝试 3 个和 2 个。命中有效 PDF 后停止补入，失败时返回 DOI 链接及渠道诊断。已有配置保留原下载策略和自定义镜像列表。
- 灰色批量下载（`oa_grey` / `scihub_only` / `grey_only`）默认将并发上限控制在 `grey_batch_workers=4`（非零错峰间隔至少 `0.8s`），并对 `sci-hub.*`、`libgen.*`、`sci.bban.top` 等镜像与 PDF CDN 施加每主机并发上限 `2`（覆盖带 Cookie 的 PDF 下载路径）。纯 HTTP 镜像竞速使用独立短生命周期线程池，避免批量任务在浏览器常驻池上排队饥饿；`http_404` / `not_in_library` 仅计为未收录，不再累加镜像失败计数；被拒的预览或异常 PDF 会回报具体页数与大小；批量末尾对瞬时超时/限流故障自动执行一次串行冷却重试（可通过 `batch_transient_retry=false` 关闭）。
- MCP 单篇下载支持 `use_cache=false`，可跳过本地 PDF 和索引读取。指定 `strategy="scihub_only"` 时仅复用来源为 Sci-Hub 的文件。检查 `cached` 和 `source_failures` 可区分历史命中、验证页和网络故障。
- 支持中文期刊官网全文核验、TSV 队列导入、可选的 Google Scholar 补检和已授权的 CARSI 会话复用。详见[技术参考](docs/REFERENCE.md)。

## 这是什么

**ScanSci PDF 是面向 AI Agent 的学术文献获取与发现工具。**给它 DOI、arXiv ID、文章链接、文献清单，或一个研究问题；它会按当前配置查找候选来源，并尝试获取可访问的文献，把结果整理为 PDF、引用和附件。

它提供 Agent Skill / 插件、MCP Server 和 CLI 三种入口。你可以直接用自然语言提出任务，也可以把命令接入脚本或批处理流程。

> 不知道 DOI 也没关系，直接发论文标题或链接即可。

### 适合谁

- 需要获取单篇论文或处理整份文献清单的学生、研究者和实验室。
- 希望把论文检索、下载和归档接入 AI Agent 工作流的人。
- 需要机构通道、中文文献、引用导出或综述证据整理的人。

如果你只需要 PDF 阅读器、文献管理器或扫描件 OCR，请选择对应的专用工具；ScanSci PDF 不内置 OCR。

## 能做什么

| 任务 | 输入示例 | 结果 |
|---|---|---|
| **单篇获取** | DOI、arXiv ID 或文章 URL | 按“作者_年份_标题”命名的论文文件，并可导出引用。 |
| **批量处理** | xlsx、csv、bib、APA、txt 等清单 | 去重、补全元数据、分批处理，并生成成功 / 失败结果清单。 |
| **检索与发现** | 关键词、作者或研究问题 | 合并 OpenAlex、Crossref、Semantic Scholar、NCPSSD 等结果；可先准备队列再确认。 |
| **机构与中文来源** | 学校权限或中文论文信息 | 可用通道包括 WebVPN、CARSI、EZProxy、期刊官网、知网、万方、维普等。 |
| **整理与取证** | 引用、附件或原文证据需求 | BibTeX / RIS / EndNote、补充材料、Markdown；Sciverse 语义证据为可选能力。 |

批量任务可以先分类哪些能直接获取、哪些需要机构权限。下载失败时会返回渠道失败原因和下一步建议。

## 开始使用

### 安装和自检

使用 **Python 3.11 或更高版本**，建议先激活一个新的虚拟环境。以下命令直接安装 [chenred32/scansci-pdf](https://github.com/chenred32/scansci-pdf) 的 `main` 分支，无需安装 Git。

<details>
<summary>如何创建和激活虚拟环境</summary>

首次使用可运行 `python -m venv .venv` 创建环境。在 Windows 上的 PowerShell 中执行 `.\.venv\Scripts\Activate.ps1` 激活，macOS 或 Linux 的 Bash、Zsh 用户执行 `source .venv/bin/activate`。

</details>

```bash
python -m pip install "https://github.com/chenred32/scansci-pdf/archive/refs/heads/main.zip"
scansci-pdf check
```

用一篇开放论文测试下载，结果保存在当前目录下的 `papers` 文件夹。

```bash
scansci-pdf get 10.1371/journal.pone.0000308 --strategy legal_only --output papers
```

需要先检索再批量获取时，可在同一环境安装 [ScanSci Find](https://github.com/chenred32/scansci-find#一分钟开始)，按[联用示例](https://github.com/chenred32/scansci-find#结果文件)生成并检查文献清单。

### 将下载结果写回 ScanSci Find

如果 Find 的检索目录是 `runs/heat`，先检查其中的 `oa_manifest.json`，只保留有权访问的条目，再运行以下命令。

```bash
scansci-pdf manifest runs/heat/oa_manifest.json --output runs/heat/pdfs
scansci-find reconcile runs/heat --results runs/heat/pdfs/download_results.json
```

已有 `manifest` 或 `batch` 生成的 `download_results.json` 时，只需执行第二行并替换路径。Find 会原位更新匹配的候选文献。可在 `runs/heat/reconcile_report.json` 核对匹配数和成功数。

### 接入 Agent 或 MCP

也可以把下面的安装请求发给 Agent。

```text
请从 https://github.com/chenred32/scansci-pdf 的 main 分支安装 ScanSci PDF。
运行 scansci-pdf check，使用这个环境里的 scansci-pdf run 接入 MCP，并验证连接。
```

手动配置时选择 stdio，启动命令填 `scansci-pdf`，参数填 `["run"]`。客户端找不到命令时，请填写虚拟环境中该程序的完整路径。API Key 和机构登录信息由使用者在自己的设备上配置。

- [MCP 配置和可选依赖](docs/REFERENCE.md#快速开始)
- [DeepSeek Harness](dsh-plugin/README.md) · [Qoder](qoder-plugin/README.md) · [ZCode](zcode-plugin/README.md)

## 你会得到什么

- **PDF：**默认按“作者_年份_标题”整理。
- **引用：**BibTeX、RIS、EndNote；可推送 Zotero。
- **附件：**需要时获取论文补充材料。
- **批量结果：**成功 / 失败清单及来源诊断信息。
- **可选 Markdown：**将有文本层的 PDF 转成便于阅读和检索的文本。

## 使用边界

- 付费墙全文需要你自己的学校账号、机构网络或其他授权；没有合法开放副本时，工具无法凭空获取。
- 默认配置可能包含灰色来源候选；来源是否可用还受宿主策略和本机配置影响。请确认目标文献的访问授权。
- 只使用合法开放和机构来源时，可明确要求“只用合法来源”，或运行 `scansci-pdf config-cmd download_strategy legal_only`。
- 扫描版 PDF 可能没有文本层；本工具不负责 OCR。
- 没有明确下载请求时，不会自动批量下载；检索结果可先确认再保存。

## 进阶参考

- [完整技术参考](docs/REFERENCE.md)：客户端配置、数据源、机构通道与排障。
- [反爬与镜像维护手册](docs/PLAYBOOK.md)：维护者与高级用户参考。
- [源码和更新记录](https://github.com/chenred32/scansci-pdf/commits/main/)。
- 许可证：[MIT](LICENSE)。
