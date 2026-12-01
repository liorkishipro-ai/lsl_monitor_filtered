"""Command-line interface for validation and GUI startup."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from lsl_monitor.config import ConfigError, load_config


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
        help="also append stream connection events to this file",
    )
    return parser


def configure_logging(log_file: str | None) -> None:
    """Log connection changes with timestamps to stderr and an optional file."""

    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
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

    configure_logging(args.log_file)
    from lsl_monitor.app import run

    return run(config)


if __name__ == "__main__":
    raise SystemExit(main())
