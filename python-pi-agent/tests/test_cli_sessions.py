"""CLI session ID, path-containment, JSONL file, and lock contracts."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pi_agent_py.cli.errors import CliStorageError, CliUsageError
from pi_agent_py.cli.sessions import (
    SessionFileLock,
    create_new_session_file,
    prepare_session_paths,
    require_existing_session_file,
    validate_session_id,
)


class SessionIdTests(unittest.TestCase):
    def test_accepts_only_the_cli_pattern(self) -> None:
        for value in ("a", "A1_-x", "9" * 64):
            with self.subTest(value=value):
                self.assertEqual(validate_session_id(value), value)
        for value in (
            "",
            "-starts-with-dash",
            "a/b",
            "../escape",
            "a.b",
            "a b",
            "x" * 65,
            "a\\b",
        ):
            with self.subTest(value=value):
                with self.assertRaises(CliUsageError):
                    validate_session_id(value)


class SessionPathTests(unittest.TestCase):
    def test_new_session_is_contained_and_unique(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            first = prepare_session_paths(data, None)
            second = prepare_session_paths(data, None)
            self.assertTrue(data.is_absolute())
            self.assertEqual(first.session_file.parent, first.sessions_dir)
            self.assertEqual(first.lock_file.parent, first.sessions_dir)
            self.assertNotEqual(first.session_id, second.session_id)
            self.assertTrue(first.is_new)

    def test_explicit_id_is_only_opened_when_the_file_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_session_paths(Path(directory) / "data", "demo")
            with self.assertRaises(CliUsageError):
                require_existing_session_file(paths)
            create_new_session_file(paths)
            require_existing_session_file(paths)
            self.assertEqual(paths.session_file.read_text(encoding="utf-8"), "")

    def test_new_session_file_is_never_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_session_paths(Path(directory) / "data", "demo")
            create_new_session_file(paths)
            paths.session_file.write_text("existing\n", encoding="utf-8")
            with self.assertRaises(CliUsageError):
                create_new_session_file(paths)
            self.assertEqual(
                paths.session_file.read_text(encoding="utf-8"), "existing\n"
            )

    def test_data_dir_file_is_a_storage_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.write_text("not a directory", encoding="utf-8")
            with self.assertRaises(CliStorageError):
                prepare_session_paths(data, None)


class SessionLockTests(unittest.TestCase):
    def test_second_owner_fails_and_release_allows_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_session_paths(Path(directory) / "data", "demo")
            first = SessionFileLock(paths.lock_file)
            first.acquire()
            second = SessionFileLock(paths.lock_file)
            with self.assertRaises(CliStorageError) as raised:
                second.acquire()
            self.assertIn("already in use", str(raised.exception))
            self.assertIn("delete the lock file manually", str(raised.exception))
            first.release()
            third = SessionFileLock(paths.lock_file)
            third.acquire()
            third.release()
            self.assertFalse(paths.lock_file.exists())

    def test_stale_lock_is_reported_and_never_auto_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_session_paths(Path(directory) / "data", "demo")
            paths.lock_file.write_text("pid=999999\n", encoding="utf-8")
            lock = SessionFileLock(paths.lock_file)
            with self.assertRaises(CliStorageError):
                lock.acquire()
            self.assertTrue(paths.lock_file.exists())
            paths.lock_file.unlink()
            lock.acquire()
            lock.release()

    def test_real_process_contention_is_exclusive(self) -> None:
        helper = Path(__file__).with_name("cli_lock_holder.py")
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_session_paths(Path(directory) / "data", "demo")
            process = subprocess.Popen(
                [sys.executable, str(helper), str(paths.lock_file)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert process.stdout is not None
                ready = process.stdout.readline()
                self.assertEqual(ready.strip(), "locked")
                with self.assertRaises(CliStorageError):
                    SessionFileLock(paths.lock_file).acquire()
                _out, error = process.communicate(input="release\n", timeout=10)
                self.assertEqual(process.returncode, 0, error)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)
            lock = SessionFileLock(paths.lock_file)
            lock.acquire()
            lock.release()