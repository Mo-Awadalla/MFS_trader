"""Offline clock and broker transport. Only the runner publishes paper evidence."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime

import pandas as pd
import pytest

from config.loader import load_config
from engine.paper_calendar import BROKER_CALENDAR
from engine.paper_run import PaperRunConfig, PaperRunLoop
from engine.paper_session import evaluate_paper_ops_pass_session, run_simulated_paper_drills
from engine.paper_trade import halt_paper_trading
from execution.sim_broker.broker import SimBroker, SimBrokerConfig
from experiments.artifacts import ArtifactManager
from experiments.models import ExperimentDraft, PromotionStatus
from experiments.registry import ExperimentRegistry
from strategies.ma.signal import MAParams
from tests.qualification import enter_paper_ops
from tests.unit.test_paper_strategy import snapshot_for_config


class OfflineTransport(SimBroker):
    _base_url = "https://paper-api.alpaca.markets"
    _data_url = "https://data.alpaca.markets"
    name = "alpaca"

    def __init__(self):
        super().__init__(SimBrokerConfig(slippage_pct=0))
        self.set_price("AAPL", 100.0)
        self.submitted = []
        self.connected_count = 0

    def connect(self):
        self.connected_count += 1
        super().connect()

    def get_open_orders(self):
        return []

    def submit_order(self, request):
        self.submitted.append(request.client_order_id)
        response = super().submit_order(request)
        if len(self.submitted) == 1:
            return replace(response, status="ACKNOWLEDGED", filled_qty=0.0,
                           avg_fill_price=None, remaining_qty=request.quantity)
        return response


@pytest.fixture
def campaign(tmp_path):
    cfg = load_config("builtin:paper_shakedown")
    cfg = replace(cfg, portfolio=replace(cfg.portfolio, per_position_risk_pct=0.00004, min_notional_delta=2),
                  live_deployment=replace(cfg.live_deployment, max_notional_per_order=25,
                                          max_paper_session_notional=100, max_open_paper_exposure=100,
                                          paper_order_type="market"))
    params = asdict(MAParams(fast_ma_window=1, slow_ma_window=2, trend_filter_active=False))
    snapshot = snapshot_for_config(cfg, parameters=params, symbols=("AAPL",))
    registry = ExperimentRegistry(tmp_path / "registry")
    exp = registry.create(ExperimentDraft(label="synthetic MA campaign", snapshot=snapshot))
    for status in (PromotionStatus.VALIDATION_RUNNING, PromotionStatus.VALIDATION_PASSED):
        registry.transition_promotion_status(exp.uuid, status)
    exp = enter_paper_ops(registry, exp.uuid)
    db = tmp_path / "paper.sqlite"
    broker = OfflineTransport()
    sessions = BROKER_CALENDAR.sessions_between(datetime(2026, 12, 16).date(), datetime(2027, 8, 1).date())
    now = sessions[0].open_utc
    counter = 0

    def run(sid, count, *, previous=None, smoke=False, skip=0):
        nonlocal now, counter
        counter += skip
        rc = PaperRunConfig(exp.uuid, exp.experiment_hash, registry.root, session_id=sid,
                            max_cycles=count, session_kind="paper_ops_smoke" if smoke else "paper_ops_pass",
                            previous_pass_session=previous, sleep_between_bars_seconds=0)

        def next_bars():
            nonlocal now, counter
            now = sessions[counter].open_utc
            day = BROKER_CALENDAR.previous_session(sessions[counter].session_date).session_date
            counter += 1
            return pd.DataFrame({"close": [100., 101. if counter % 2 else 99.]},
                                index=pd.date_range(end=day, periods=2, tz=UTC))

        frame = next_bars()
        loop = PaperRunLoop(cfg, broker, lambda *a: {}, cfg.strategy_name, rc, params,
                            bars_provider=next_bars, clock=lambda: now, sleeper=lambda _: None)
        return loop.run(frame, db)

    yield registry, exp, db, cfg, broker, run
    registry.close()


def drills(registry, exp, cfg):
    return run_simulated_paper_drills(registry=registry, config=cfg, experiment_uuid=exp.uuid,
                                      experiment_hash=exp.experiment_hash, operator="fixture", session_id="sim")


def test_runner_produces_both_prerequisites_and_100_distinct_reconciled_trades(campaign):
    registry, exp, db, cfg, broker, run = campaign
    assert drills(registry, exp, cfg).passed
    smoke = run("smoke", 6, smoke=True)
    assert not smoke.halted, smoke.halt_reason
    assert not broker.submitted
    artifacts = ArtifactManager(registry.root)
    report = artifacts.read_paper_session_report_json(exp.uuid, "smoke", "paper_ops_smoke_report.json")
    assert report["passed"], report
    previous = None
    for n in range(10):
        sid = f"pass-{n}"
        result = run(sid, 10, previous=previous)
        assert not result.halted, result.halt_reason
        assert result.total_orders_submitted == 10
        previous = sid
    assert len(set(broker.submitted)) == len(broker.submitted) == 100
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT MAX(used) FROM (SELECT SUM(reserved_notional) AS used "
                            "FROM paper_order_reservations GROUP BY session_id)").fetchone()[0] <= 100
    verdict = evaluate_paper_ops_pass_session(registry=registry, experiment=exp, session_id=previous)
    assert verdict["passed"], verdict["blockers"]
    assert verdict["observed_window"]["trades"] == 100
    assert verdict["observed_window"]["market_sessions"] == 100
    assert registry.get(exp.uuid).promotion_status == PromotionStatus.PAPER_OPS
    path = artifacts.paper_session_path(exp.uuid, "pass-7")
    payload = json.loads(path.read_text())
    payload["previous_pass_session"] = "pass-5"
    path.write_text(json.dumps(payload))
    verdict = evaluate_paper_ops_pass_session(registry=registry, experiment=exp, session_id=previous)
    assert not verdict["passed"] and any("link" in b for b in verdict["blockers"])


def test_missing_drills_block_connection(campaign):
    _, _, _, _, broker, run = campaign
    result = run("smoke", 1, smoke=True)
    assert result.halted and "simulated drill" in result.halt_reason
    assert not broker.connected_count


def test_missing_smoke_blocks_pass_before_connection(campaign):
    registry, exp, _, cfg, broker, run = campaign
    drills(registry, exp, cfg)
    result = run("pass", 1)
    assert result.halted and "Alpaca paper smoke" in result.halt_reason
    assert not broker.connected_count


def test_real_halt_cannot_be_treated_as_a_drill(campaign):
    registry, exp, db, cfg, broker, run = campaign
    drills(registry, exp, cfg)
    assert not run("smoke", 6, smoke=True).halted
    halt_paper_trading(db, reason="operator stop")
    result = run("pass", 1)
    assert result.halted and not broker.submitted
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT value FROM engine_state WHERE key='halted'").fetchone() == ("true",)
        assert not conn.execute("SELECT 1 FROM paper_drill_events WHERE session_id='pass'").fetchall()


def test_gap_between_completed_windows_blocks_campaign(campaign):
    registry, exp, _, cfg, _, run = campaign
    drills(registry, exp, cfg)
    assert not run("smoke", 6, smoke=True).halted
    assert not run("first", 2).halted
    result = run("second", 2, previous="first", skip=1)
    assert result.halted and "missed" in result.halt_reason
