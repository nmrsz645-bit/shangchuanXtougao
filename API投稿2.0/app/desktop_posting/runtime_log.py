import logging
import stat
import time
from datetime import date
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


RETENTION_SECONDS = 72 * 60 * 60


def cleanup_logs(base_dir, now=None):
    cutoff = (time.time() if now is None else now) - RETENTION_SECONDS
    logs_dir = Path(base_dir).absolute() / "logs"
    try:
        for parent in (logs_dir, *logs_dir.parents):
            info = parent.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return
        for path in logs_dir.glob("worker.log.????-??-??"):
            try:
                # Only the daily archives created by TimedRotatingFileHandler.
                day = path.name.removeprefix("worker.log.")
                if date.fromisoformat(day).isoformat() != day:
                    continue
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mtime >= cutoff
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    continue
                current = path.lstat()
                if current == info and current.st_mtime_ns == info.st_mtime_ns:
                    path.unlink()
            except (OSError, ValueError):
                # A locked archive can wait until the next hourly pass.
                continue
    except OSError:
        return


def get_logger(base_dir, now=None):
    base_dir = Path(base_dir)
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    cleanup_logs(base_dir, now=now)
    log_path = logs_dir / "worker.log"
    logger = logging.getLogger(f"desktop_posting.{base_dir.resolve()}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if any(isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == log_path for handler in logger.handlers):
        return logger
    handler = TimedRotatingFileHandler(log_path, when="midnight", interval=1, backupCount=0, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger
