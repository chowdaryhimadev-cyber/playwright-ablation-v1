"""A model decision cannot own or outlive the browser action session."""
import asyncio
import json
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path

from engine.run_workspace import RunWorkspace, subprocess_environment, workspace_scope
from utils.llm_errors import StructuredOutputError


async def request_decision(prompt: str, response_schema: dict, timeout: float = 120.0) -> str:
    """Invoke LLM decision in-process on a worker thread with a hard wall-clock timeout."""
    from utils.llm_client import call_llm
    from utils.llm_errors import DecisionTransportTimeout

    override_model = os.getenv("QA_WORKFLOW_MODEL") or None
    prev_http_timeout = os.environ.get("QA_LLM_HTTP_TIMEOUT")
    os.environ["QA_LLM_HTTP_TIMEOUT"] = str(min(45.0, timeout / 2.5))
    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                call_llm,
                prompt,
                response_schema=response_schema,
                override_model=override_model,
            ),
            timeout=timeout,
        )
    except TimeoutError:
        raise DecisionTransportTimeout(f"Model decision worker exceeded {timeout:.1f}s deadline")
    finally:
        if prev_http_timeout is None:
            os.environ.pop("QA_LLM_HTTP_TIMEOUT", None)
        else:
            os.environ["QA_LLM_HTTP_TIMEOUT"] = prev_http_timeout

    if not isinstance(response, str):
        raise ValueError("Decision worker returned an invalid response")
    return response


def _safe_failure_message(error: Exception) -> str:
    message = str(error)
    for name, value in os.environ.items():
        if value and any(part in name.upper() for part in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "EMAIL")):
            message = message.replace(value, "[REDACTED]")
    message = re.sub(r"(?i)(bearer\s+)[^\s\"']+", r"\1[REDACTED]", message)
    return message[:4096]


def main():
    stage = "request_decode"
    try:
        request = json.load(sys.stdin)
        stage = "workspace_bind"
        owner = (RunWorkspace(os.environ["QA_RUN_ID"], os.environ["BASE_URL"], Path(os.environ["QA_RUN_DIR"]))
                 if os.getenv("QA_RUN_ID") else None)
        with workspace_scope(owner), redirect_stdout(sys.stderr):
            stage = "provider_call"
            from utils.llm_client import call_llm
            response = call_llm(request["prompt"], response_schema=request["response_schema"],
                                override_model=request.get("override_model"))
    except Exception as error:
        sys.stdout.write(json.dumps({"error": {"stage": stage, "error_type": type(error).__name__,
                                              "message": _safe_failure_message(error)}}))
        return 1
    sys.stdout.write(json.dumps({"response": response}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
