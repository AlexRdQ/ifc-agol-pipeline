"""Logging: one file per run (``logs_root/ifc_to_slpk_<run id>.log``, shared by the worker processes) + console.

Entry points call :func:`setup_logging` once; modules just use ``get_logger(__name__)``.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

FORMAT = "%(asctime)s | %(levelname)-8s | run=%(run_id)s | mode=%(run_type)s | %(name)s | %(message)s"
KEEP_RUN_LOGS = 30
_configured = False


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


def setup_logging(level: Optional[str] = None) -> None:
    global _configured
    if _configured:
        return
    _configured = True
    from config.config import get_settings

    run_id = os.getenv("PIPELINE_RUN_ID") or ""
    run_type = os.getenv("PIPELINE_RUN_TYPE") or "-"
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        log_dir = get_settings().paths.logs_root
        log_dir.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_dir / (f"ifc_to_slpk_{run_id}.log" if run_id else "ifc_to_slpk_pipeline.log"),
                                            encoding="utf-8"))
        if run_id:
            for stale in sorted(log_dir.glob("ifc_to_slpk_*.log"), key=os.path.getmtime, reverse=True)[KEEP_RUN_LOGS:]:
                stale.unlink(missing_ok=True)
    except Exception as exc:  # console logging still works
        logging.getLogger(__name__).warning("File logging disabled: %s", exc)

    def add_context(record: logging.LogRecord) -> bool:
        record.run_id, record.run_type = run_id or "-", run_type
        return True

    for handler in handlers:
        handler.setFormatter(logging.Formatter(FORMAT))
        handler.addFilter(add_context)
    logging.basicConfig(level=getattr(logging, (level or "INFO").upper(), logging.INFO), handlers=handlers, force=True)
    for noisy in ("urllib3", "requests_ntlm", "arcgis"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
