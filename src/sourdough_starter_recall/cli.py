"""Command-line interface for sourdough_starter_recall."""

from __future__ import annotations

import argparse
import copy
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sourdough_starter_recall.recall_pipeline import SourdoughRecallPipeline, load_json_file
from sourdough_starter_recall.starter_policy_vault import PolicyPublishRequest, PolicyRollbackRequest
from sourdough_starter_recall.starter_wal_db import OptimisticVersionConflictError


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser with domain subcommands."""
    parser = argparse.ArgumentParser(
        prog="sourdough_starter_recall",
        description="Live sourdough starter multi-channel recall, dry-ice gate, and IPS ranker CLI",
    )
    parser.add_argument("--db", help="Path to SQLite WAL database file")
    parser.add_argument("--policy", help="Path to coldchain_policy.json")
    parser.add_argument("--seed", help="Path to starter_depot_seed.json")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end clean demonstration and verification")
    sub.add_parser("degraded", help="Run dirty, overlapping, stale, and extreme-value scenarios")

    p_recall = sub.add_parser("recall", help="Execute a live sourdough recall query")
    p_recall.add_argument("--request-id", default="CLI-RECALL-01")
    p_recall.add_argument("--query", required=True, help="Flavor, ratio, and cold-chain query text")
    p_recall.add_argument("--dest", required=True, help="Destination region code (e.g. CN-SH, JP-TYO)")
    p_recall.add_argument("--grade", default="VIP_VACUUM", help="Icepack grade")
    p_recall.add_argument("--ambient-temp", type=float, default=22.0)
    p_recall.add_argument("--request-time", default="2026-12-06T12:00:00Z")
    p_recall.add_argument("--jars", type=int, default=6)
    p_recall.add_argument("--top-k", type=int, default=5)
    p_recall.add_argument("--transit-hours", type=float, default=None)
    p_recall.add_argument("--dryice-kg", type=float, default=None)

    p_policy = sub.add_parser("policy", help="Inspect, publish, or roll back cold-chain policy")
    policy_sub = p_policy.add_subparsers(dest="policy_action", required=True)
    policy_sub.add_parser("state", help="Show active policy edition and config_hash")

    p_pub = policy_sub.add_parser("publish", help="Publish a new policy edition")
    p_pub.add_argument("--expected-version", type=int, required=True)
    p_pub.add_argument("--label", required=True)
    p_pub.add_argument("--actor", default="cli-operator")
    p_pub.add_argument("--note", default="CLI policy rollout")
    p_pub.add_argument("--temperature", type=float, default=None, help="Override IPS temperature")

    p_rb = policy_sub.add_parser("rollback", help="Roll back to a target policy version")
    p_rb.add_argument("--target-version", type=int, required=True)
    p_rb.add_argument("--expected-version", type=int, required=True)
    p_rb.add_argument("--actor", default="cli-operator")
    p_rb.add_argument("--reason", default="CLI rollback")

    p_eval = sub.add_parser("eval", help="Run offline Recall@k, MRR, NDCG@k evaluation")
    p_eval.add_argument("--cases", default=None, help="Path to evaluation JSON file")
    p_eval.add_argument("--k", type=int, default=3)

    p_int = sub.add_parser(
        "intercept",
        help="Run release-linked multi-channel recall and print the verifiable interception list",
    )
    p_int.add_argument(
        "--batch",
        default=None,
        help="Path to interception batch JSON (default: sample_data/interception_batch.json)",
    )

    return parser


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    """Run CLI command and return exit status code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = SourdoughRecallPipeline(db_path=args.db, policy_path=args.policy, seed_path=args.seed)

    if args.command == "demo":
        _print_json(pipeline.run_demo())
        return 0

    if args.command == "degraded":
        _print_json(pipeline.run_degraded_scenarios())
        return 0

    if args.command == "recall":
        payload: dict[str, Any] = {
            "request_id": args.request_id,
            "query": args.query,
            "destination_code": args.dest,
            "icepack_grade": args.grade,
            "ambient_temp_c": args.ambient_temp,
            "request_time": args.request_time,
            "requested_jars": args.jars,
        }
        if args.transit_hours is not None:
            payload["transit_hours"] = args.transit_hours
        if args.dryice_kg is not None:
            payload["dryice_kg"] = args.dryice_kg
        _print_json(pipeline.execute_recall(payload, top_k=args.top_k))
        return 0

    if args.command == "policy":
        if args.policy_action == "state":
            _print_json(asdict(pipeline.policy_vault.get_snapshot()))
            return 0
        if args.policy_action == "publish":
            snap = pipeline.policy_vault.get_snapshot()
            new_payload = copy.deepcopy(snap.payload)
            if args.temperature is not None:
                new_payload.setdefault("ips_config", {})["temperature"] = float(args.temperature)
            try:
                receipt = pipeline.policy_vault.publish_policy(
                    PolicyPublishRequest(
                        expected_version=args.expected_version,
                        edition_label=args.label,
                        payload=new_payload,
                        actor=args.actor,
                        note=args.note,
                    )
                )
            except OptimisticVersionConflictError as exc:
                _print_json({"error": str(exc), "code": "VERSION_CONFLICT"})
                return 2
            _print_json(asdict(receipt))
            return 0
        if args.policy_action == "rollback":
            try:
                receipt = pipeline.policy_vault.rollback_policy(
                    PolicyRollbackRequest(
                        target_version=args.target_version,
                        expected_version=args.expected_version,
                        actor=args.actor,
                        reason=args.reason,
                    )
                )
            except (OptimisticVersionConflictError, ValueError) as exc:
                _print_json({"error": str(exc), "code": "ROLLBACK_FAILED"})
                return 2
            _print_json(asdict(receipt))
            return 0

    if args.command == "eval":
        cases_path = Path(args.cases) if args.cases else (pipeline.root_dir / "sample_data/starter_eval_cases.json")
        raw = load_json_file(cases_path)
        k_val = int(args.k or raw.get("k", 3))
        _print_json(pipeline.run_eval_cases(raw["cases"], k=k_val))
        return 0

    if args.command == "intercept":
        batch_path = Path(args.batch) if args.batch else (
            pipeline.root_dir / "sample_data/interception_batch.json"
        )
        batch = load_json_file(batch_path)
        _print_json(pipeline.run_release_interception(batch))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
