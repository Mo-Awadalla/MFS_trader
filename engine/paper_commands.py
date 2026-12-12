"""Operator actions for an explicitly identified paper experiment."""
from __future__ import annotations

import argparse
import json
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config.loader import ConfigError, load_config
from engine.paper_calendar import BROKER_CALENDAR
from engine.paper_evidence import execution_version
from engine.paper_feed import sector_map
from engine.paper_session import (
    PaperSessionGateError,
    evaluate_paper_ops_pass_session,
    require_paper_prerequisites,
    verify_paper_environment,
    verify_paper_lifecycle_gates,
)
from engine.paper_strategy import prepare_paper_strategy, verify_broker_paper_execution_mode
from experiments.artifacts import ArtifactError
from experiments.corrected_evaluations import require_current_qualification
from experiments.models import (
    DuplicateExperimentError,
    ExperimentNotFoundError,
    PromotionStatus,
)
from experiments.operator_confirmations import ExperimentHashMismatchError, verify_experiment_hash
from experiments.registry import ExperimentRegistry


def _run(args: argparse.Namespace) -> int:
    root = Path(args.experiment_root)
    if args.command != "paper-evaluate" and not (root / "index.sqlite").is_file():
        raise ValueError("an existing experiment registry is required")
    with closing(ExperimentRegistry(root)) as registry:
        if args.command == "paper-campaign":
            exp = verify_experiment_hash(registry, args.experiment_uuid, args.experiment_hash)
            require_current_qualification(registry, exp.uuid, exp.experiment_hash)
            report = evaluate_paper_ops_pass_session(registry=registry, experiment=exp, session_id=args.session_id)
            print(json.dumps(report, indent=2))
            return 0 if report["passed"] else 1
        if not args.config:
            raise ValueError("--config must precede the paper command")
        cfg = load_config(args.config, load_env=False)
        if args.command == "paper-evaluate":
            from research.paper_candidate import evaluate_candidate

            exp = evaluate_candidate(cfg, registry, args.label)
            print(f"{exp.uuid} {exp.experiment_hash} {exp.promotion_status.value}")
            return 0 if exp.promotion_status == PromotionStatus.VALIDATION_PASSED else 1
        exp = verify_experiment_hash(registry, args.experiment_uuid, args.experiment_hash)
        require_current_qualification(registry, exp.uuid, exp.experiment_hash)
        verify_broker_paper_execution_mode(cfg, exp)
        symbols = exp.snapshot.universe.symbols
        now = datetime.now(UTC)
        sector_map(cfg, symbols, now.date())
        BROKER_CALENDAR.sessions_between(now.date(), now.date() + timedelta(days=30))
        if exp.snapshot.paper_thresholds.get("execution_version") != execution_version():
            raise ValueError("evaluate a new candidate with the current execution code")
        if cfg.mode.value != "paper" or cfg.live_deployment.authorized:
            raise ValueError("paper-only configuration required")
        if cfg.live_deployment.paper_order_type != "market" or cfg.live_deployment.allow_short:
            raise ValueError("expected long-only market order configuration")
        prepare_paper_strategy(cfg, exp, frequency=exp.snapshot.data_version.bar_frequency, ma_symbol=symbols[0])
        if args.command == "paper-admit":
            if exp.promotion_status != PromotionStatus.VALIDATION_PASSED:
                raise ValueError("only a validation_passed candidate may enter paper_ops")
            if registry.get_kill_switch(exp.uuid):
                raise ValueError("paper admission refused while a kill switch is active")
            registry.transition_promotion_status(exp.uuid, PromotionStatus.PAPER_OPS)
            print(f"{exp.uuid} admitted to paper_ops. No broker connection or orders.")
            return 0
        verify_paper_lifecycle_gates(registry, experiment_uuid=exp.uuid, experiment_hash=exp.experiment_hash)
        verify_paper_environment(cfg)
        require_paper_prerequisites(registry, exp, smoke=args.session_kind == "paper_ops_smoke")
        print("Local prerequisites passed. Account history, quotes and broker identity require runtime checks.")
        return 0


def _command(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except (ConfigError, PaperSessionGateError, ArtifactError, DuplicateExperimentError, ExperimentHashMismatchError,
            ExperimentNotFoundError, ValueError, KeyError, OSError) as exc:
        print(f"{args.command} blocked: {exc}", file=sys.stderr)
        return 1


def register_paper_commands(sub: argparse._SubParsersAction) -> None:
    for name, description in {
        "paper-evaluate": "Freeze a new candidate and run the offline numerical gates",
        "paper-admit": "Manually enter paper_ops without contacting the broker",
        "paper-check": "Check local prerequisites without reading credentials",
        "paper-campaign": "Verify a specific paper campaign without promotion",
    }.items():
        parser = sub.add_parser(name, help=description)
        parser.add_argument("--experiment-root", required=True)
        parser.set_defaults(func=_command)
        if name == "paper-evaluate":
            parser.add_argument("--label", required=True)
            continue
        parser.add_argument("--experiment-uuid", required=True)
        parser.add_argument("--experiment-hash", required=True)
        if name == "paper-admit":
            parser.add_argument("--confirm-paper-ops", action="store_true", required=True)
        if name == "paper-check":
            parser.add_argument("--session-kind", choices=["paper_ops_smoke", "paper_ops_pass"], required=True)
        if name == "paper-campaign":
            parser.add_argument("--session-id", required=True)
