"""Playwright Ablation v5 — Autonomous E2E Test Generator & Verifier CLI.

Explores a live web app from a plain-English workflow or YAML TestContract using
Playwright native ARIA perception (with on-stall Set-of-Marks Vision fallback),
emits idiomatic Playwright `.spec.ts`, self-repairs test defects, and verifies
every user action via `playwright-ablation-gate`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main_v5.py",
        description="Generate and ablation-verify trustworthy Playwright E2E tests.",
    )
    intent = parser.add_mutually_exclusive_group(required=True)
    intent.add_argument(
        "--workflow",
        help="Plain-English workflow goal to explore, generate, and verify.",
    )
    intent.add_argument(
        "--contract",
        help="Path to a user-authored YAML/JSON TestContract.",
    )

    parser.add_argument(
        "--url",
        required=False,
        help="Base URL of the application under test (required unless --contract provides start_url).",
    )
    parser.add_argument(
        "--engine",
        choices=["v4"],
        default="v4",
        help="Execution engine (default: v4).",
    )
    parser.add_argument(
        "--emit-style",
        choices=["idiomatic", "pom"],
        default="idiomatic",
        help="Playwright codegen style (default: idiomatic).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output directory for generated spec, trace, and verdict artifacts.",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional explicit run identifier.",
    )
    parser.add_argument(
        "--verify-ablation",
        action="store_true",
        default=False,
        help="Run per-action mutation ablation via standalone playwright-ablation-gate.",
    )
    parser.add_argument(
        "--max-mutations",
        type=int,
        default=8,
        help="Maximum per-action mutations to run per spec (default: 8).",
    )
    parser.add_argument(
        "--max-repair-rounds",
        type=int,
        default=2,
        help="Bounded post-generation self-repair rounds (default: 2).",
    )
    parser.add_argument(
        "--no-auth",
        action="store_true",
        default=False,
        help="Run without saved authentication state.",
    )
    parser.add_argument(
        "--use-auth",
        action="store_true",
        default=False,
        help="Enable authentication state resolution.",
    )
    parser.add_argument(
        "--auth-profile",
        default=None,
        help="Named saved auth profile under .auth/<name>.json to load before navigation.",
    )
    parser.add_argument(
        "--save-auth-profile",
        default=None,
        help="Persist authenticated Playwright storageState to .auth/<name>.json after login succeeds.",
    )
    parser.add_argument(
        "--storage-state",
        default=None,
        help="Explicit path to a Playwright storageState JSON file.",
    )
    parser.add_argument(
        "--reset-state-cmd",
        default=None,
        help="Optional shell command run before replay and between ablation mutants.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        default=False,
        help="Launch browser in headed mode.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.contract and not args.url:
        parser.error("--url is required unless --contract provides start_url")

    from utils.v4_contract_compiler import run_v4_pipeline

    use_auth = (
        True
        if (args.use_auth or args.auth_profile or (args.storage_state and not args.save_auth_profile))
        else False
    )
    if args.no_auth and not args.auth_profile and not args.storage_state:
        use_auth = False

    output_root = Path(args.output).resolve() if args.output else None
    exit_code, summary = asyncio.run(
        run_v4_pipeline(
            base_url=args.url,
            workflow=args.workflow,
            contract_path=args.contract,
            reset_state_cmd=args.reset_state_cmd,
            output_root=output_root,
            headless=not args.headed,
            verify_ablation=args.verify_ablation,
            max_mutations=args.max_mutations,
            use_auth=use_auth,
            run_id=args.run_id,
            emit_style=args.emit_style,
            max_repair_rounds=args.max_repair_rounds,
            auth_profile=args.auth_profile,
            save_auth_profile=args.save_auth_profile,
            storage_state_path=args.storage_state,
            env_values=dict(os.environ),
        )
    )
    print(json.dumps(summary, indent=2))
    return int(exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
