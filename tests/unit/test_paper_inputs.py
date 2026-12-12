from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import requests
import responses

from config.loader import load_config
from data.base import DownloadResult
from engine.paper_calendar import BROKER_CALENDAR, NEW_YORK
from engine.paper_feed import PaperFeed, sector_map
from execution.alpaca.adapter import AlpacaAdapter
from execution.alpaca.history import paper_history
from execution.base import BrokerOrderRequest, OrderSide, OrderType
from portfolio.accounting import (
    AccountHistory,
    AccountRiskRepository,
    PeriodBalance,
    PortfolioSnapshot,
)
from storage.schema import init_db


def test_cash_movements_and_prior_close_use_exchange_boundaries():
    now = datetime(2027, 1, 6, 15, tzinfo=UTC)
    days = [date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)]
    stamps = [int(datetime(d.year, d.month, d.day, tzinfo=NEW_YORK).timestamp()) for d in days]

    def read(resource, path, params):
        if path.endswith("history"):
            return {"timeframe": "1D", "timestamp": stamps, "equity": [100., 98., 108.]}
        return [{"id": "one", "date": "2027-01-05", "activity_type": "CSD", "net_amount": "10"},
                {"id": "two", "date": "2027-01-06", "activity_type": "CSW", "net_amount": "-3"}]

    result = paper_history(read, "paper", now)
    assert result.periods["daily"] == PeriodBalance(108, -3, 108)
    assert result.periods["weekly"] == result.periods["monthly"] == PeriodBalance(100, 7, 100)
    stamps.pop()
    with pytest.raises(ValueError):
        paper_history(read, "paper", now)


def test_existing_account_never_seeds_from_current_equity_or_recounts_transfers():
    now = datetime.now(UTC)
    snapshot = PortfolioSnapshot("alpaca", "account", now, 110., 110., "USD", (), (),
                                 True, now, "offline open orders")
    periods = {k: PeriodBalance(100, 20, 102) for k in ("daily", "weekly", "monthly")}
    history = AccountHistory("account", now, periods)
    conn = init_db(":memory:")
    repo = AccountRiskRepository(conn)
    for invalid in (replace(history, account_id="other"), replace(history, periods={}),
                    replace(history, observed_at=now - timedelta(minutes=2))):
        with pytest.raises(ValueError):
            repo.record(snapshot, history=invalid)
    assert repo.record(snapshot, history=history).monthly_pnl == -10
    assert AccountRiskRepository(conn).record(snapshot, history=history).daily_pnl == -10
    assert [r[0] for r in conn.execute("SELECT external_cash_flow FROM account_risk_snapshots")] == [20, 0]
    assert [r[0] for r in conn.execute("SELECT realized_pnl FROM account_risk_snapshots")] == [-10, -10]
    periods["weekly"] = PeriodBalance(99, 20, 102)
    with pytest.raises(ValueError, match="changed"):
        repo.record(snapshot, history=history)
    assert conn.execute("SELECT COUNT(*) FROM account_risk_snapshots").fetchone()[0] == 2
    conn.close()


@responses.activate
def test_uncertain_submit_is_never_reposted():
    broker = AlpacaAdapter("offline", "offline")
    responses.get("https://paper-api.alpaca.markets/v2/account", json={
        "id": "test", "cash": "10", "equity": "10", "currency": "USD",
    })
    responses.post("https://paper-api.alpaca.markets/v2/orders", body=requests.Timeout())
    broker.connect()
    result = broker.submit_order(BrokerOrderRequest(client_order_id="x", symbol="AAPL", side=OrderSide.BUY,
                                                    order_type=OrderType.MARKET, quantity=1))
    assert result.status == "TIMEOUT"
    assert sum(c.request.method == "POST" for c in responses.calls) == 1
    broker.disconnect()


def test_fresh_aligned_native_bars_and_sector_inputs():
    cfg = load_config("config/paper_candidate.toml")
    now = datetime(2027, 1, 6, 15, 45, tzinfo=UTC)
    cfg.raw["paper_risk"].update(source="test classification", as_of="2027-01-05")
    cfg.raw["paper_risk"]["sectors"]["MSFT"] = "Technology"
    expected = BROKER_CALENDAR.expected_cycles("15min", now, now)[0]
    idx = pd.date_range("2026-12-17", "2027-01-06 16:00", freq="15min", tz=UTC)
    price = 200 + np.sin(np.arange(len(idx)))
    bars = pd.DataFrame({"close": price}, index=idx)

    class Source:
        def download(self, request):
            return DownloadResult(request.symbol, "alpaca", bars, {})

    feed = PaperFeed(cfg, ("AAPL", "MSFT"), "15min")
    feed.downloader = Source()
    panel = feed.refresh(expected, now)
    assert panel.index[-1] == expected.bar_start_utc < now
    assert feed.metadata(["AAPL", "MSFT"]).correlations["MSFT"]["AAPL"] == pytest.approx(1)
    with pytest.raises(ValueError, match="sector"):
        feed.metadata(["MISSING"])
    with pytest.raises(ValueError, match="expired"):
        sector_map(cfg, ["AAPL"], date(2028, 1, 6))
    bars = bars.loc[bars.index < expected.bar_start_utc]
    assert feed.refresh(expected, now) is None
