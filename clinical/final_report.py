"""
clinical/final_report.py
────────────────────────
RPT-01 (founder decision): the FINAL signed report is generated SERVER-SIDE, after sign-off, from the canonical content the
server holds, and the exact bytes are stored with their SHA-256 (`report_final_artifacts`, migration 0019).

This module is the clinical service's only contact with the report stack. It runs the renderer (`geper/report/final_render_cli.py`)
in a SEPARATE PROCESS, so this package imports nothing from `geper/` and a rendering fault cannot take the service down. The
renderer needs the geper tree and its dependencies (the full clinical image has them; the slim image does not, and reports
"unavailable" instead of failing late).

`render_final_report(payload) -> RenderedFinalReport` is the seam: tests substitute it, production uses this implementation.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional

GEPER_ROOT_ENV = "GEPER_REPORT_ROOT"
RENDER_TIMEOUT_SECONDS = 180
_MODULE = "report.final_render_cli"


class FinalReportRendererUnavailable(RuntimeError):
    """The renderer cannot run here (no geper tree, or the process cannot start)."""


class FinalReportRenderFailed(RuntimeError):
    """The renderer ran and failed (or timed out). Nothing was stored."""


@dataclasses.dataclass(frozen=True)
class RenderedFinalReport:
    results_json: bytes
    full_pdf: bytes
    short_pdf: bytes
    content_hash: str
    renderer_version: str


def geper_root() -> Optional[pathlib.Path]:
    configured = os.environ.get(GEPER_ROOT_ENV)
    root = pathlib.Path(configured) if configured else pathlib.Path(__file__).resolve().parents[1] / "geper"
    return root if (root / "report" / "final_render_cli.py").is_file() else None


def _json_default(value: Any) -> Any:
    """ISO 8601 for dates and times (what the HTTP revision route has always served), plain text for anything else (UUIDs)."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)


def renderer_available() -> bool:
    return geper_root() is not None


def render_final_report(payload: Dict[str, Any]) -> RenderedFinalReport:
    root = geper_root()
    if root is None:
        raise FinalReportRendererUnavailable(
            f"the report renderer is not installed with this service (set {GEPER_ROOT_ENV} or use the full image)"
        )
    with tempfile.TemporaryDirectory(prefix="final-report-") as work:
        input_path = os.path.join(work, "input.json")
        out_dir = os.path.join(work, "out")
        with open(input_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, default=_json_default)
        # The report stack's logger creates `<cwd>/logs` at import and does not survive a read-only filesystem. The hardened clinical
        # container has exactly that (read-only root, tmpfs only on /tmp), so the renderer's log directory is this render's own
        # temporary directory: writable, private to the render, and gone with it (nothing about the report is left in a log file).
        env = dict(
            os.environ,
            # the geper root, plus the repository root when the shared package sits there (the unified report imports `shared`)
            PYTHONPATH=os.pathsep.join(
                [str(root)] + ([str(root.parent)] if (root.parent / "shared").is_dir() else [])
            ),
            PYTHONDONTWRITEBYTECODE="1",
            GEPER_LOG_DIR=os.path.join(work, "logs"),
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-m", _MODULE, input_path, out_dir],
                cwd=str(root),
                env=env,
                capture_output=True,
                timeout=RENDER_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise FinalReportRenderFailed(f"the renderer did not finish within {RENDER_TIMEOUT_SECONDS}s") from exc
        except OSError as exc:
            raise FinalReportRendererUnavailable(
                f"the renderer process could not be started: {type(exc).__name__}"
            ) from exc
        if proc.returncode != 0:
            # the tail of stderr names the fault without echoing the payload (which carries the document)
            tail = proc.stderr.decode("utf-8", errors="replace")[-300:]
            raise FinalReportRenderFailed(f"the renderer exited with code {proc.returncode}: {tail}")
        try:
            with open(os.path.join(out_dir, "render_meta.json"), "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            files = {}
            for name in ("signed_results.json", "full.pdf", "short.pdf"):
                with open(os.path.join(out_dir, name), "rb") as fh:
                    files[name] = fh.read()
        except (OSError, ValueError) as exc:
            raise FinalReportRenderFailed(f"the renderer did not produce its outputs: {type(exc).__name__}") from exc
    if not files["full.pdf"].startswith(b"%PDF") or not files["short.pdf"].startswith(b"%PDF"):
        raise FinalReportRenderFailed("the renderer produced a file that is not a PDF")
    return RenderedFinalReport(
        results_json=files["signed_results.json"],
        full_pdf=files["full.pdf"],
        short_pdf=files["short.pdf"],
        content_hash=str(meta.get("content_hash")),
        renderer_version=f"final_render_cli/content_hash_v{meta.get('content_hash_version')}",
    )
