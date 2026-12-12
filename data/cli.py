"""Data CLI — download and validate OHLCV data.

Usage (``--config`` takes a file path or ``builtin:<name>`` for a bundled template):
    mfs-data --config config/research.toml download
    mfs-data --config config/research.toml download --symbol AAPL
    mfs-data --config builtin:research status
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import structlog

from config.loader import ConfigError, get_broker_creds, load_config
from config.optional_deps import MissingExtraError
from config.schema import Config, DataConfig
from data.pipeline import build_downloader, download_and_store, load_bars
from data.validate import QualityResult
from storage.parquet_io import parquet_path

log = structlog.get_logger(__name__)


def _download_market(cfg: Config, market: DataConfig, conn: sqlite3.Connection | None) -> bool:
    broker = next((b for b in cfg.brokers if b.asset_class == market.asset_class), None)
    if broker is None:
        log.error("no_broker_for_asset_class", asset_class=market.asset_class)
        return False
    try:
        key, secret = get_broker_creds(broker)
        downloader = build_downloader(market, key, secret, is_paper=broker.is_paper)
    except (ConfigError, MissingExtraError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return False

    success = True
    for symbol in market.symbols:
        try:
            summary = download_and_store(
                replace(market, symbols=[symbol]), downloader, environment=cfg.mode.value, conn=conn,
            )
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            log.error("storage_failed", symbol=symbol, reason=type(exc).__name__)
            success = False
            continue
        result = summary["symbols"].get(symbol, {})
        status = result.get("status", "missing")
        stored = result.get("stored") is True
        print(f"  {symbol:10s}  {status:6s}  bars={result.get('bars', 0):>8}  stored={stored}")
        # An interrupted incremental refresh can leave an older checkpoint on disk.
        if not stored or status not in (QualityResult.PASS, QualityResult.WARN):
            success = False
    return success


def cmd_download(args: argparse.Namespace) -> int:
    from storage.schema import init_db

    cfg = load_config(args.config)
    matched = False
    success = True
    conn = init_db(Path("storage/mfs.sqlite")) if args.db else None
    try:
        for market in cfg.data:
            if args.symbol is not None:
                if args.symbol not in market.symbols:
                    continue
                market = replace(market, symbols=[args.symbol])
            matched = True
            if not _download_market(cfg, market, conn):
                success = False
    finally:
        if conn is not None:
            conn.close()
    if not matched:
        log.error("symbol_not_in_config", symbol=args.symbol)
    return 0 if matched and success else 1


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)

    for data_cfg in cfg.data:
        print(f"\n  Asset class: {data_cfg.asset_class.value}")
        print(f"  Storage:     {data_cfg.storage_dir}")
        print(f"  {'Symbol':<12s} {'1min':>8s} {'1h':>8s} {'1d':>8s}")
        print(f"  {'─' * 40}")
        for sym in data_cfg.symbols:
            counts = {}
            for freq in ["1min", "1h", "1d"]:
                path = parquet_path(data_cfg.storage_dir, sym, freq, source=f"ccxt_{data_cfg.exchange}" if data_cfg.asset_class.value == "crypto" else "alpaca")
                if path.exists():
                    try:
                        df = load_bars(data_cfg.storage_dir, sym, freq, source=f"ccxt_{data_cfg.exchange}" if data_cfg.asset_class.value == "crypto" else "alpaca")
                        counts[freq] = len(df)
                    except Exception:
                        counts[freq] = 0
                else:
                    counts[freq] = 0
            print(f"  {sym:<12s} {counts.get('1min', 0):>8} {counts.get('1h', 0):>8} {counts.get('1d', 0):>8}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mfs-data", description="Data pipeline CLI")
    parser.add_argument(
        "--config",
        "-c",
        required=True,
        help="TOML config file path, or builtin:<name> for a bundled template",
    )
    parser.add_argument("--db", action=argparse.BooleanOptionalAction, default=True, help="Log to SQLite")
    sub = parser.add_subparsers(dest="command", required=True)

    p_download = sub.add_parser("download", help="Download and store OHLCV data")
    p_download.add_argument("--symbol", "-s", help="Download only this symbol")
    p_download.set_defaults(func=cmd_download)

    p_status = sub.add_parser("status", help="Show stored data status")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, MissingExtraError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
