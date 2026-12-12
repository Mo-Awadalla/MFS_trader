from __future__ import annotations

import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest

from config.loader import ConfigError, load_config
from experiments.artifacts import ArtifactImmutableError, ArtifactKind, ArtifactManager
from quality.context.probes import download, windows
from scripts.check_repository import violations


@pytest.mark.parametrize('probe', [download, windows])
def test_automation_contract(probe):
    _, checks, observations = probe()
    assert all(checks), observations


def test_immutable_evidence_has_one_winner(tmp_path):
    identifier = str(uuid4())
    barrier = Barrier(6)
    kind = ArtifactKind.VALIDATION_REPORT_JSON

    def publish(index):
        store = ArtifactManager(tmp_path)
        payload = {'writer': index, 'observations': [index] * 4096}
        barrier.wait(timeout=5)
        try:
            store.write_json(identifier, kind, payload, overwrite=True)
        except ArtifactImmutableError:
            return None
        return payload

    with ThreadPoolExecutor(max_workers=6) as workers:
        winners = [value for value in workers.map(publish, range(6)) if value is not None]
    assert winners == [ArtifactManager(tmp_path).read_json(identifier, kind)]
    assert not list(tmp_path.rglob('*.tmp'))


def test_shipped_live_config_cannot_authorize_submission():
    path = Path('config/live.toml')
    policy = tomllib.loads(path.read_text())['live_deployment']
    assert not policy['authorized'] and policy['dry_run_mode'] and not policy.get('allow_short', False)
    with pytest.raises(ConfigError, match='authorized'):
        load_config(path)


@pytest.mark.parametrize('change', [b'altered', None])
def test_repository_gate_rejects_removing_or_rewriting_frozen_results(change):
    name = f'experiments/{uuid4()}/validation/report.json'
    assert violations(name, b'original', change)
    assert not violations(name, None, b'new result')


def test_repository_gate_rejects_new_exposure_without_requiring_annotation_rewrites():
    previous = b'def old(item): return item'
    assert not violations('engine/sample.py', previous, previous + b'\n')
    assert violations('engine/sample.py', previous, previous + b'\ndef foo(key): return key')
    assert not violations('engine/sample.py', previous, previous + b'\ndef foo(key: str) -> str: return key')
    assert violations('experiments/artifacts.py', b'', b'from experiments.registry import ExperimentRegistry')
    assert violations('tests/sample.py', b'', b'patch("sqlite3.connect")')
    assert violations('private/.env.local', None, b'')
    assert violations('keys.py', None, b'ALPACA_API_SECRET = "' + b'X' * 20 + b'"')
    assert not violations('app.py', None, b'header = "APCA-API-KEY-ID"')
