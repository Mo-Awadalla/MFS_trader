# Run a paper campaign

Use a private checkout of a reviewed commit on a POSIX host. Keep live authorization off. Use an isolated Alpaca paper account with no existing positions or orders. The service never provisions an account, modifies a historical experiment, or enables live trading.

## Evaluate a new candidate

1. Install the locked dependencies and editable package in a Python 3.12 virtual environment. Keep the checkout at the same absolute path for the entire campaign.
2. Copy `config/paper_candidate.toml` to a private file. Set the sector source, review date, classification, private data directory, and account equity assumption. Review the complete grid and limits before computing results. The example is a hypothesis, not a recommendation. Keep `paper_submit_enabled` false during research.
3. Provide aligned, split and dividend adjusted Alpaca IEX OHLCV history. Use at least 24 months. The template uses native 15-minute bars. `mfs-data --config "$CFG" download` requires separate authorization to access market data. Check the provider, coverage and data rights. Do not substitute Yahoo observations, mix feeds, or publish the cache.
4. Set `CFG` to the reviewed configuration and `REG` to a private registry. Run the evaluation from the source checkout.

```sh
mfs-engine --config "$CFG" paper-evaluate --experiment-root "$REG" --label "$LABEL"
```

Read the new `validation/report.json` and `replay/attribution.json` under the printed experiment UUID. The evaluation uses the next regular bar's opening price as a proxy. It applies fixed-fraction sizing, quantity precision, turnover thresholds and transaction costs. The simulation does not model broker latency or prove fill parity. The original ETF reports and research configuration remain historical. The ETF evaluation path requires a new daily Alpaca configuration, fixed-fraction sizing, the ETF universe and a reviewed sector map.

A failed evaluation stops here. Never change a stored verdict, tune against the result, or promote a simulation fixture. For a passing candidate, review the declared search, model assumptions, replay, costs, account size, order bounds and execution version independently.

## Admit and observe

Use the printed UUID and full hash. `paper-admit` requires manual confirmation and only moves a currently qualified candidate into `paper_ops`. It does not access the broker.

```bash
identity=(--experiment-root "$REG" --experiment-uuid "$UUID" --experiment-hash "$HASH")
mfs-engine --config "$CFG" paper-admit "${identity[@]}" --confirm-paper-ops
mfs-engine --config "$CFG" paper-run "${identity[@]}" --session-id "$DRILLS" --run-sim-drills
```

Review the simulated reject, timeout and reconciliation outcomes. Before broker access, separately authorize the paper configuration, enable paper submission in the private copy and leave live authorization false. Use the same configuration for smoke and all pass windows. Credentials come from the environment. Do not put keys in a command, Git, or the registry.

```bash
mfs-engine --config "$CFG" paper-check "${identity[@]}" --session-kind paper_ops_smoke
```

Broker commands require explicit `--broker alpaca_paper --confirm-paper-broker`. Use `--frequency 15min` for the template, `--out-dir` pointing at the same private directory and a new `--session-id` per completed window. Start the observation-only `--session-kind paper_ops_smoke` with `--window-calendar-days 7 --window-market-sessions 5`. It exercises the actual order interlock in a rolled-back SQLite savepoint. It does not send orders or clear any operator switch. Confirm that `paper_ops_smoke_report.json` passes. A successful process exit alone does not qualify a window.

## Collect reconciled observations

1. Run `paper-check` for `paper_ops_pass`. The runner also checks the account fingerprint after connection. Missing daily, weekly or monthly closing balances, incomplete activity history, stale quotes and invalid sector or correlation inputs block execution. A new paper account may need history before it is eligible.
2. Authorize each `paper_ops_pass` segment independently. Choose finite windows before starting. For example, `--window-market-sessions 1` stops after the first session with an eligible cycle. To collect a full day of 15-minute data use the declared number of cycles, normally `--max-cycles 26` for a full session starting before the open. Account for early closes. Do not size a window to exceed the $25 order, $100 cumulative or $100 open-exposure caps. Cancellation does not refund authority. The per-session limits never reset on restart.
3. Continue on the same ledger with `--previous-pass-session` naming the immediately preceding completed pass segment. Start before the next expected cycle. A missed cycle, overlap, changed configuration, account switch, ledger substitution or unplanned interruption blocks qualification. A completed segment without fills cannot supply slippage proof on its own.
4. Check the latest segment without promoting anything.

```bash
mfs-engine paper-campaign "${identity[@]}" --session-id "$LAST"
```

Require 30 elapsed days, 20 distinct sessions, 100 fully reconciled trades, at least 99.5% completed cycles and no unexplained misses. Review the observed slippage against the configured assumption. Never manufacture trades to meet the threshold. A quiet strategy can take much longer. No command in this procedure promotes to a live stage.

## Supervise and recover

The optional Linux units in `deploy/paper` assume `/opt/mfs`, user `mfs`, `/var/lib/mfs/registry` and `/var/lib/mfs/run`. Provision a persistent local filesystem. Install the unit files and reload systemd. Use root-owned mode 0600 files under `/etc/mfs` for `alpaca.env` and `alerts.env`. Keep broker credentials out of the watchdog. Give the service user read access to `paper.toml`. For each explicitly authorized instance, create `window-<session-id>.env` with `UUID`, `HASH`, `FREQUENCY`, `KIND` and `WINDOW`. The last variable contains only the reviewed window options and optional previous-session link. Starting `mfs-paper@<session-id>.service` is broker authorization. Never enable unattended creation of fresh windows.

Run `paper-watch --db "$DB" --session-id "$SESSION" --once` with `--config "$CFG"` before the subcommand. The watchdog reads the latest attempt heartbeat, including time between bars. Enable Telegram explicitly and use `--test-alert` to test delivery before deployment. Inspect the unit journal for rejected observations and failures. Use `mfs-engine paper-halt --db "$DB" --reason "$REASON"` to persist a halt. Verify the broker's orders and positions independently. The halt never promises cancellation or liquidation.

The hourly timer backs up the SQLite ledger. Run `mfs-engine paper-backup --db "$DB" --destination "$COPY"` for an immediate copy. Retain the checksum, registry, immutable session reports, claims, checkpoint and reviewed source separately on encrypted storage. Rehearse `mfs-engine paper-restore --db "$COPY" --destination "$NEW_PATH"` to a new location. The restored copy is halted. Never replace the active ledger or edit its binding. Reconcile any ambiguous order, account or checkpoint against the broker before authorizing further work. Roll back by stopping the service and restoring the reviewed software version, never by rolling back order history.
