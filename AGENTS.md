# Repository Guidelines

## Project Structure

ScanSci PDF is a Python 3.11+ CLI and MCP server for literature search, citation export, and paper retrieval.

- In `src/scansci_pdf/`, `main.py` defines commands and `server.py` exposes MCP tools. Share logic through `search.py`, `resolver.py`, and `pipeline.py`.
- Within that package, `sources/` holds retrieval providers, `data/` holds JSON catalogs, and `_core/` holds optional Cython extensions.
- At the root, use `tests/` for regression tests, `benchmarks/` for evaluations, and `assets/brand/` for artwork.

## Development and Build Commands

Run commands from the repository root in a virtual environment.

| Command | Purpose |
| --- | --- |
| `python -m pip install -e ".[dev]"` | Install the editable package and pytest. |
| `scansci-pdf check` | Inspect dependency and service configuration. |
| `scansci-pdf run` | Start MCP over stdio. Add `--mode streamable_http` for HTTP. |
| `python -m pytest tests/test_mcp_surface.py -q` | Check tool names, descriptions, and dispatch. |
| `python -m pytest tests/ -v --tb=short` | Run the CI test suite. |
| `python -m build` | Build source and wheel distributions in `dist/`. Requires the `build` package. |

## Coding Style

Use four spaces, type annotations, `snake_case` functions and modules, `PascalCase` classes, and `UPPER_CASE` constants. Prefix MCP tools with `scansci_pdf_`. Match surrounding formatting and run `git diff --check`. Reserve stdout for MCP messages in stdio mode.

## Testing

Name tests `tests/test_<feature>.py` and functions `test_<behavior>`. Use pytest fixtures, mocked network responses, and `tmp_path`. Set `SCANSCI_PDF_DATA_DIR` before importing the package to isolate configuration and caches.

CI tests Python 3.11–3.13 on Linux, Windows, and macOS using `.[dev,vpnsci,fast,camoufox,patchright]`. Add regression tests for changed behavior. For live downloads, verify PDF identity, completeness, filename, source, and cache status.

## Commits and Pull Requests

Use short imperative subjects with a type and optional scope, such as `fix(resolver): preserve unresolved titles`. Describe the behavior change, link related issues, and report test results. Include sample CLI output or MCP responses for interface changes.

Keep tool names and access rules aligned across `.mcp.json`, `skill/SKILL.md`, `skills/`, and affected adapters (`.claude/`, `.codex-plugin/`, `zcode-plugin/`, `dsh-plugin/`). Check generated Qoder files with `node qoder-plugin/scripts/sync-skills.mjs --check`.

## Retrieval and Security

Honor `legal_only` and `scihub_enabled=false` across retries and batches. Report the actual download source. Use the browser opened by `scansci_pdf_login` for institutional authentication. Keep keys, cookies, proxy credentials, and institution details private. Read `docs/PLAYBOOK.md` before changing anti-bot, mirror, or sniffing code.
