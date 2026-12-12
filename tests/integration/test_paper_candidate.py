from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import tomli_w

from config.loader import load_config
from engine.cli import main
from storage.parquet_io import parquet_path, write_bars


def test_new_candidate_uses_private_input_and_preserves_failure(tmp_path):
    raw = load_config("config/paper_candidate.toml").raw
    raw["paper_risk"].update(source="offline fixture", as_of=datetime.now(UTC).date().isoformat())
    data = raw["data"][0]
    data.update(storage_dir=str(tmp_path / "cache"), bar_frequency_raw="1d")
    config = tmp_path / "paper.toml"
    config.write_text(tomli_w.dumps(raw))
    root = tmp_path / "registry"
    args = ["--config", str(config), "paper-evaluate", "--experiment-root", str(root), "--label", "offline-only"]
    assert main(args) == 1
    assert not list(root.glob("*/metadata.json"))
    index = pd.bdate_range("2020-01-02", periods=900, tz=UTC, name="timestamp")
    prices = 150 + 10 * np.cos(np.arange(len(index)) * 0.14)
    frame = pd.DataFrame({"open": prices, "high": prices + 2, "low": prices - 2,
                          "close": prices + 0.2, "volume": 1000000}, index=index)
    path = parquet_path(data["storage_dir"], "AAPL", "1d", "alpaca")
    write_bars(frame, path)
    assert main(args) == 1
    metadata, = root.glob("*/metadata.json")
    experiment = json.loads(metadata.read_text())
    assert experiment["promotion_status"] == "validation_failed"
    report = json.loads((metadata.parent / "validation/report.json").read_text())
    assert not report["gauntlet"]["passed"]
    prepared = report["evaluation_provenance"]["prepared"]
    assert len(prepared["search"]["trials"]) == 9
    assert Path(prepared["inputs"][0]["path"]) == path
    replay = json.loads((metadata.parent / "replay/attribution.json").read_text())
    assert replay["broker_parity"] == "not_established" and replay["trades"]
    before = metadata.read_bytes()
    assert main(["--config", str(config), "paper-admit", "--experiment-root", str(root),
                 "--experiment-uuid", metadata.parent.name, "--experiment-hash", experiment["experiment_hash"],
                 "--confirm-paper-ops"]) == 1
    assert metadata.read_bytes() == before
