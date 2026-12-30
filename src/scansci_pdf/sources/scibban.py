"""Best-effort DOI URL matching the SciBban links embedded by mirrors."""

from __future__ import annotations
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..pdf_utils import download_pdf, fail


def try_scibban(doi: str, output_path: Path, config: dict[str, Any],
                use_tor: bool = False) -> dict[str, Any] | None:
    if not config.get("scihub_enabled", True) or config.get("download_strategy") in {"legal_only", "scihub_only"}:
        return None
    url = f"https://sci.bban.top/pdf/{quote(doi.lower(), safe='/')}.pdf"
    result = download_pdf(url, output_path, config, "SciBban", use_tor=use_tor)
    if not result:
        return fail(doi, "SciBban: no downloadable PDF at direct URL", error_type="scibban_failed")
    result.update(doi=doi, identifier=doi)
    return result
