"""Native Alpaca bars and timestamped metadata for the same completed decision window."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd

from config.schema import Config
from data.alpaca_downloader import AlpacaDownloader
from data.base import DownloadRequest
from engine.paper_calendar import BROKER_CALENDAR, NEW_YORK, ExpectedCycle, cadence
from risk.inputs import RiskMetadataSnapshot


def sector_map(config: Config, symbols: Sequence[str], today: date) -> dict[str, str]:
    declaration = config.raw.get("paper_risk", {})
    sectors = declaration.get("sectors", {})
    source = declaration.get("source")
    if not isinstance(source, str) or not source.strip() or not isinstance(sectors, dict):
        raise ValueError("reviewed paper_risk sector source and mapping required")
    reviewed = date.fromisoformat(str(declaration.get("as_of", "")))
    if not timedelta(0) <= today - reviewed <= timedelta(days=365):
        raise ValueError("sector classification is expired or future-dated")
    if any(not isinstance(sectors.get(s), str) or not sectors[s].strip() for s in symbols):
        raise ValueError("sector classification missing for a paper symbol")
    return {s: sectors[s] for s in symbols}


class PaperFeed:
    def __init__(self, config: Config, symbols: tuple[str, ...], frequency: str):
        self.config = config
        self.symbols = symbols
        self.frequency = frequency
        self.downloader: AlpacaDownloader | None = None
        self.snapshot: RiskMetadataSnapshot | None = None

    def metadata(self, symbols: Sequence[str]) -> RiskMetadataSnapshot:
        if self.snapshot is None:
            raise ValueError("paper risk data unavailable")
        self.snapshot.validate(symbols)
        return self.snapshot

    def refresh(self, due: ExpectedCycle, now: datetime) -> pd.DataFrame | None:
        self.snapshot = None
        if self.downloader is None:
            raise ValueError("paper feed was not admitted")
        day = now.astimezone(NEW_YORK).date()
        session = BROKER_CALENDAR.session(day)
        if not session.open_utc <= now < session.close_utc:
            raise ValueError("paper trading requires an open market")
        sectors = sector_map(self.config, self.symbols, day)
        observed = datetime.now(UTC)
        step = cadence(self.frequency)
        start = day - timedelta(days=550 if step is None else 20)
        frames = {}
        for symbol in self.symbols:
            result = self.downloader.download(DownloadRequest(
                symbol, start.isoformat(), frequency=self.frequency,
            ))
            bars = result.data
            if bars.empty:
                return None
            if bars.index.tz is None or bars.index.has_duplicates or not bars.index.is_monotonic_increasing:
                raise ValueError(f"invalid bar timestamps for {symbol}")
            if step is None:
                bars = bars.loc[bars.index.date <= due.bar_start_utc.date()]
            else:
                hours = BROKER_CALENDAR.sessions_between(start, day)
                regular = np.zeros(len(bars), dtype=bool)
                for hours_today in hours:
                    regular |= (bars.index >= hours_today.open_utc) & (bars.index < hours_today.close_utc)
                bars = bars.loc[regular & (bars.index <= due.bar_start_utc)]
            if bars.empty or BROKER_CALENDAR.cycle_for_bar(self.frequency, bars.index[-1]) != due:
                return None
            if not np.isfinite(bars.to_numpy()).all() or (bars['close'] <= 0).any():
                raise ValueError(f"invalid price history for {symbol}")
            frames[symbol] = bars
        closes = pd.DataFrame({key: frame["close"] for key, frame in frames.items()})
        if len(closes) < 61 or closes.isna().any().any():
            raise ValueError("paper panel is incomplete or has fewer than 60 aligned returns")
        returns = closes.tail(61).pct_change(fill_method=None).iloc[1:]
        correlations = returns.corr(min_periods=60)
        self.snapshot = RiskMetadataSnapshot(
            sectors, correlations.to_dict(), observed,
            f"{self.config.raw['paper_risk']['source']}; Alpaca IEX {self.frequency} through {due.cycle_key}",
        )
        self.snapshot.validate(self.symbols)
        minimum = self.config.raw.get("paper_candidate", {}).get("parameters", {})
        if len(closes) < max(minimum.get("slow_ma_window", 0), minimum.get("trend_filter_window", 200)):
            raise ValueError("insufficient completed bars for paper strategy warmup")
        if len(self.symbols) == 1:
            return frames[self.symbols[0]]
        return pd.concat(frames, axis=1, names=["symbol", "field"])
