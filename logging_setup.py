"""
Central logging for the HeyGen agent.

Why this exists: every step used to `print(..., flush=True)` on every line. With
parallel decks all flushing to the (Streamlit-captured) console, runs got
progressively slower and nothing was persisted. This module routes all step
messages to a single process-wide ROTATING file handler (fast, size-capped,
thread-safe via the stdlib logging lock) and keeps the console quiet by default.

The live per-deck progress in the UI is unaffected — that is driven separately
by the `on_status` callback, not by these log records.

Usage:
    from logging_setup import get_logger
    log = get_logger()
    log.info("[deck.pptx] Step 1: uploading")
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import threading
from pathlib import Path

import config

_LOCK = threading.Lock()
_LOGGER_NAME = "heygen_agent"
_configured = False


def _level(name: str, default: int) -> int:
    return getattr(logging, str(name).upper(), default)


class LineCappedFileHandler(logging.FileHandler):
    """Keep exactly ONE log file capped by LINE COUNT.

    Once the file grows past `max_lines`, the OLDEST lines are dropped in place
    (keep the most recent ~keep_ratio), so it never balloons to thousands of
    lines and no .1/.2/.N backups ever accumulate. Trimming to a lower watermark
    (not exactly max_lines) means we rewrite the file only occasionally rather
    than on every line past the cap. Runs under the handler lock, so it's safe
    with parallel worker threads.
    """

    def __init__(self, filename, max_lines=500, keep_ratio=0.6, encoding="utf-8"):
        super().__init__(filename, mode="a", encoding=encoding, delay=True)
        self.max_lines = max(1, int(max_lines))
        self.keep = max(1, int(self.max_lines * keep_ratio))
        self._count = self._count_existing()

    def _count_existing(self) -> int:
        try:
            with open(self.baseFilename, "r", encoding="utf-8", errors="replace") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def emit(self, record):
        super().emit(record)
        self._count += 1
        if self._count > self.max_lines:
            self._trim()

    def _trim(self):
        try:
            if self.stream:                    # release the append handle
                self.stream.close()
                self.stream = None
            with open(self.baseFilename, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            tail = lines[-self.keep:]
            with open(self.baseFilename, "w", encoding="utf-8") as f:
                f.write(f"--- [log refreshed: kept most recent {len(tail)} lines] ---\n")
                f.writelines(tail)
            self._count = len(tail) + 1
        except OSError:
            try:                               # last resort: start fresh
                open(self.baseFilename, "w", encoding="utf-8").close()
                self._count = 0
            except OSError:
                pass
        # stream left as None; the next emit reopens it in append mode.


def _configure() -> logging.Logger:
    """Configure the shared logger exactly once (idempotent, thread-safe)."""
    global _configured
    logger = logging.getLogger(_LOGGER_NAME)
    if _configured:
        return logger
    with _LOCK:
        if _configured:                       # re-check inside the lock
            return logger

        # Streamlit can reload this module while preserving logging's global
        # Logger object. In that case the module flag resets but the old file
        # and console handlers remain, causing every line to be emitted twice.
        # This logger is private to the app, so replace its handlers atomically.
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

        logger.setLevel(logging.DEBUG)        # handlers do the real filtering
        logger.propagate = False              # don't double-log via root

        fmt = logging.Formatter(
            "%(asctime)s %(levelname)-7s %(threadName)-14s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Single capped file — the primary sink (trims oldest lines in place).
        try:
            log_dir = Path(os.path.expanduser(config.LOG_DIR))
            log_dir.mkdir(parents=True, exist_ok=True)
            fh = LineCappedFileHandler(
                str(log_dir / config.LOG_FILE),
                max_lines=config.LOG_MAX_LINES,
            )
            fh.setLevel(_level(config.LOG_LEVEL, logging.INFO))
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except Exception as e:                # never let logging break a run
            logging.getLogger().warning("file logging disabled: %s", e)

        # Console handler — off the hot path: WARNING+ by default so long
        # parallel runs don't spend time flushing INFO lines to stdout.
        if config.LOG_TO_CONSOLE:
            ch = logging.StreamHandler()
            ch.setLevel(_level(config.LOG_CONSOLE_LEVEL, logging.WARNING))
            ch.setFormatter(fmt)
            logger.addHandler(ch)

        _configured = True
    return logger


def get_logger() -> logging.Logger:
    """Return the shared, configured HeyGen logger."""
    return _configure()


def log_path() -> str:
    """Absolute path of the current (active) log file, for surfacing in the UI."""
    return str(Path(os.path.expanduser(config.LOG_DIR)) / config.LOG_FILE)
