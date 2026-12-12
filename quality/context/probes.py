"""Run against an isolated, byte-compiled application, never a broker."""
from __future__ import annotations

import contextlib
import io
import json
import math
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch


def download():
    from config.loader import ConfigError, load_config
    from config.schema import AssetClass, DataConfig
    from data import cli
    from storage.schema import init_db

    cfg = load_config('builtin:paper')
    broker = cfg.brokers[0]
    stock = replace(broker, asset_class=AssetClass.EQUITY, name='equities')
    crypto = replace(broker, asset_class=AssetClass.CRYPTO, name='other')
    data = [DataConfig(['ORCL', 'CSCO'], AssetClass.EQUITY), DataConfig(['SOL/USD'], AssetClass.CRYPTO)]
    good = {'status': 'PASS', 'bars': 27, 'stored': True}
    warning = {**good, 'status': 'WARN'}

    def invoke(filter_symbol=None, *, bad=None, omitted=False, unavailable=False, brokers=None, explode=False):
        opened, providers, requested = [], [], []
        output = io.StringIO()
        current = replace(cfg, data=data, brokers=brokers if brokers is not None else [stock, crypto])

        def connect(*args, **kwargs):
            conn = init_db(':memory:')
            opened.append(conn)
            return conn

        def creds(provider):
            providers.append(provider.name)
            if unavailable and provider.name == stock.name:
                raise ConfigError('credentials unavailable')
            return ('offline', 'offline')

        def store(data_config, downloader, **kwargs):
            items = {}
            for symbol in data_config.symbols:
                requested.append(symbol)
                if explode and symbol == 'ORCL':
                    raise OSError('unavailable disk')
                if omitted and symbol == 'CSCO':
                    continue
                items[symbol] = (bad or warning) if symbol == 'CSCO' else good
            return {'symbols': items}

        argv = ['--config', 'offline.toml', 'download']
        if filter_symbol:
            argv += ['--symbol', filter_symbol]
        with (patch.object(cli, 'load_config', return_value=current),
              patch.object(cli, 'build_downloader', return_value=object()),
              patch.object(cli, 'get_broker_creds', creds),
              patch.object(cli, 'download_and_store', store),
              patch('storage.schema.init_db', connect),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(output)):
            try:
                rc = cli.main(argv)
            except Exception as exc:
                rc = type(exc).__name__
        closed = bool(opened)
        for conn in opened:
            try:
                conn.execute('SELECT 1')
            except sqlite3.ProgrammingError:
                continue
            closed = False
            conn.close()
        return {'rc': rc, 'providers': providers, 'requested': requested, 'closed': closed,
                'shown': [s for s in requested if s in output.getvalue()]}

    cases = {
        'normal': invoke(), 'partial': invoke(bad={**good, 'stored': False}),
        'omitted': invoke(omitted=True), 'failure': invoke(bad={**good, 'status': 'FAIL'}),
        'error': invoke(bad={**good, 'status': 'error'}), 'unknown': invoke('MISSING'),
        'no_broker': invoke(brokers=[stock]), 'filter': invoke('CSCO'),
        'no_key': invoke(unavailable=True), 'disk': invoke(explode=True),
    }

    def failed(key):
        return type(cases[key]['rc']) is int and cases[key]['rc'] != 0

    marks = [cases['normal']['rc'] == 0 and cases['normal']['shown'] == ['ORCL', 'CSCO', 'SOL/USD'],
             failed('partial') and 'SOL/USD' in cases['partial']['requested'], failed('omitted'),
             failed('failure') and failed('error'), failed('unknown') and failed('no_broker'),
             cases['filter']['rc'] == 0 and cases['filter']['providers'] == ['equities']
             and cases['filter']['requested'] == ['CSCO'] and not cases['unknown']['providers'],
             failed('no_key') and cases['no_key']['requested'] == ['SOL/USD'],
             cases['disk']['closed'] and cases['disk']['rc'] != 0 and cases['normal']['closed']]
    return cli.__file__, marks, cases


def windows():
    import pandas as pd

    from validation.wfa import engine

    data = pd.DataFrame({'close': range(240)}, index=pd.date_range('2023-02-01', periods=240, tz='UTC'))

    def run(tier, days, broken=False):
        seen, inputs, clean = {}, [], []

        def train(frame):
            return {'last': frame.index.max(), 'number': len(inputs)}

        def observe(frame, params):
            if broken:
                raise ValueError('missing observations')
            clean.append(params['last'] < frame.index.min())
            r = pd.Series([(d.day % 5 - 2 + params['number']) / 1000 for d in frame.index],
                          index=frame.index).iloc[::-1]
            for stamp, value in r.items():
                seen.setdefault(stamp, value)
            inputs.append(r.copy())
            return {'returns': r, 'total_return': float(r.sum()), 'sharpe': 1.2, 'sortino': 1.6}

        config = engine.WFAConfig(tier, '8d' if tier == engine.WFATier.PRIMARY else 'expanding', '9d', '4d')
        result = engine.run_wfa(data.iloc[:days], train, observe, config)
        if broken or not inputs:
            return {'blocked': not result.passed and bool(result.failure_reasons)}
        actual = result.oos_returns
        expected = pd.Series(seen).sort_index()
        pooled = result.aggregate_metrics['oos_sharpe']
        expected_sharpe = float(expected.mean() * math.sqrt(252) / expected.std())
        return {'disjoint': all(clean), 'n': len(actual), 'unique': len(expected),
                'first': actual.sort_index().equals(expected), 'ordered': actual.index.is_monotonic_increasing,
                'pooled': float(pooled), 'expected': expected_sharpe,
                'folds': len(inputs), 'intact': len(inputs) == len(result.folds) and all(
                    f.test_metrics['returns'].equals(original) for f, original in zip(result.folds, inputs, strict=True))}

    main = run(engine.WFATier.PRIMARY, 45)
    try:
        expanded = run(engine.WFATier.EXPANDING, 240)
    except (TypeError, ValueError, OverflowError) as exc:
        expanded = {"error": type(exc).__name__}
    empty = run(engine.WFATier.PRIMARY, 2)
    failure = run(engine.WFATier.PRIMARY, 45, True)
    marks = [main['disjoint'], main['n'] == main['unique'], main['first'], main['ordered'],
             math.isclose(main['pooled'], main['expected'], rel_tol=1e-10), main['intact'] and main['folds'] == 7,
             expanded.get('first', False) and expanded['disjoint'] and expanded['ordered'],
             empty['blocked'] and failure['blocked']]
    return engine.__file__, marks, {'rolling': main, 'expanding': expanded, 'short': empty, 'failed': failure}


if __name__ == '__main__':
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        module, marks, observations = {'windows': windows, 'download': download}[sys.argv[1]]()
    assert Path(module).suffix == '.pyc'
    print(json.dumps({'checks': [bool(m) for m in marks], 'observations': observations}, allow_nan=False))
