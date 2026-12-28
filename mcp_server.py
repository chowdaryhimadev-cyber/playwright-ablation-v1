"""Production MCP stdio server exposing Playwright Ablation v5 tools via official `mcp` Python SDK.

Production MCP tools (via `MCPServer` over stdio for Claude Code, Codex, Cursor, and Antigravity):
  1. `verify_playwright_spec(spec_path: str, max_mutations: int = 8, baseline_retries: int = 1)`
  2. `generate_verified_test(url: str, goal: str, auth_profile: str = "", max_repair_rounds: int = 2, verify_ablation: bool = True)`
  3. `capture_auth_profile(url: str, login_goal: str, profile_name: str)`

Also retains legacy JSON-RPC helpers (`handle_jsonrpc_message`, `tool_plan_contract`, `tool_run_v4_tao`,
`tool_verify_ablation_gate`) for backward compatibility with v4 contract tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

import anyio
from dotenv import load_dotenv
from mcp import types as mcp_types
from mcp.server.mcpserver import MCPServer
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage

from agents.planner_v4 import plan_contract_from_goal
from schemas.execution_plan import TestContract
from utils.v4_contract_compiler import resolve_auth_profile_path, run_v4_pipeline
from validators.standalone_ablation_gate import run_standalone_ablation_gate

load_dotenv()

REPO_ROOT = Path(__file__).resolve().parent

mcp_app = MCPServer("playwright-ablation-v5")


def _attribute_surviving_action(spec_file: Path, raw_action: str, action_index: int) -> dict[str, Any]:
    """Locate the exact 1-based line number and TypeScript statement in `spec_file` for a surviving action."""
    line_num: int | None = None
    code_line: str = raw_action
    method_m = re.search(r"\b(?:Locator|Page)\.([a-zA-Z0-9_]+)\(", raw_action)
    label_m = re.search(r'(?:name|label|text|placeholder)="([^"]+)"', raw_action)
    method_name = method_m.group(1) if method_m else ""
    target_hint = (label_m.group(1) if label_m else "").strip()

    if spec_file.is_file():
        try:
            src_lines = spec_file.read_text(encoding="utf-8", errors="replace").splitlines()
            for idx, raw_ln in enumerate(src_lines):
                stripped = raw_ln.strip()
                if not stripped or stripped.startswith("//"):
                    continue
                if method_name and f".{method_name}(" not in stripped:
                    continue
                if target_hint and target_hint.lower() not in stripped.lower():
                    continue
                if method_name:
                    line_num = idx + 1
                    code_line = stripped
                    break
        except Exception:
            pass

    fix_hint = (
        "Add an awaited web-first `expect(...)` asserting the observable post-action DOM text, "
        "element state, URL transition, or network response produced by this action (never a pre-submit self-echo)."
    )
    return {
        "action_index": action_index,
        "line": line_num,
        "code": code_line,
        "action": raw_action,
        "fix_hint": fix_hint,
    }


@mcp_app.tool()
def verify_playwright_spec(
    spec_path: str,
    max_mutations: int = 8,
    baseline_retries: int = 1,
    project: str = "",
    base_url: str = "",
    storage_state_path: str = "",
) -> dict[str, Any]:
    """Run static AST honesty checks and per-action mutation ablation on a Playwright `.spec.ts` file."""
    resolved = Path(spec_path).expanduser().resolve()
    clean_project = project.strip() or None
    clean_base_url = base_url.strip() or None
    clean_storage = storage_state_path.strip() or None
    report = run_standalone_ablation_gate(
        resolved,
        per_action=True,
        max_mutations=max(1, int(max_mutations)),
        baseline_retries=max(0, int(baseline_retries)),
        project=clean_project,
        base_url=clean_base_url,
        storage_state_path=clean_storage,
    )
    ast_errors = list(report.get("ast_violations") or [])
    raw_verdict = str(report.get("verdict") or "INFRA_ERROR").upper()

    if not report.get("ast_passed", True) or ast_errors:
        verdict = "AST_ERROR"
    elif raw_verdict == "KILLED":
        verdict = "KILLED"
    elif raw_verdict == "SURVIVED":
        verdict = "SURVIVED"
    else:
        verdict = "INFRA_ERROR"

    surviving_actions: list[dict[str, Any]] = []
    if verdict == "SURVIVED":
        for idx, mut in enumerate(report.get("survived_mutations") or []):
            if not isinstance(mut, dict):
                continue
            raw_act = str(mut.get("action") or "").strip()
            if not raw_act:
                continue
            act_idx = int(mut.get("actionIndex", idx))
            surviving_actions.append(_attribute_surviving_action(resolved, raw_act, act_idx))

    return {
        "verdict": verdict,
        "score": float(report.get("post_hardening_score") or 0.0),
        "killed": int(report.get("killed_count") or 0),
        "total": int(report.get("mutants_run") or 0),
        "ast_errors": ast_errors,
        "surviving_actions": surviving_actions,
    }


@mcp_app.tool()
async def generate_verified_test(
    url: str,
    goal: str,
    auth_profile: str = "",
    max_repair_rounds: int = 2,
    verify_ablation: bool = True,
) -> dict[str, Any]:
    """Explore a live URL for a plain-English goal, emit idiomatic Playwright, self-repair test defects, and verify via per-action ablation."""
    clean_profile = auth_profile.strip() or None
    exit_code, summary = await run_v4_pipeline(
        base_url=url.strip(),
        workflow=goal.strip(),
        auth_profile=clean_profile,
        emit_style="idiomatic",
        verify_ablation=bool(verify_ablation),
        max_mutations=8,
        max_repair_rounds=max(0, int(max_repair_rounds)),
        env_values=dict(os.environ),
    )
    ab_obj = summary.get("ablation") if isinstance(summary.get("ablation"), dict) else {}
    raw_verdict = str(summary.get("verdict") or ("PASSED" if exit_code == 0 else "FAILED"))
    return {
        "verdict": raw_verdict,
        "spec_path": summary.get("spec_path"),
        "ablation_score": ab_obj.get("post_hardening_score"),
        "repair_rounds_used": int(summary.get("repair_rounds_used") or 0),
        "vision_calls_used": int(summary.get("vision_calls_used") or 0),
        "trace_path": summary.get("trace_path"),
    }


@mcp_app.tool()
async def capture_auth_profile(
    url: str,
    login_goal: str,
    profile_name: str,
) -> dict[str, Any]:
    """Execute a login flow once using env credentials (`TEST_EMAIL`/`TEST_PASSWORD`) and persist `.auth/<profile_name>.json` without exposing raw cookies."""
    clean_name = profile_name.strip()
    target_path = resolve_auth_profile_path(clean_name)
    exit_code, summary = await run_v4_pipeline(
        base_url=url.strip(),
        workflow=login_goal.strip(),
        save_auth_profile=clean_name,
        emit_style="idiomatic",
        verify_ablation=False,
        max_repair_rounds=1,
        env_values=dict(os.environ),
    )
    saved_ok = bool(summary.get("tao_all_passed")) and target_path.is_file()
    return {
        "status": "SAVED" if saved_ok else "FAILED",
        "exit_code": exit_code,
        "profile_name": clean_name,
        "profile_path": str(target_path),
        "cookies_saved_count": int(summary.get("saved_cookies_count") or 0),
        "trace_path": summary.get("trace_path"),
    }


# ======================================================================
# Backward-Compatible v4 Contract JSON-RPC Layer
# ======================================================================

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
    """Handle one legacy v4 JSON-RPC 2.0 request and return response dict (or None for notifications)."""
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


async def _serve_stdio_dual_mode() -> None:
    """Serve official MCP SDK stdio sessions while supporting raw empty-params legacy v4 callers."""
    async with stdio_server() as (read_stream, write_stream):
        try:
            first_item = await read_stream.receive()
        except anyio.EndOfStream:
            return

        is_legacy_raw = False
        if isinstance(first_item, SessionMessage):
            raw_msg = first_item.message.model_dump(by_alias=True, exclude_none=True)
            if raw_msg.get("method") == "initialize" and not (raw_msg.get("params") or {}).get("protocolVersion"):
                is_legacy_raw = True

        if is_legacy_raw:
            async with write_stream:
                items: list[SessionMessage | Exception] = [first_item]
                while True:
                    for item in items:
                        if isinstance(item, SessionMessage):
                            req_dict = item.message.model_dump(by_alias=True, exclude_none=True)
                            resp_dict = handle_jsonrpc_message(req_dict)
                            if resp_dict is not None:
                                out_msg = mcp_types.jsonrpc_message_adapter.validate_python(resp_dict)
                                await write_stream.send(SessionMessage(out_msg))
                    items.clear()
                    try:
                        nxt = await read_stream.receive()
                        items.append(nxt)
                    except anyio.EndOfStream:
                        break
            return

        proxy_writer, proxy_reader = anyio.create_memory_object_stream[SessionMessage | Exception](32)

        async def _forward_remaining() -> None:
            async with proxy_writer:
                await proxy_writer.send(first_item)
                async for item in read_stream:
                    await proxy_writer.send(item)

        async with anyio.create_task_group() as tg:
            tg.start_soon(_forward_remaining)
            await mcp_app._lowlevel_server.run(
                proxy_reader,
                write_stream,
                mcp_app._lowlevel_server.create_initialization_options(),
            )
            tg.cancel_scope.cancel()


def run_stdio_server() -> int:
    """Start the production MCP stdio server."""
    anyio.run(_serve_stdio_dual_mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(run_stdio_server())
