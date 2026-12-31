"""Bounded mirror failover with isolated files and first-valid-PDF selection."""

from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import uuid4

from ..pdf_utils import describe_pdf_rejection, is_pdf_file, is_suspicious_pdf

_CONTENT_MISS_NOTES = frozenset({"http_404", "not_in_library"})


def race_mirrors(
    mirrors: list[str], output_path: Path, config: dict[str, Any],
    pool: ThreadPoolExecutor, width: int, deadline: float,
    attempt: Callable[[str, Path, list[str]], dict[str, Any] | None],
    record: Callable[[str, bool], None] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Refill free slots after misses. Never let a late worker write the winner."""
    from . import _remove_source_output

    pending = {}
    queue = iter(enumerate(mirrors))
    reasons: dict[str, str] = {}
    token = uuid4().hex[:12]
    stop = config.get("_mirror_stop")

    def record_attempt(mirror: str, ok: bool) -> None:
        if record:
            try:
                record(mirror, ok)
            except Exception as exc:
                # A busy stats database must not discard a completed download.
                from ..log import get_logger
                get_logger().warning("Mirror stats unavailable: %s", type(exc).__name__)

    try:
        while time.monotonic() < deadline and not (stop and stop.is_set()):
            while len(pending) < width:
                item = next(queue, None)
                if item is None:
                    break
                index, mirror = item
                path = output_path.with_name(f".mirror_{token}_{index}.pdf")
                notes: list[str] = []
                future = pool.submit(attempt, mirror, path, notes)
                pending[future] = (mirror, path, notes)
            if not pending:
                break
            done, _ = wait(pending, timeout=min(0.5, max(0, deadline - time.monotonic())),
                           return_when=FIRST_COMPLETED)
            for future in done:
                mirror, path, notes = pending.pop(future)
                try:
                    result = future.result()
                    if result and result.get("success"):
                        if is_pdf_file(path) and not is_suspicious_pdf(path):
                            path.replace(output_path)
                            result["file"] = str(output_path)
                            record_attempt(mirror, True)
                            return result, ""
                        notes.append(describe_pdf_rejection(path))
                except Exception as exc:
                    notes.append(type(exc).__name__)
                finally:
                    _remove_source_output(path)
                reasons[mirror] = ", ".join(notes) or "no_result"
                is_content_miss = bool(notes) and all(n in _CONTENT_MISS_NOTES for n in notes)
                if not is_content_miss:
                    record_attempt(mirror, False)
    finally:
        for future, (mirror, path, _) in pending.items():
            future.cancel()
            future.add_done_callback(lambda _, p=path: _remove_source_output(p))
            reasons[mirror] = "timeout_or_cancelled"
    summary = [f"{urlsplit(m).hostname}: {reasons[m]}" for m in mirrors if m in reasons]
    if len(reasons) < len(mirrors):
        summary.append(f"{len(mirrors) - len(reasons)} not started (time limit or cancellation)")
    return None, "; ".join(summary) or "no available mirrors"
