"""Command-line interface for validation and GUI startup."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

from lsl_monitor.config import ConfigError, load_config

LOG_DIR_NAME = "log-files"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Monitor configured LSL streams")
    parser.add_argument(
        "config",
        nargs="?",
        default=None,
        help="monitor JSON configuration (default: json/example.monitor.json)",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="validate the configuration without starting the GUI",
    )
    parser.add_argument(
        "--designer",
        action="store_true",
        help="open the visual layout designer with mock streams",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help=(
            "file for stream connection events; relative names go in log-files/ "
            "(default: log-files/monitor-<date>-<time>.log)"
        ),
    )
    return parser


def default_log_dir() -> Path:
    """Return the ``log-files`` folder of the source checkout, else of the working directory."""

    project_root = Path(__file__).resolve().parents[2]
    if (project_root / "pyproject.toml").is_file():
        return project_root / LOG_DIR_NAME
    return Path.cwd() / LOG_DIR_NAME


def resolve_log_file(
    log_file: str | None, log_dir: Path | None = None, now: datetime | None = None
) -> Path:
    """Place the session log in ``log_dir``, naming it by start time unless a name is given."""

    directory = log_dir if log_dir is not None else default_log_dir()
    if log_file is None:
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        return directory / f"monitor-{stamp}.log"
    path = Path(log_file)
    return path if path.is_absolute() else directory / path


def configure_logging(log_file: Path) -> None:
    """Log connection changes with timestamps to stderr and to ``log_file``."""

    log_file.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.designer:
        from lsl_monitor.designer import run_designer

        return run_designer(Path(args.config) if args.config else None)
    config_path = Path(args.config or "json/example.monitor.json")
    try:
        config = load_config(config_path)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    if args.validate:
        print(f"Valid configuration: {config.source_path}")
        print(f"Configured streams: {len(config.streams)}")
        return 0

    log_file = resolve_log_file(args.log_file)
    configure_logging(log_file)
    logging.getLogger(__name__).info("Logging connection events to %s", log_file)
    from lsl_monitor.app import run

    return run(config)


if __name__ == "__main__":
    raise SystemExit(main())
