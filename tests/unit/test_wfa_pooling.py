from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from validation.wfa.engine import WFAConfig, WFATier, run_wfa


@pytest.mark.parametrize('positional', ['range', 'integer', 'timestamps'])
def test_earliest_forecast_by_observation_not_fold_row_number(positional):
    index = pd.date_range('2025-01-01', periods=17, tz='America/New_York')
    data = pd.DataFrame({'value': np.arange(17)}, index=index)
    original = []

    def predict(frame, params):
        assert frame.index.min() > params['last']
        values = frame['value'].astype(float) + len(original) * 100
        if positional == 'range':
            values = values.reset_index(drop=True)
        elif positional == 'integer':
            values.index = pd.Index(np.arange(len(frame)), dtype='int64')
        else:
            values = values.iloc[::-1]
        original.append(values.copy())
        return {'returns': values, 'total_return': 0.01}

    result = run_wfa(data, lambda train: {'last': train.index.max()}, predict,
                     WFAConfig(WFATier.PRIMARY, '4d', '6d', '3d'))
    assert result.num_folds == 3
    assert result.oos_returns.index.equals(index[4:])
    assert result.oos_returns.tolist() == [4, 5, 6, 7, 8, 9, 10, 111, 112, 113, 214, 215, 216]
    for frame, fold in zip(original, result.folds, strict=True):
        pd.testing.assert_series_equal(frame, fold.test_metrics['returns'])


def test_partial_positional_forecasts_cannot_be_misattributed():
    data = pd.DataFrame({'value': range(20)}, index=pd.date_range('2025-01-01', periods=20))
    result = run_wfa(data, lambda train: {}, lambda frame, params: {'returns': pd.Series([0.1, 0.2])},
                     WFAConfig(WFATier.PRIMARY, '4d', '6d', '3d'))
    assert not result.passed
    assert result.oos_returns.empty
    assert any('positional' in reason for reason in result.failure_reasons)
