"""Freeze a new, broker-compatible hypothesis. Never edit historical evaluations."""
from __future__ import annotations

import hashlib
import itertools
import math
import subprocess
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from config.schema import Config, Mode
from engine.paper_calendar import NEW_YORK, XNYS_PAPER_CALENDAR, cadence
from engine.paper_evidence import digest, execution_version
from engine.paper_feed import sector_map
from engine.paper_session import (
    PAPER_OPS_PASS_WINDOW,
    paper_caps_from_config,
    validate_tiny_paper_caps,
)
from engine.paper_strategy import BROKER_PAPER_EXECUTION_MODE, ETF_TSM_STRATEGY, MA_STRATEGIES
from execution.contracts import execution_contract_for
from experiments.artifacts import ArtifactKind, ArtifactManager
from experiments.corrected_evaluations import EvaluationInputs, run_current_evaluation
from experiments.models import (
    DataVersionSpec,
    DateRangeSpec,
    Experiment,
    ExperimentDraft,
    ExperimentSnapshot,
    PromotionStatus,
    UniverseSpec,
)
from experiments.registry import ExperimentRegistry
from portfolio.sizing import PortfolioState, compute_position_delta, compute_target_positions
from research.cost_model import CostModel
from research.runner import compute_metrics
from storage.parquet_io import parquet_path, read_bars
from strategies.etf_time_series_momentum import signal as etf
from strategies.ma import signal as ma
from validation.search import declared_search
from validation.wfa.engine import PRESETS, WFATier


def _train(data: pd.DataFrame) -> dict:
    return {}


def _test(data: pd.DataFrame, fitted_params: dict) -> dict:
    returns = data["returns"]
    metrics = compute_metrics(returns, (1 + returns).cumprod(), 1.0)
    return {**metrics, "returns": returns}


def _grid(config: Config):
    candidate = config.raw["paper_candidate"]
    if config.strategy_name == ETF_TSM_STRATEGY:
        return etf.default_params(), etf.sweep_grid(), ["momentum_lookback_days", "vol_lookback_days", "top_n", "max_symbol_weight"]
    if config.strategy_name not in MA_STRATEGIES or len(config.data[0].symbols) != 1:
        raise ValueError("expected one MA symbol or an ETF TSM universe")
    selected = ma.MAParams(**candidate["parameters"])
    pairs = list(itertools.product(candidate["fast_windows"], candidate["slow_windows"]))
    if (not selected.long_only or not pairs or len(set(pairs)) != len(pairs)
            or any(not 0 < fast < slow for fast, slow in pairs)
            or (selected.fast_ma_window, selected.slow_ma_window) not in pairs):
        raise ValueError("declare unique long-only MA trials including the selected pair")
    return selected, [replace(selected, fast_ma_window=f, slow_ma_window=s) for f, s in pairs], ["fast_ma_window", "slow_ma_window"]


def _load(config: Config):
    data = config.data[0]
    frequency = data.bar_frequency_raw
    if frequency not in {"1d", "15min", "5min", "1min"} or (config.strategy_name == ETF_TSM_STRATEGY and frequency != "1d"):
        raise ValueError("unsupported native paper cadence")
    paths = {s: parquet_path(data.storage_dir, s, frequency, source="alpaca") for s in data.symbols}
    frames = {}
    today = datetime.now(NEW_YORK).date()
    for symbol, path in paths.items():
        frame = read_bars(path)
        if frame.empty or frame.index.tz is None or not frame.index.is_unique:
            raise ValueError(f"missing or duplicate history for {symbol}")
        frame = frame.loc[frame.index.date < today]
        if cadence(frequency) is not None:
            local = frame.index.tz_convert(NEW_YORK)
            minutes = local.hour * 60 + local.minute
            days = local.date
            regular = (minutes >= 570) & (minutes < np.where(np.isin(days, list(XNYS_PAPER_CALENDAR.early_closes)), 780, 960))
            frame = frame.loc[regular]
        if (frame.empty or not np.isfinite(frame.to_numpy()).all()
                or (frame[["open", "close", "volume"]] <= 0).any().any()):
            raise ValueError("invalid OHLCV history")
        frames[symbol] = frame
    panel = pd.concat(frames, axis=1, names=["symbol", "field"])
    if panel.isna().any().any():
        raise ValueError("paper trial histories must be aligned")
    return panel, paths


def _replay(config: Config, panel: pd.DataFrame, params, capital: float):
    """Use the next regular bar open as a price proxy, never as observed broker evidence."""
    symbols = config.data[0].symbols
    if isinstance(params, ma.MAParams):
        targets = ma.generate_signals(panel[symbols[0]], params)["position"].to_frame(symbols[0])
    else:
        weights = etf.generate_signals(panel, params).xs("weight", axis=1, level="field")
        targets = weights.shift(1).fillna(0.0).reindex(columns=symbols)
    prices = panel.xs("open", axis=1, level="field")[symbols]
    closes = panel.xs("close", axis=1, level="field")[symbols]
    adv = (closes * panel.xs("volume", axis=1, level="field")).rolling(20, min_periods=1).mean()
    decisions = targets.shift(1).fillna(0.0)
    changes = decisions.ne(decisions.shift()).any(axis=1)
    if isinstance(params, ma.MAParams) and config.portfolio.execution_mode == "continuous_rebalance":
        changes[:] = True
    model = CostModel(config.cost_model)
    contract = execution_contract_for("alpaca", "equity")
    caps = paper_caps_from_config(config)
    cash = capital
    positions = dict.fromkeys(symbols, 0.0)
    trades = []
    deltas = pd.DataFrame(0.0, index=panel.index, columns=symbols)
    cash_changes = pd.Series(0.0, index=panel.index)
    for i in np.flatnonzero(changes):
        if not i:
            continue
        quotes = prices.iloc[i].to_dict()
        equity = cash + sum(q * quotes[s] for s, q in positions.items())
        state = PortfolioState(cash=cash, equity=equity, high_water_mark=max(equity, capital))
        for target in compute_target_positions(decisions.iloc[i].to_dict(), quotes, state, config.portfolio):
            s = target.symbol
            pf = config.portfolio
            delta = compute_position_delta(target, positions[s], execution_mode=pf.execution_mode,
                                           min_notional_delta=pf.min_notional_delta, min_qty_delta=pf.min_qty_delta,
                                           min_pct_position_delta=pf.min_pct_position_delta)
            side = delta["action"]
            if side == "hold":
                continue
            qty = contract.constrain_quantity(abs(delta["delta_qty"]), quotes[s])
            value = qty * quotes[s]
            if not qty or value < pf.min_notional_delta:
                continue
            if value > caps.max_notional_per_order:
                raise ValueError("candidate exceeds the paper order cap at declared account equity")
            signed = qty if side == "buy" else -qty
            fee = model.equity_trade_cost(side=side, price=quotes[s], qty=qty, adv=adv[s].iat[i-1]).total
            paid = signed * quotes[s] + fee
            positions[s] += signed
            cash -= paid
            if (cash < 0 or positions[s] < -1e-9 or
                    sum(abs(q * quotes[k]) for k, q in positions.items()) > caps.max_open_paper_exposure):
                raise ValueError("paper candidate violates cash, long-only or gross exposure limits")
            deltas.at[panel.index[i], s] = signed
            cash_changes.iat[i] -= paid
            trades.append([panel.index[i].isoformat(), s, signed, quotes[s], float(fee)])
    equity = capital + cash_changes.cumsum() + (deltas.cumsum() * closes).sum(axis=1)
    daily = equity.groupby(equity.index.normalize()).last()
    returns = daily / daily.shift(1, fill_value=capital) - 1
    return returns, trades


def evaluate_candidate(config: Config, registry: ExperimentRegistry, label: str) -> Experiment:
    if (config.mode != Mode.PAPER or config.live_deployment.authorized or len(config.data) != 1
            or config.raw.get("paper_data_source") != "alpaca" or config.data[0].adjustment != "split_dividend"
            or config.portfolio.sizing_method != "fixed_fraction" or config.portfolio.dollar_neutral
            or config.live_deployment.allow_short or config.live_deployment.paper_order_type != "market"):
        raise ValueError("paper candidate requires an Alpaca long-only fixed-fraction market configuration")
    validate_tiny_paper_caps(paper_caps_from_config(config))
    data = config.data[0]
    sector_map(config, data.symbols, datetime.now(UTC).date())
    capital = float(config.raw["paper_candidate"]["account_equity"])
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("positive candidate equity required")
    selected, grid, columns = _grid(config)
    panel, paths = _load(config)
    if panel.index[-1] - panel.index[0] < pd.Timedelta(days=730):
        raise ValueError("at least 24 months of private Alpaca history required")
    root = Path(__file__).resolve().parents[1]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    inputs = {s: hashlib.sha256(p.read_bytes()).hexdigest() for s, p in paths.items()}
    costs = asdict(config.cost_model)
    slippage = {k: costs.pop(k) for k in ("slippage_fixed_pct", "slippage_variable_coeff")}
    trials = [asdict(params) for params in grid]
    snapshot = ExperimentSnapshot(
        strategy=config.strategy_name, strategy_template_version=config.strategy_version,
        parameters=asdict(selected), universe=UniverseSpec(tuple(data.symbols), data.asset_class.value),
        data_version=DataVersionSpec("alpaca", data.bar_frequency_raw, digest(inputs), data.adjustment),
        date_range=DateRangeSpec(panel.index[0].isoformat(), panel.index[-1].isoformat()),
        execution_mode=BROKER_PAPER_EXECUTION_MODE, cost_model=costs, slippage_model=slippage,
        risk_profile=asdict(config.risk_limits), portfolio_config=asdict(config.portfolio),
        paper_thresholds={**PAPER_OPS_PASS_WINDOW, "execution_version": execution_version(),
                          "account_equity": capital, "search_sha256": digest(trials)},
        git_commit=commit, config_version="alpaca-iex-paper-v1", random_seed=42,
    )
    results = [_replay(config, panel, trial, capital) for trial in grid]
    series = [returns for returns, _ in results]
    selected_returns, trades = results[grid.index(selected)]
    search = declared_search(trials, series, asdict(selected), search_scope="Complete frozen paper candidate grid, daily net returns")
    sweep = pd.DataFrame([{**trial, **compute_metrics(r, (1+r).cumprod()*capital, capital)}
                          for trial, r in zip(trials, series, strict=True)])
    evaluation = EvaluationInputs(
        selected_returns.to_frame("returns"), _train, _test, sweep, columns, search, paths,
        {"cost_model": costs, "slippage_model": slippage, "price_proxy": "next_regular_bar_open",
         "feed": "iex", "grid": trials, "execution_version": execution_version()},
        PRESETS[WFATier.PRIMARY], 252, initial_capital=capital,
    )
    exp = registry.create(ExperimentDraft(label, snapshot))
    registry.transition_promotion_status(exp.uuid, PromotionStatus.VALIDATION_RUNNING)
    artifacts = ArtifactManager(registry.root)
    try:
        report = run_current_evaluation(exp, evaluation)
        if inputs != {s: hashlib.sha256(p.read_bytes()).hexdigest() for s, p in paths.items()}:
            raise ValueError("trial data changed during evaluation")
        artifacts.write_json(exp.uuid, ArtifactKind.REPLAY_ATTRIBUTION_JSON, {
            "execution_mode": snapshot.execution_mode, "price_proxy": "next_regular_bar_open",
            "broker_parity": "not_established", "inputs": inputs, "trades": trades,
            "ending_equity": float(capital * (1+selected_returns).prod()),
        })
        artifacts.write_json(exp.uuid, ArtifactKind.VALIDATION_REPORT_JSON, report)
    except (ValueError, OSError, ArithmeticError):
        registry.transition_promotion_status(exp.uuid, PromotionStatus.VALIDATION_FAILED)
        raise
    status = PromotionStatus.VALIDATION_PASSED if report["gauntlet"]["passed"] else PromotionStatus.VALIDATION_FAILED
    return registry.transition_promotion_status(exp.uuid, status)
