from datetime import datetime
from pathlib import Path

from lsl_monitor import cli


def test_default_log_dir_is_project_log_files_folder():
    project_root = Path(cli.__file__).resolve().parents[2]

    assert cli.default_log_dir() == project_root / "log-files"


def test_log_file_defaults_to_timestamped_name_in_log_dir(tmp_path):
    path = cli.resolve_log_file(None, log_dir=tmp_path, now=datetime(2026, 12, 2, 9, 5, 7))

    assert path == tmp_path / "monitor-20261202-090507.log"


def test_relative_log_file_goes_into_log_dir(tmp_path):
    assert cli.resolve_log_file("session.log", log_dir=tmp_path) == tmp_path / "session.log"


def test_absolute_log_file_is_kept(tmp_path):
    target = tmp_path / "elsewhere" / "monitor.log"

    assert cli.resolve_log_file(str(target), log_dir=tmp_path / "logs") == target


def test_configure_logging_creates_missing_log_dir(tmp_path):
    import logging

    target = tmp_path / "log-files" / "monitor.log"
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers.clear()
    try:
        cli.configure_logging(target)
        logging.getLogger("lsl_monitor.test").info("hello")
        for handler in root.handlers:
            handler.flush()
        assert "hello" in target.read_text(encoding="utf-8")
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved
