"""Centralized Python terminal logging for background scan, hash, and encode operations."""

from __future__ import annotations

import logging
import sys

LOG_NAME = "smart_cleaner"


def setup_logging(debug: bool = True) -> logging.Logger:
    logger = logging.getLogger(LOG_NAME)
    level = logging.DEBUG if debug else logging.INFO
    logger.setLevel(level)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
        logger.addHandler(handler)
    else:
        for h in logger.handlers:
            h.setLevel(level)
    logger.propagate = False
    return logger


def get_logger() -> logging.Logger:
    logger = logging.getLogger(LOG_NAME)
    if not logger.handlers:
        return setup_logging(True)
    return logger
