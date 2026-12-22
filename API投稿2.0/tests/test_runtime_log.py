import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


class RuntimeLogTests(unittest.TestCase):
    def test_cleanup_removes_only_logs_older_than_72_hours(self):
        from desktop_posting.runtime_log import cleanup_logs

        with tempfile.TemporaryDirectory() as temp_dir:
            logs_dir = Path(temp_dir) / "logs"
            logs_dir.mkdir()
            expired = logs_dir / "worker.log.2026-01-01"
            retained = logs_dir / "worker.log.2026-01-02"
            expired.write_text("old", encoding="utf-8")
            retained.write_text("new", encoding="utf-8")
            now = time.time()
            os.utime(expired, (now - 72 * 3600 - 1, now - 72 * 3600 - 1))
            os.utime(retained, (now - 72 * 3600 + 1, now - 72 * 3600 + 1))

            cleanup_logs(Path(temp_dir), now=now)

            self.assertFalse(expired.exists())
            self.assertTrue(retained.exists())

    def test_cleanup_protects_current_unrelated_and_exactly_72_hour_files(self):
        from desktop_posting.runtime_log import cleanup_logs

        with tempfile.TemporaryDirectory() as temp_dir:
            logs = Path(temp_dir) / "logs"
            logs.mkdir()
            now = int(time.time())
            for name in ("worker.log", "notes.log", "worker.log.2025-02-30",
                         "worker.log.2025-01-12.mp4", "worker.log.2025-01-12"):
                path = logs / name
                path.write_text("keep", encoding="utf-8")
                stamp = now - (72 if name == "worker.log.2025-01-12" else 96) * 3600
                os.utime(path, (stamp, stamp))
            cleanup_logs(temp_dir, now=now)
            self.assertEqual(len(list(logs.iterdir())), 5)

    def test_cleanup_continues_after_locked_file_and_reschedules_when_idle(self):
        from desktop_posting.desktop_app import DesktopApp

        with tempfile.TemporaryDirectory() as temp_dir:
            app = DesktopApp.__new__(DesktopApp)
            app.base_dir = Path(temp_dir)
            app.root = Mock()
            logs = app.base_dir / "logs"
            logs.mkdir()
            locked, old = logs / "worker.log.2025-01-01", logs / "worker.log.2025-01-02"
            for path in (locked, old):
                path.touch()
                os.utime(path, (1, 1))
            unlink = Path.unlink

            def guarded_unlink(path):
                if path == locked:
                    raise PermissionError("busy")
                unlink(path)

            with patch.object(Path, "unlink", guarded_unlink):
                app._cleanup_logs()
            self.assertTrue(locked.exists())
            self.assertFalse(old.exists())
            app.root.after.assert_called_once_with(3_600_000, app._cleanup_logs)
            app.root.after.call_args.args[1]()
            self.assertFalse(locked.exists())

    def test_rotating_archive_is_checked_again_before_removal(self):
        from desktop_posting.runtime_log import cleanup_logs

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "logs" / "worker.log.2025-01-01"
            path.parent.mkdir()
            path.touch()
            os.utime(path, (1, 1))
            lstat = Path.lstat

            def rotate(candidate):
                info = lstat(candidate)
                if candidate == path and info.st_size == 0:
                    candidate.write_bytes(b"recent")
                return info

            with patch.object(Path, "lstat", rotate):
                cleanup_logs(temp_dir)
            self.assertEqual(path.read_bytes(), b"recent")

    def test_runtime_logger_writes_to_local_log_file(self):
        from desktop_posting.runtime_log import get_logger

        with tempfile.TemporaryDirectory() as temp_dir:
            logger = get_logger(Path(temp_dir), now=0)
            logger.info("worker_result=posted")
            for handler in logger.handlers:
                handler.flush()
            files = list((Path(temp_dir) / "logs").glob("*.log"))
            self.assertEqual(1, len(files))
            self.assertIn("worker_result=posted", files[0].read_text(encoding="utf-8"))
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


if __name__ == "__main__":
    unittest.main()
