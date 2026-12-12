"""Alpaca paper equity baselines and cumulative external movements by risk period."""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from engine.paper_calendar import NEW_YORK, XNYS_PAPER_CALENDAR
from portfolio.accounting import AccountHistory, PeriodBalance


def _number(value: Any) -> float:
    if isinstance(value, bool) or value is None or not math.isfinite(float(value)):
        raise ValueError("invalid Alpaca account history amount")
    return float(value)


def _movements(read: Callable, start: date, today: date) -> Iterable[tuple[date, float]]:
    params = {
        "activity_types": "CSD,CSW,ACATC,ACATS,JNLC,JNLS,JNL,FOPT",
        "after": start.isoformat(), "direction": "asc", "page_size": 100,
    }
    seen = set()
    while True:
        rows = read("cash flows", "/v2/account/activities", params=params)
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError("invalid account activity page")
        for row in rows:
            key = row["id"]
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("missing or duplicate activity id")
            seen.add(key)
            day = date.fromisoformat(row["date"])
            if day > today:
                raise ValueError("future-dated account activity")
            if day <= start:
                continue
            kind = row["activity_type"]
            if kind not in {"CSD", "CSW", "ACATC", "JNLC"}:
                raise ValueError("unsupported transfer needs manual reconciliation")
            amount = _number(row["net_amount"])
            if (kind == "CSD" and amount < 0) or (kind == "CSW" and amount > 0):
                raise ValueError("inconsistent transfer sign")
            yield day, amount
        if len(rows) < 100:
            return
        params = {**params, "page_token": rows[-1]["id"]}


def paper_history(read: Callable, account_id: str, now: datetime) -> AccountHistory:
    today = now.astimezone(NEW_YORK).date()
    calendar = XNYS_PAPER_CALENDAR
    if today != now.astimezone(UTC).date() or not calendar.is_session(today):
        raise ValueError("paper risk observation requires an exchange trading date")
    boundaries = {
        "daily": today, "weekly": today - timedelta(days=today.weekday()),
        "monthly": today.replace(day=1),
    }
    anchors = {key: calendar.previous_session(day).session_date for key, day in boundaries.items()}
    start = min(anchors.values())
    history = read("portfolio history", "/v2/account/portfolio/history", params={
        "start": start.isoformat(), "end": today.isoformat(), "timeframe": "1D",
    })
    if history.get("timeframe") != "1D":
        raise ValueError("daily Alpaca portfolio history required")
    closes = {}
    for stamp, equity in zip(history["timestamp"], history["equity"], strict=True):
        day = datetime.fromtimestamp(_number(stamp), NEW_YORK).date()
        if day < start or day >= today:
            continue
        if day in closes or _number(equity) <= 0:
            raise ValueError("duplicate or invalid closing equity")
        closes[day] = float(equity)
    required = {s.session_date for s in calendar.sessions_between(start, anchors["daily"])}
    if closes.keys() != required:
        raise ValueError("incomplete Alpaca closing equity history")
    movements = list(_movements(read, start, today))
    periods = {}
    for name, anchor in anchors.items():
        def flows(until: date, since: date = anchor) -> float:
            return math.fsum(amount for day, amount in movements if since < day <= until)
        peak = max(value - flows(day) for day, value in closes.items() if day >= anchor)
        periods[name] = PeriodBalance(closes[anchor], flows(today), peak)
    return AccountHistory(account_id, now, periods)
