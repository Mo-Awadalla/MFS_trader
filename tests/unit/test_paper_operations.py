from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
import responses

from engine.cli import main
from monitoring.alerts import AlertManager
from monitoring.paper import health, snapshot
from storage.schema import init_db


def test_watchdog_and_quarantined_restore(tmp_path):
    db = tmp_path / "paper.sqlite"
    backup = tmp_path / "backup.sqlite"
    restored = tmp_path / "restored.sqlite"
    watch = ["--config", "config/paper_candidate.toml", "paper-watch", "--db", str(db), "--session-id", "s", "--once"]
    assert main(watch) == 1 and not db.exists()
    with closing(init_db(db)) as conn:
        now = datetime.now(UTC)
        with conn:
            conn.execute("INSERT INTO engine_state VALUES ('paper_ledger_instance_id','test-ledger',?)", (now.isoformat(),))
            conn.execute("INSERT INTO paper_sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("s", "e", "hash", "paper_ops_smoke", "cfg", "code", "alpaca_paper", "acc", "cal", "v", "1d", 60, 5, now.isoformat(), "binding", now.isoformat()))
            conn.execute("INSERT INTO paper_attempts (attempt_id,session_id,experiment_uuid,started_at,last_heartbeat_at) VALUES ('a','s','e',?,?)",
                         (now.isoformat(), now.isoformat()))
        assert main(watch) == 0
        with conn:
            conn.execute("UPDATE paper_attempts SET last_heartbeat_at=?", ((now - timedelta(minutes=5)).isoformat(),))
        assert main(watch) == 1
        assert main(["paper-backup", "--db", str(db), "--destination", str(backup)]) == 0
        assert main(["paper-restore", "--db", str(backup), "--destination", str(restored)]) == 0
        assert health(restored, "s", 120)["status"] == "halted"
        assert health(db, "s", 120)["status"] == "stale"
        with pytest.raises(ValueError, match="replace"):
            snapshot(backup, db, restore=True)
        backup.write_bytes(b"damaged")
        with pytest.raises(ValueError, match="checksum"):
            snapshot(backup, tmp_path / "copy", restore=True)


@responses.activate
@pytest.mark.parametrize("ok", [False, True])
def test_operator_alert_requires_delivery_acknowledgement(ok):
    responses.post("https://api.telegram.org/botfixture/sendMessage", json={"ok": ok})
    alerts = AlertManager(telegram_bot_token="fixture", telegram_chat_id="test")
    assert alerts.send_alert("watch", "offline") is ok
