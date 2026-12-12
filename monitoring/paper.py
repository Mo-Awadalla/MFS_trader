"""Paper ledger liveness, online SQLite snapshots and safe recovery rehearsals."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from config.loader import ConfigError, load_config
from monitoring.alerts import AlertManager


def _open(path: Path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def health(db: Path, session: str, timeout: int) -> dict:
    with _open(db) as conn:
        row = conn.execute(
            "SELECT session_id,last_heartbeat_at,outcome FROM paper_attempts ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if not row or row[0] != session:
            raise ValueError("no matching latest paper attempt")
        last = datetime.fromisoformat(row[1])
        if last.tzinfo is None:
            raise ValueError("paper heartbeat timezone missing")
        age = (datetime.now(UTC) - last).total_seconds()
        halted = conn.execute("SELECT 1 FROM engine_state WHERE key='halted' AND value='true'").fetchone()
        status = "halted" if halted else row[2] or ("running" if 0 <= age <= timeout else "stale")
        return {"session": session, "status": status, "age_seconds": age}


def _checksum(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def snapshot(source: Path, destination: Path, *, restore: bool = False) -> None:
    """Publish only a complete backup. A restored copy is always halted."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if destination.exists():
        raise ValueError("refusing to replace an existing database")
    if restore and _checksum(source) != source.with_suffix(source.suffix + ".sha256").read_text().strip():
        raise ValueError("snapshot checksum mismatch")
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        temp = Path(directory) / "snapshot.sqlite"
        with _open(source) as src, closing(sqlite3.connect(temp)) as out:
            src.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            if out.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or out.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("database integrity check failed")
            if not out.execute("SELECT 1 FROM engine_state WHERE key='paper_ledger_instance_id'").fetchone():
                raise ValueError("not a bound paper ledger")
            if restore:
                with out:
                    out.execute("INSERT OR REPLACE INTO engine_state VALUES ('halted','true',datetime('now'))")
                    out.execute("INSERT OR REPLACE INTO engine_state VALUES ('halt_reason','recovery rehearsal',datetime('now'))")
        temp.chmod(0o600)
        checksum = temp.with_suffix(".sha256")
        checksum.write_text(_checksum(temp) + "\n")
        os.link(temp, destination)
        os.link(checksum, destination.with_suffix(destination.suffix + ".sha256"))


def _watch(args: argparse.Namespace) -> int:
    if not args.config:
        raise ValueError("paper-watch requires --config before the command")
    cfg = load_config(args.config, load_env=False)
    settings = cfg.monitoring
    if cfg.mode.value != "paper" or settings.watchdog_heartbeat_timeout_seconds <= 0:
        raise ValueError("expected a paper configuration and positive heartbeat timeout")
    alerts = None
    if settings.telegram_alerts:
        token = os.environ.get(settings.telegram_bot_token_env)
        chat = os.environ.get(settings.telegram_chat_id_env)
        if not token or not chat:
            raise ValueError("Telegram delivery enabled without credentials")
        alerts = AlertManager(settings.alert_cooldown_minutes, settings.alert_escalation_minutes,
                              telegram_bot_token=token, telegram_chat_id=chat)
    if args.test_alert:
        if alerts is None:
            raise ValueError("Telegram delivery is disabled")
        return 0 if alerts.send_alert("PAPER_TEST", "Paper watchdog delivery check") else 1
    while True:
        try:
            result = health(args.db, args.session_id, settings.watchdog_heartbeat_timeout_seconds)
        except (sqlite3.Error, ValueError) as exc:
            result = {"status": "unavailable", "reason": str(exc)}
        print(json.dumps(result), flush=True)
        status = result["status"]
        if status == "completed":
            return 0
        if status != "running":
            if alerts:
                alerts.send_alert("PAPER_UNHEALTHY", f"Paper attempt {args.session_id}: {status}", severity="CRITICAL")
            if args.once or status not in {"stale", "unavailable"}:
                return 1
        elif args.once:
            return 0
        elif alerts:
            alerts.resolve("PAPER_UNHEALTHY", severity="CRITICAL")
        time.sleep(max(1, min(30, settings.watchdog_heartbeat_timeout_seconds / 3)))


def _operate(args: argparse.Namespace) -> int:
    try:
        if args.command == "paper-watch":
            return _watch(args)
        snapshot(args.db, args.destination, restore=args.command == "paper-restore")
        print(f"Verified ledger copy: {args.destination}")
        return 0
    except (ConfigError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"{args.command} failed: {exc}", file=sys.stderr)
        return 1


def register_paper_operations(sub: argparse._SubParsersAction) -> None:
    watch = sub.add_parser("paper-watch", help="Monitor the latest paper attempt independently")
    watch.add_argument("--db", type=Path, required=True)
    watch.add_argument("--session-id", required=True)
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--test-alert", action="store_true")
    watch.set_defaults(func=_operate)
    for command, description in (("paper-backup", "Snapshot the bound paper SQLite database"),
                                  ("paper-restore", "Verify and restore a halted copy to a new path")):
        parser = sub.add_parser(command, help=description)
        parser.add_argument("--db", type=Path, required=True)
        parser.add_argument("--destination", type=Path, required=True)
        parser.set_defaults(func=_operate)
