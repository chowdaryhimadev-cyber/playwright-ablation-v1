"""Lightweight MCP stdio server (JSON-RPC 2.0) exposing v4 QA tools to coding agents.

Tools exposed:
  1. `plan_contract(raw_goal, start_url, auth_profile=None)`
  2. `run_v4_tao(contract_yaml_or_path, output_dir, reset_state_cmd=None, use_cache=True)`
  3. `verify_ablation_gate(spec_path, base_url, max_mutations=8, reset_state_cmd=None)`
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from agents.planner_v4 import load_contract, plan_contract_from_goal
from schemas.execution_plan import TestContract
from utils.v4_contract_compiler import run_v4_pipeline
from validators.standalone_ablation_gate import run_standalone_ablation_gate

SERVER_INFO: dict[str, str] = {
    "name": "playwright-ablation-v4",
    "version": "4.0.0-rc1",
}

PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "plan_contract",
        "description": "Decompose a plain-English QA goal once upfront into a validated single-source TestContract (YAML + JSON).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_goal": {"type": "string", "description": "Plain-English workflow goal to test."},
                "start_url": {"type": "string", "description": "Initial URL of the application under test."},
                "auth_profile": {"type": ["string", "null"], "description": "Optional auth profile name."},
            },
            "required": ["raw_goal", "start_url"],
        },
    },
    {
        "name": "run_v4_tao",
        "description": "Execute a TestContract through v4 Scoped TAO (with optional step cache), idiomatic Playwright emitter, AST gate, live replay, and single-source contract audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "contract_yaml_or_path": {
                    "type": "string",
                    "description": "Path to a YAML/JSON contract file or inline YAML/JSON contract text.",
                },
                "output_dir": {"type": "string", "description": "Directory for generated spec and verdict JSON."},
                "reset_state_cmd": {"type": ["string", "null"], "description": "Optional DB/state reset command."},
                "use_cache": {"type": "boolean", "default": True, "description": "Enable deterministic intent step cache."},
            },
            "required": ["contract_yaml_or_path", "output_dir"],
        },
    },
    {
        "name": "verify_ablation_gate",
        "description": "Run the frozen standalone playwright-ablation-gate (--per-action --json) against a Playwright spec.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec_path": {"type": "string", "description": "Path to the Playwright .spec.ts file."},
                "base_url": {"type": "string", "description": "Origin/base URL of the target application."},
                "max_mutations": {"type": "integer", "default": 8, "minimum": 1},
                "reset_state_cmd": {"type": ["string", "null"], "description": "Optional reset command between mutants."},
            },
            "required": ["spec_path", "base_url"],
        },
    },
]


def tool_plan_contract(
    raw_goal: str,
    start_url: str,
    auth_profile: str | None = None,
    *,
    llm_callable: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """MCP tool implementation: plan and validate a TestContract."""
    contract = plan_contract_from_goal(
        raw_goal,
        start_url,
        auth_profile=auth_profile,
        llm_callable=llm_callable,
    )
    return {
        "contract_id": contract.contract_id,
        "contract_json": contract.to_yaml_dict(),
        "contract_yaml": contract.to_yaml_str(),
    }


def tool_run_v4_tao(
    contract_yaml_or_path: str,
    output_dir: str,
    reset_state_cmd: str | None = None,
    use_cache: bool = True,
    *,
    decider: Any | None = None,
    env_values: dict[str, str] | None = None,
) -> dict[str, Any]:
    """MCP tool implementation: execute v4 TAO pipeline with idiomatic emitter, cache, and audit."""
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    candidate_path = Path(contract_yaml_or_path)

    tmp_contract_file: Path | None = None
    if candidate_path.is_file():
        resolved_contract_path = candidate_path
    else:
        parsed = TestContract.from_yaml_str(contract_yaml_or_path, validate=True)
        tmp_contract_file = out_root / f"{parsed.contract_id}.contract.yaml"
        tmp_contract_file.write_text(parsed.to_yaml_str(), encoding="utf-8")
        resolved_contract_path = tmp_contract_file

    exit_code, summary = asyncio.run(
        run_v4_pipeline(
            contract_path=resolved_contract_path,
            reset_state_cmd=reset_state_cmd,
            output_root=out_root,
            emit_style="idiomatic",
            use_cache=use_cache,
            decider=decider,
            env_values=env_values,
        )
    )
    return {
        "exit_code": exit_code,
        "status": "PASSED" if exit_code == 0 else "FAILED",
        "spec_path": summary.get("spec_path"),
        "cache_metrics": summary.get("cache_metrics"),
        "contract_audit": summary.get("contract_audit"),
        "summary": summary,
    }


def tool_verify_ablation_gate(
    spec_path: str,
    base_url: str,
    max_mutations: int = 8,
    reset_state_cmd: str | None = None,
    *,
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    """MCP tool implementation: invoke frozen standalone playwright-ablation-gate --per-action."""
    report = run_standalone_ablation_gate(
        Path(spec_path),
        per_action=True,
        max_mutations=max_mutations,
        reset_state_cmd=reset_state_cmd,
        env_extra=env_extra,
        base_url=base_url,
        use_auth=False,
    )
    return {
        "verdict": report.get("verdict"),
        "ast_passed": report.get("ast_passed"),
        "ast_violations": report.get("ast_violations", []),
        "mutation_score": report.get("post_hardening_score"),
        "total_actions_recorded": report.get("total_actions_recorded"),
        "mutants_run": report.get("mutants_run"),
        "killed_count": report.get("killed_count"),
        "survived_count": report.get("survived_count"),
        "infra_count": report.get("infra_count"),
        "mutations": report.get("mutations", []),
    }


def handle_jsonrpc_message(
    msg: dict[str, Any],
    *,
    planner_llm: Callable[[str], str] | None = None,
    tao_decider: Any | None = None,
    env_values: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC 2.0 request and return the JSON-RPC response dict (or None for notifications)."""
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOL_DEFINITIONS},
        }

    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        try:
            if name == "plan_contract":
                out = tool_plan_contract(
                    raw_goal=str(args["raw_goal"]),
                    start_url=str(args["start_url"]),
                    auth_profile=args.get("auth_profile"),
                    llm_callable=planner_llm,
                )
            elif name == "run_v4_tao":
                out = tool_run_v4_tao(
                    contract_yaml_or_path=str(args["contract_yaml_or_path"]),
                    output_dir=str(args["output_dir"]),
                    reset_state_cmd=args.get("reset_state_cmd"),
                    use_cache=bool(args.get("use_cache", True)),
                    decider=tao_decider,
                    env_values=env_values,
                )
            elif name == "verify_ablation_gate":
                out = tool_verify_ablation_gate(
                    spec_path=str(args["spec_path"]),
                    base_url=str(args["base_url"]),
                    max_mutations=int(args.get("max_mutations", 8)),
                    reset_state_cmd=args.get("reset_state_cmd"),
                    env_extra=env_values,
                )
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> None:
    """Run MCP JSON-RPC 2.0 server over stdin/stdout (newline-delimited JSON)."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as parse_err:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {parse_err}"},
            }
            sys.stdout.write(json.dumps(err_resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc_message(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
