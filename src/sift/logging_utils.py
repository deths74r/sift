"""Structured JSON logging strictly to stderr and/or state log file (never stdout)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sift.paths import ensure_private_dir, set_private_file_permissions


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extra = getattr(record, "sift_extra", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(
    log_file: Path | None = None,
    level: str = "INFO",
    stderr: bool = True,
) -> logging.Logger:
    """Configure the `sift` logger hierarchy strictly without touching stdout."""
    logger = logging.getLogger("sift")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    # Clear existing handlers to avoid duplicates on re-init
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = JsonLogFormatter()
    if stderr and sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(formatter)
        logger.addHandler(sh)

    if log_file is not None:
        ensure_private_dir(log_file.parent)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        set_private_file_permissions(log_file)
        fh.setFormatter(formatter)
        logger.addHandler(fh)

    return logger


def log_event(logger: logging.Logger, level: int, message: str, **fields: Any) -> None:
    logger.log(level, message, extra={"sift_extra": fields})
