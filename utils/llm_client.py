"""
utils/llm_client.py - Production-grade LLM Client
  FALLBACK_CHAIN: OpenRouter → Gemini Flash → Groq (in priority order).
  Each configured adapter gets at most MAX_ATTEMPTS requests with bounded Retry-After waits.
  Never raises until every provider in the chain is exhausted.
  Stage-transition logger writes to output/pipeline_stage.log for crash triage.
"""
import time
import math
import os
import warnings
import threading
import concurrent.futures
from pathlib import Path
from engine.run_workspace import artifact_path, current_workspace
from dotenv import load_dotenv
from utils.llm_errors import StructuredOutputError

load_dotenv()
warnings.filterwarnings("ignore")


def log_stage(stage: str, detail: str = "") -> None:
    """Phase 0 instrument: timestamp every major pipeline stage transition."""
    try:
        artifact_path("output").mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        line = f"[{ts}] [STAGE] {stage}"
        if detail:
            line += f" | {detail}"
        with open(artifact_path("output/pipeline_stage.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass  # Stage logging is non-critical

# Cost tracking — imported lazily to avoid circular imports
def _track(provider: str, prompt: str, response: str) -> None:
    try:
        from utils.cost_tracker import CostTracker
        CostTracker.get().record(provider, prompt, response)
    except Exception:
        pass  # Cost tracking is non-critical — never break the pipeline

RETRY_LIMIT = 2
MAX_ATTEMPTS = 1 + RETRY_LIMIT  # initial request plus at most two retries
GROQ_ATTEMPTS = MAX_ATTEMPTS
BASE_DELAY   = 5    # seconds — first wait after a 429 (reduced from 10)
MAX_DELAY    = 120  # seconds — hard cap on backoff


def _request_timeout(default: float) -> float:
    override = os.getenv("QA_LLM_HTTP_TIMEOUT")
    if override is None:
        return default
    value = float(override)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("QA_LLM_HTTP_TIMEOUT must be finite and positive")
    return min(default, value)


def _strip_markdown(text: str) -> str:
    """Enterprise Hardening: Aggressive markdown stripping to ensure JSON parses correctly."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.rsplit("```", 1)[0].strip()
    return text


class RateLimiter:
    """
    Token-bucket rate limiter. Shared across ALL call_llm() invocations.
    Enforces a minimum interval between calls to stay within RPM limits.
    Thread-safe for async + subprocess call scenarios.
    """
    def __init__(self, rpm: int):
        # minimum seconds between consecutive calls
        self.min_interval = 60.0 / rpm
        self._last_call   = 0.0
        self._lock        = threading.Lock()

    def wait(self):
        """Sync wait — for thread pool execution."""
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_call
            wait_for = self.min_interval - elapsed
            if wait_for > 0:
                self._last_call = now + wait_for
            else:
                self._last_call = now

        if wait_for > 0:
            time.sleep(wait_for)

    async def async_wait(self):
        """Async wait — use in async contexts to avoid blocking the event loop."""
        import asyncio
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last_call
            wait_for = self.min_interval - elapsed
            if wait_for > 0:
                self._last_call = now + wait_for
            else:
                self._last_call = now

        if wait_for > 0:
            await asyncio.sleep(wait_for)



# OpenRouter paid tier supports 200+ RPM. Free tier is 20 RPM.
# Since user has a paid key, using 200 RPM.
_openrouter_limiter = RateLimiter(rpm=200)
_anthropic_limiter = RateLimiter(rpm=200)
_gemini_limiter = RateLimiter(rpm=10)  # Conservative — free tier is 15 RPM, stay safe
_groq_limiter   = RateLimiter(rpm=30)  # Free tier allows 30 RPM on llama models


def _parse_retry_after(exc) -> float:
    """
    Best-effort extraction of `retry-after` seconds from an exception.
    Both Groq and google-api-core embed this in the exception message or headers.
    """
    msg = str(exc)
    # Common pattern: "retry after 42s" or "Retry-After: 42"
    import re
    m = re.search(r'retry.?after[:\s]+(\d+)', msg, re.IGNORECASE)
    if m:
        return min(float(m.group(1)) + 2, MAX_DELAY)  # bounded provider wait
    return BASE_DELAY


def _call_gemini(prompt: str, response_schema: dict = None) -> str:
    """Call Gemini Flash — primary LLM. Full 429 backoff with retry-after."""
    import google.generativeai as genai
    from google.api_core.exceptions import ResourceExhausted, TooManyRequests

    api_key = os.getenv("GEMINI_API_KEY", "")
    if not api_key or "Example" in api_key:
        raise ValueError("GEMINI_API_KEY not configured in .env")

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel("gemini-2.5-flash")
    json_prompt = (
        f"{prompt}\n\n"
        "IMPORTANT: Respond ONLY with a valid JSON object. No markdown, no explanation."
    )
    if response_schema:
        import json
        json_prompt += f"\nConform to this JSON schema:\n{json.dumps(response_schema, indent=2)}"

    delay = BASE_DELAY
    for attempt in range(MAX_ATTEMPTS):
        _gemini_limiter.wait()
        try:
            response = model.generate_content(json_prompt, request_options={"retry": None, "timeout": _request_timeout(60.0)})
            text = _strip_markdown(response.text)
            return text

        except (ResourceExhausted, TooManyRequests) as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise
            wait = _parse_retry_after(exc)
            print(
                f"[LLMClient] Gemini 429 — retry-after={wait:.0f}s "
                f"(attempt {attempt+1}/{MAX_ATTEMPTS})"
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)

        except Exception:
            raise


_gemini_executor = concurrent.futures.ThreadPoolExecutor(max_workers=3)

def _call_gemini_with_timeout(prompt: str, timeout: float = 60.0) -> str:
    """Wraps _call_gemini with a hard wall-clock timeout to prevent 600s hangs."""
    future = _gemini_executor.submit(_call_gemini, prompt)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise TimeoutError(f"Gemini request timed out after {timeout}s")


def _call_groq(prompt: str, model: str = "llama-3.3-70b-versatile") -> str:
    """Call Groq — secondary fallback. At most two retries to reach Gemini sooner."""
    from groq import Groq, RateLimitError

    client = Groq(timeout=_request_timeout(60.0), max_retries=0)
    delay  = BASE_DELAY

    for attempt in range(GROQ_ATTEMPTS):
        _groq_limiter.wait()
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                response_format={"type": "json_object"},
            )
            return _strip_markdown(response.choices[0].message.content)

        except RateLimitError as exc:
            if attempt == GROQ_ATTEMPTS - 1:
                raise
            wait = _parse_retry_after(exc)
            print(
                f"[LLMClient] Groq 429 -> retry-after={wait:.0f}s "
                f"(attempt {attempt+1}/{GROQ_ATTEMPTS})"
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)

        except Exception:
            raise

def _call_anthropic(prompt: str, model: str = "claude-3-haiku-20240307", response_schema: dict = None) -> str:
    """Call Anthropic natively - new elite primary. Backoff with retry-after."""
    import anthropic
    import json
    
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY not configured in .env")

    client = anthropic.Anthropic(api_key=api_key, timeout=60.0, max_retries=0)
    delay  = BASE_DELAY

    for attempt in range(MAX_ATTEMPTS):
        _anthropic_limiter.wait()
        try:
            kwargs = {
                "model": model,
                "max_tokens": 8192,
                "temperature": 0.1,
                "messages": [{"role": "user", "content": prompt}]
            }
            if response_schema:
                kwargs["tools"] = [{
                    "name": "generate_output",
                    "description": "Generate the required structured JSON output",
                    "input_schema": response_schema
                }]
                kwargs["tool_choice"] = {"type": "tool", "name": "generate_output"}

            response = client.messages.create(**kwargs)
            
            if response_schema:
                for block in response.content:
                    if block.type == 'tool_use' and block.name == 'generate_output':
                        return json.dumps(block.input)
                if response.content and hasattr(response.content[0], 'text'):
                    return _strip_markdown(response.content[0].text)
            else:
                if response.content and hasattr(response.content[0], 'text'):
                    return _strip_markdown(response.content[0].text)
                
            raise ValueError(f"Anthropic returned unexpected response format: {response}")

        except anthropic.RateLimitError as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise
            wait = _parse_retry_after(exc)
            print(
                f"[LLMClient] Anthropic 429 — retry-after={wait:.0f}s "
                f"(attempt {attempt+1}/{MAX_ATTEMPTS})"
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)

        except Exception:
            raise


async def call_llm_with_tools(messages: list[dict], tools: list[dict], execute_tool_fn, override_model: str = None) -> str:
    """
    Executes an LLM loop handling tool calls automatically.
    `execute_tool_fn` is a callback: `async def execute_tool(name: str, args: dict) -> str`
    Respects fallback chain based on available API keys.
    """
    import json
    import os
    import time
    
    max_iterations = 30
    iterations = 0

    if os.getenv("ANTHROPIC_API_KEY"):
        provider = "anthropic"
        from anthropic import AsyncAnthropic
        api_key = os.getenv("ANTHROPIC_API_KEY", "")
        client = AsyncAnthropic(api_key=api_key, timeout=120.0, max_retries=0)
        model = override_model or "claude-3-haiku-20240307"
    elif os.getenv("OPENROUTER_API_KEY"):
        provider = "openrouter"
        from openai import AsyncOpenAI
        api_key = os.getenv("OPENROUTER_API_KEY", "")
        client = AsyncOpenAI(base_url="https://openrouter.ai/api/v1", api_key=api_key, timeout=120.0, max_retries=0)
        model = override_model or "meta-llama/llama-3.3-70b-instruct"
    else:
        raise RuntimeError("[LLMClient] No tool-capable providers configured! Checked ANTHROPIC_API_KEY, OPENROUTER_API_KEY in .env.")
    
    while True:
        iterations += 1
        if iterations > max_iterations:
            raise RuntimeError(f"Max tool iterations ({max_iterations}) reached. Flow exploration aborted. Halting to prevent hallucinated fallbacks.")
            
        for attempt in range(MAX_ATTEMPTS):
            try:
                if provider == "openrouter":
                    await _openrouter_limiter.async_wait()
                    response = await client.chat.completions.create(
                        model=model,
                        messages=messages,
                        tools=tools,
                        tool_choice="auto",
                        temperature=0.1
                    )
                    message = response.choices[0].message
                    messages.append(message)
                    
                    if not message.tool_calls:
                        return message.content or ""
                        
                    for tool_call in message.tool_calls:
                        fn_name = tool_call.function.name
                        args_str = tool_call.function.arguments
                        print(f"[LLMClient] Executing tool: {fn_name}({args_str})")
                        try:
                            args = json.loads(args_str)
                            result = await execute_tool_fn(fn_name, args)
                        except Exception as e:
                            result = f"Error executing tool: {str(e)}"
                            
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call.id,
                            "name": fn_name,
                            "content": str(result)
                        })
                    break # success
                elif provider == "anthropic":
                    await _anthropic_limiter.async_wait()
                    
                    anthropic_messages = []
                    system_prompt = ""
                    for msg in messages:
                        role = getattr(msg, "role", msg.get("role", "") if isinstance(msg, dict) else "")
                        content = getattr(msg, "content", msg.get("content", "") if isinstance(msg, dict) else "")
                        if role == "system":
                            system_prompt += content + "\n"
                        elif role == "tool":
                            anthropic_messages.append({
                                "role": "user",
                                "content": [{
                                    "type": "tool_result",
                                    "tool_use_id": getattr(msg, "tool_call_id", msg.get("tool_call_id", "") if isinstance(msg, dict) else ""),
                                    "content": content
                                }]
                            })
                        elif role == "assistant" and hasattr(msg, "tool_calls") and msg.tool_calls:
                            tool_uses = []
                            for tc in msg.tool_calls:
                                tool_uses.append({
                                    "type": "tool_use",
                                    "id": tc.id,
                                    "name": tc.function.name,
                                    "input": json.loads(tc.function.arguments)
                                })
                            anthropic_messages.append({"role": "assistant", "content": tool_uses})
                        elif role == "assistant":
                            if isinstance(msg, dict) and msg.get("tool_calls"):
                                tool_uses = []
                                for tc in msg["tool_calls"]:
                                    tool_uses.append({
                                        "type": "tool_use",
                                        "id": tc["id"] if isinstance(tc, dict) else getattr(tc, "id"),
                                        "name": tc["function"]["name"] if isinstance(tc, dict) else getattr(tc.function, "name"),
                                        "input": json.loads(tc["function"]["arguments"] if isinstance(tc, dict) else getattr(tc.function, "arguments"))
                                    })
                                anthropic_messages.append({"role": "assistant", "content": tool_uses})
                            else:
                                anthropic_messages.append({"role": role, "content": content})
                        else:
                            anthropic_messages.append({"role": role, "content": content})
                            
                    anthropic_tools = []
                    for t in tools:
                        anthropic_tools.append({
                            "name": t["function"]["name"],
                            "description": t["function"]["description"],
                            "input_schema": t["function"]["parameters"]
                        })
                        
                    kwargs = {
                        "model": model,
                        "max_tokens": 8192,
                        "messages": anthropic_messages,
                        "tools": anthropic_tools,
                        "temperature": 0.1
                    }
                    if system_prompt:
                        kwargs["system"] = system_prompt
                        
                    response = await client.messages.create(**kwargs)
                    
                    has_tool_calls = False
                    assistant_content = ""
                    tool_calls = []
                    
                    for block in response.content:
                        if block.type == "text":
                            assistant_content += block.text
                        elif block.type == "tool_use":
                            has_tool_calls = True
                            class _Func:
                                def __init__(self, name, arguments):
                                    self.name = name
                                    self.arguments = arguments
                            class _TC:
                                def __init__(self, id, function):
                                    self.id = id
                                    self.function = function
                            tool_calls.append(_TC(block.id, _Func(block.name, json.dumps(block.input))))
                            
                    if not has_tool_calls:
                        messages.append({"role": "assistant", "content": assistant_content})
                        return assistant_content
                        
                    class _Msg:
                        def __init__(self, content, tool_calls, role="assistant"):
                            self.content = content
                            self.tool_calls = tool_calls
                            self.role = role
                    messages.append(_Msg(assistant_content, tool_calls))
                    
                    for tc in tool_calls:
                        fn_name = tc.function.name
                        args_str = tc.function.arguments
                        print(f"[LLMClient] Executing tool: {fn_name}({args_str})")
                        try:
                            args = json.loads(args_str)
                            result = await execute_tool_fn(fn_name, args)
                        except Exception as e:
                            result = f"Error executing tool: {str(e)}"
                            
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": fn_name,
                            "content": str(result)
                        })
                    break # success
            except Exception as e:
                is_rate_limit = any(k in str(e).lower() for k in ['429', 'rate limit', 'quota', 'exhausted', 'too many'])
                if attempt == MAX_ATTEMPTS - 1:
                    print(f"[LLMClient] Tool loop error (exhausted retries): {e}")
                    raise
                if is_rate_limit:
                    import asyncio
                    wait = _parse_retry_after(e)
                    print(f"[LLMClient] 429 during tool loop — backoff {wait:.0f}s")
                    await asyncio.sleep(wait)
                else:
                    print(f"[LLMClient] Tool loop error: {e}")
                    raise # For tool loops, fail on non-rate-limit errors


def _is_insufficient_credits_402(exc: Exception) -> bool:
    """Return True when OpenRouter fails with HTTP 402 wallet exhaustion (`Insufficient credits`)."""
    msg = str(exc).lower()
    return "402" in msg and ("insufficient credits" in msg or "openrouter_credits" in msg)


def _parse_affordable_tokens_from_402(exc: Exception) -> int | None:
    """Extract affordable token budget from OpenRouter HTTP 402 credit-ceiling errors."""
    import re
    msg = str(exc)
    if "402" not in msg and "afford" not in msg.lower():
        return None
    m = re.search(r"can only afford\s+(\d+)", msg, re.IGNORECASE)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


def _call_openrouter(
    prompt: str,
    model: str = "meta-llama/llama-3.3-70b-instruct",
    response_schema: dict = None,
    max_tokens: int = 1024,
) -> str:
    """Call OpenRouter — new elite primary. Backoff with retry-after and 1-retry HTTP 402 max_tokens clamping.
    If response_schema is provided, forces tool-calling format for structured output."""
    from openai import OpenAI, RateLimitError
    
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY not configured in .env")

    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        timeout=_request_timeout(60.0),
        max_retries=0,
    )
    delay  = BASE_DELAY
    cur_max_tokens = max(256, int(max_tokens or 1024))
    retried_402 = False

    # Claude/OpenRouter prefers explicit JSON instruction but doesn't strictly support `response_format={"type": "json_object"}` natively for all models, so we prompt heavily.
    json_prompt = (
        f"{prompt}\n\n"
        "IMPORTANT: Respond ONLY with a valid JSON object. No markdown, no explanation."
    )

    for attempt in range(MAX_ATTEMPTS):
        _openrouter_limiter.wait()
        try:
            kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": json_prompt}],
                "temperature": 0.1,
                "max_tokens": cur_max_tokens,
                "timeout": _request_timeout(45.0),
            }
            if response_schema:
                # Force structured output using tool calling pattern
                kwargs["tools"] = [{
                    "type": "function",
                    "function": {
                        "name": "generate_output",
                        "description": "Generate the required JSON output",
                        "parameters": response_schema
                    }
                }]
                kwargs["tool_choice"] = {"type": "function", "function": {"name": "generate_output"}}
                
            response = client.chat.completions.create(**kwargs)
            if not getattr(response, "choices", None):
                raise ValueError(f"OpenRouter API returned a response with no choices: {response}")
            
            if response_schema and response.choices[0].message.tool_calls:
                # Native structured output
                msg_content = response.choices[0].message.tool_calls[0].function.arguments
                return msg_content
            else:
                msg_content = response.choices[0].message.content
                if msg_content is None:
                    raise ValueError("OpenRouter API returned None for content")
                    
                text = _strip_markdown(msg_content)
                return text

        except RateLimitError as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise
            wait = _parse_retry_after(exc)
            print(
                f"[LLMClient] OpenRouter 429 — retry-after={wait:.0f}s "
                f"(attempt {attempt+1}/{MAX_ATTEMPTS})"
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)

        except Exception as exc:
            affordable = _parse_affordable_tokens_from_402(exc)
            if not retried_402 and affordable is not None and affordable > 512:
                clamped = min(cur_max_tokens, max(512, affordable - 128))
                if clamped < cur_max_tokens:
                    retried_402 = True
                    cur_max_tokens = clamped
                    print(f"[LLMClient] OpenRouter 402 — clamping max_tokens to {cur_max_tokens} (affordable={affordable}) and retrying once...")
                    continue
            raise

def _call_openrouter_claude(prompt: str) -> str:
    """Internal call to OpenRouter with Claude model."""
    from openai import OpenAI, RateLimitError
    
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY not configured in .env")
    
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        timeout=60.0,
        max_retries=0,
    )
    
    json_prompt = (
        f"{prompt}\n\n"
        "IMPORTANT: Respond ONLY with a valid JSON object. No markdown, no explanation."
    )
    
    delay = BASE_DELAY
    for attempt in range(MAX_ATTEMPTS):
        _openrouter_limiter.wait()
        try:
            response = client.chat.completions.create(
                model="google/gemini-2.5-flash",
                messages=[{"role": "user", "content": json_prompt}],
                temperature=0.1,
            )
            
            msg_content = response.choices[0].message.content
            text = _strip_markdown(msg_content)
            return text
            
        except RateLimitError as exc:
            if attempt == MAX_ATTEMPTS - 1:
                raise
            wait = _parse_retry_after(exc)
            print(
                f"[LLMClient] OpenRouter Claude 429 — retry-after={wait:.0f}s "
                f"(attempt {attempt+1}/{MAX_ATTEMPTS})"
            )
            time.sleep(wait)
            delay = min(delay * 2, MAX_DELAY)
        except Exception:
            raise

import concurrent.futures

_executor = concurrent.futures.ThreadPoolExecutor(max_workers=5)

def _call_openrouter_with_timeout(prompt: str, timeout: float = 300.0) -> str:
    future = _executor.submit(_call_openrouter, prompt)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise TimeoutError(f"OpenRouter request timed out after {timeout} seconds")

def _call_openrouter_claude_with_timeout(prompt: str, timeout: float = 300.0) -> str:
    """Wraps _call_openrouter_claude with timeout."""
    future = _executor.submit(_call_openrouter_claude, prompt)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise TimeoutError(f"OpenRouter Claude request timed out after {timeout}s")

def _call_anthropic_with_timeout(prompt: str, timeout: float = 45.0) -> str:
    future = _executor.submit(_call_anthropic, prompt)
    try:
        return future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise TimeoutError(f"Anthropic request timed out after {timeout} seconds")

def _log_llm_interaction(prompt: str, response: str, model_name: str):
    try:
        from pathlib import Path
        log_dir = artifact_path("output/logs")
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "llm_trace.log", "a", encoding="utf-8") as f:
            f.write(f"\n{'='*80}\n[{model_name}] PROMPT:\n{prompt}\n{'-'*80}\n[{model_name}] RESPONSE:\n{response}\n{'='*80}\n")
    except Exception:
        pass
    # Record cost — separate try so log failure never blocks cost tracking
    _track(model_name, prompt, response)

def _call_ollama(prompt: str, model: str = "qwen3:coder-7b") -> str:
    """Call a local Ollama instance for zero-cost code review. Falls back to Groq."""
    import urllib.request, json
    url = "http://localhost:11434/api/generate"
    data = json.dumps({
        "model": model,
        "prompt": f"{prompt}\n\nIMPORTANT: Respond ONLY with a valid JSON object. No markdown.",
        "stream": False
    }).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10.0) as response:
            res_data = json.loads(response.read().decode('utf-8'))
            text = _strip_markdown(res_data.get("response", ""))
            _log_llm_interaction(prompt, text, f"Ollama ({model})")
            return text
    except Exception as e:
        print(f"[LLMClient] Ollama {model} failed or unreachable: {e}. Falling back to cloud LLM...")
        return _call_groq(prompt)

def call_llm(
    prompt: str,
    prefer_groq: bool = False,
    override_model: str = None,
    response_schema: dict = None,
    tier: str = "fast",
    max_tokens: int | None = None,
) -> str:
    """
    Primary entry point for all agents.
    Supports tiered routing:
      - tier="fast": routine TAO turns (`QA_TAO_MODEL` or fast OpenRouter chain)
      - tier="reasoning": planning & post-failure repair (`QA_REASONING_MODEL` or strong reasoning model)
    FALLBACK_CHAIN (in order):
      1. Anthropic (if ANTHROPIC_API_KEY set)
      2. OpenRouter (if OPENROUTER_API_KEY set) — default primary
      3. Gemini Flash (if GEMINI_API_KEY set)
      4. Groq (if GROQ_API_KEY set)
    Each adapter owns its retry loop; fallback never restarts an exhausted adapter.
    Never raises until every configured provider is exhausted.
    Returns raw JSON string.
    """
    import os, json, hashlib
    from pathlib import Path

    demo_mode = os.getenv("DEMO_MODE")
    prompt_hash = None
    cache_path = (artifact_path("output/demo_llm_cache.json") if current_workspace()
                  else Path("demo_assets/llm_cache.json"))
    cache = {}
    
    if demo_mode in ("record", "replay"):
        prompt_hash = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
        if cache_path.exists():
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        if demo_mode == "replay" and prompt_hash in cache:
            return cache[prompt_hash]

    chain: list[tuple[str, callable]] = []
    eff_tier = (tier or "fast").strip().lower()
    eff_max_tokens = int(max_tokens) if max_tokens is not None else (2048 if eff_tier == "reasoning" else 1024)
    if not override_model:
        if eff_tier == "reasoning":
            override_model = os.getenv("QA_REASONING_MODEL") or os.getenv("QA_LLM_MODEL")
        else:
            override_model = os.getenv("QA_TAO_MODEL") or os.getenv("QA_LLM_MODEL")

    if os.getenv("ANTHROPIC_API_KEY"):
        anth_model = "claude-3-5-sonnet-latest" if eff_tier == "reasoning" else "claude-3-haiku-20240307"
        chain.append((f"Anthropic ({anth_model})", lambda p, _m=anth_model: _call_anthropic(p, model=_m, response_schema=response_schema)))
        
    if override_model and os.getenv("OPENROUTER_API_KEY"):
        chain.append((f"OpenRouter ({override_model})", lambda p, _m=override_model, _mt=eff_max_tokens: _call_openrouter(p, model=_m, response_schema=response_schema, max_tokens=_mt)))
        for fallback_name, fallback_id in (
            ("OpenRouter (DeepSeek V3.2)", "deepseek/deepseek-v3.2"),
            ("OpenRouter (Qwen3 Coder)", "qwen/qwen3-coder"),
            ("OpenRouter (GPT-4o-mini)", "openai/gpt-4o-mini"),
        ):
            if fallback_id != override_model:
                chain.append((fallback_name, lambda p, _m=fallback_id, _mt=eff_max_tokens: _call_openrouter(p, model=_m, response_schema=response_schema, max_tokens=_mt)))
    elif os.getenv("OPENROUTER_API_KEY"):
        if eff_tier == "reasoning":
            # Strong reasoning tier for Planning & Self-Correction Repair
            chain.append(("OpenRouter (GPT-4o)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="openai/gpt-4o", response_schema=response_schema, max_tokens=_mt)))
            chain.append(("OpenRouter (DeepSeek V3.2)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="deepseek/deepseek-v3.2", response_schema=response_schema, max_tokens=_mt)))
            chain.append(("OpenRouter (Qwen3 Coder)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="qwen/qwen3-coder", response_schema=response_schema, max_tokens=_mt)))
        else:
            # Fast tier for routine TAO turns
            chain.append(("OpenRouter (DeepSeek V3.2)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="deepseek/deepseek-v3.2", response_schema=response_schema, max_tokens=_mt)))
            chain.append(("OpenRouter (Qwen3 Coder)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="qwen/qwen3-coder", response_schema=response_schema, max_tokens=_mt)))
            chain.append(("OpenRouter (DeepSeek V4.1 Flash)", lambda p, _mt=eff_max_tokens: _call_openrouter(p, model="deepseek/deepseek-v4.1-flash", response_schema=response_schema, max_tokens=_mt)))

    if os.getenv("GEMINI_API_KEY"):
        chain.append(("Gemini Flash", lambda p: _call_gemini(p, response_schema=response_schema)))

    if os.getenv("GROQ_API_KEY"):
        chain.append(("Groq", lambda p: _call_groq(p)))

    if not chain:
        raise RuntimeError("[LLMClient] No providers configured! Checked ANTHROPIC_API_KEY, OPENROUTER_API_KEY, GEMINI_API_KEY, GROQ_API_KEY in .env.")

    last_error = None
    skip_openrouter = False
    for provider_name, provider_fn in chain:
        if skip_openrouter and provider_name.startswith("OpenRouter ("):
            continue
        # Each adapter owns retries; replaying it here multiplies requests.
        try:
            res = provider_fn(prompt)
            _log_llm_interaction(prompt, res, provider_name)
            if response_schema is not None:
                # A successful HTTP response is not a successful structured response.
                try:
                    parsed = json.loads(res)
                except (ValueError, TypeError):
                    raise StructuredOutputError("Structured provider output must be valid JSON") from None
                if not isinstance(parsed, dict):
                    raise StructuredOutputError("Structured provider output must be a JSON object")
                from jsonschema import validate, ValidationError
                try:
                    validate(parsed, response_schema)
                except ValidationError:
                    raise StructuredOutputError("Structured provider output does not satisfy the supplied response schema") from None
            if provider_name != chain[0][0]:
                print(f"[LLMClient] Success via {provider_name}")
            if demo_mode == "record" and prompt_hash:
                cache[prompt_hash] = res
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(cache, indent=2), encoding="utf-8")
            return res
        except Exception as exc:
            last_error = exc
            if provider_name.startswith("OpenRouter (") and _is_insufficient_credits_402(exc):
                skip_openrouter = True
                print(
                    "[LLMClient] openrouter_credits_exhausted_falling_back: OpenRouter returned HTTP 402 Insufficient credits; "
                    "skipping remaining OpenRouter entries and falling back to next configured provider..."
                )
            else:
                print(f"[LLMClient] {provider_name} exhausted or failed. Trying next provider...")

    if isinstance(last_error, StructuredOutputError):
        raise StructuredOutputError(str(last_error)) from None
    from openai import APITimeoutError
    if isinstance(last_error, (APITimeoutError, TimeoutError)):
        from utils.llm_errors import DecisionTransportTimeout
        raise DecisionTransportTimeout("Provider decision request timed out") from None
    raise RuntimeError(
        f"[LLMClient] All providers in fallback chain exhausted. Last error: {last_error}"
    )

def call_multimodal_llm(
    prompt: str,
    image_base64: str,
    model: str = "google/gemini-2.5-flash",
    max_tokens: int = 1024,
) -> str:
    """Call an LLM with both text and image via OpenRouter vision model with bounded max_tokens and 1-retry 402 clamping."""
    json_prompt = (
        f"{prompt}\n\n"
        "IMPORTANT: Respond ONLY with a valid JSON object. No markdown, no explanation. "
        "Keep the 'thought_process' extremely brief (1-3 sentences max) to avoid truncation."
    )

    from openai import OpenAI
    or_key = os.getenv("OPENROUTER_API_KEY", "")
    if not or_key:
        return call_llm(prompt, max_tokens=max_tokens) # fallback if no openrouter key
        
    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=or_key, timeout=120.0, max_retries=0)
    cur_max_tokens = max(256, int(max_tokens or 1024))
    
    for attempt in range(2):
        try:
            response = client.chat.completions.create(
                model=model,
                messages=[{
                    "role": "user", 
                    "content": [
                        {"type": "text", "text": json_prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_base64}"}}
                    ]
                }],
                temperature=0.1,
                max_tokens=cur_max_tokens,
            )
            text = _strip_markdown(response.choices[0].message.content)
            _log_llm_interaction(prompt, text, f"Multimodal-OpenRouter-{model}")
            return text
        except Exception as e:
            affordable = _parse_affordable_tokens_from_402(e)
            if attempt == 0 and affordable is not None and affordable > 512:
                clamped = min(cur_max_tokens, max(512, affordable - 128))
                if clamped < cur_max_tokens:
                    cur_max_tokens = clamped
                    print(f"[LLMClient] Multimodal OpenRouter 402 — clamping max_tokens to {cur_max_tokens} and retrying once...")
                    continue
            if _is_insufficient_credits_402(e):
                print("[LLMClient] openrouter_credits_exhausted_falling_back: Multimodal OpenRouter hit HTTP 402; checking Gemini vision / fallback...")
            else:
                print(f"[LLMClient] Multimodal OpenRouter call failed: {e}")
            gem_key = (os.getenv("GEMINI_API_KEY") or "").strip()
            if gem_key and "Example" not in gem_key:
                try:
                    import base64 as _b64
                    import google.generativeai as genai

                    genai.configure(api_key=gem_key)
                    g_model = genai.GenerativeModel("gemini-2.5-flash")
                    img_part = {"mime_type": "image/png", "data": _b64.b64decode(image_base64)}
                    g_resp = g_model.generate_content([json_prompt, img_part], request_options={"retry": None, "timeout": _request_timeout(60.0)})
                    g_txt = _strip_markdown(g_resp.text)
                    _log_llm_interaction(prompt, g_txt, "Multimodal-Gemini-2.5-Flash")
                    return g_txt
                except Exception as ge:
                    print(f"[LLMClient] Multimodal Gemini fallback failed: {ge}")
            return call_llm(prompt, max_tokens=cur_max_tokens)

