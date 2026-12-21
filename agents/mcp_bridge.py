"""
agents/mcp_bridge.py
====================
Native Playwright Python Bridge wrapper over the official @playwright/mcp node server.
"""
from __future__ import annotations

from engine.run_workspace import artifact_path, current_workspace, owned_state_path
import asyncio
import base64
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from logger import StructuredLogger
from utils.naming import get_auth_state_path, get_domain_slug

log = StructuredLogger("MCPBridge")


def _env_timeout_seconds(env_name: str, default: float) -> float:
    """Parse a positive finite float timeout from the environment."""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if 0 < val < math.inf else default
    except ValueError:
        return default


FAST_MCP_TOOL_TIMEOUT_S = _env_timeout_seconds("QA_MCP_FAST_TIMEOUT_S", 15.0)
SLOW_MCP_TOOL_TIMEOUT_S = _env_timeout_seconds("QA_MCP_SLOW_TIMEOUT_S", 25.0)
NAVIGATE_MCP_TOOL_TIMEOUT_S = min(
    SLOW_MCP_TOOL_TIMEOUT_S,
    _env_timeout_seconds("QA_MCP_NAVIGATE_TIMEOUT_S", 25.0),
)
TEARDOWN_GRACE_TIMEOUT_S = _env_timeout_seconds("QA_MCP_TEARDOWN_TIMEOUT_S", 5.0)
SCREENSHOT_MCP_TOOL_TIMEOUT_S = max(
    60.0,
    _env_timeout_seconds("QA_MCP_SCREENSHOT_TIMEOUT_S", 60.0),
)
SLOW_MCP_TOOLS = frozenset({
    "browser_navigate",
    "browser_navigate_back",
    "browser_evaluate",
    "browser_run_code_unsafe",
    "browser_fill_form",
})


def force_kill_process_tree(pid: int | None) -> bool:
    """Force-terminate a subprocess and its entire child tree without hanging."""
    if not pid or pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            res = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            return res.returncode == 0
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return True
        except Exception:
            os.kill(pid, signal.SIGKILL)
            return True
    except Exception:
        return False


def _extract_stdio_child_pid(cm: Any) -> int | None:
    """Best-effort extraction of the spawned MCP subprocess PID from stdio_client's async generator."""
    try:
        gen = getattr(cm, "gen", None)
        frame = getattr(gen, "ag_frame", None)
        if frame is not None:
            proc = frame.f_locals.get("process")
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                return pid
    except Exception:
        pass
    return None


def resolve_tool_timeout(tool_name: str, args: dict[str, Any] | None = None) -> float:
    """Return method-tiered IPC timeout budget for an @playwright/mcp tool call."""
    if tool_name == "browser_take_screenshot":
        return SCREENSHOT_MCP_TOOL_TIMEOUT_S
    if tool_name == "browser_wait_for":
        raw_time = (args or {}).get("time")
        try:
            wait_s = float(raw_time) if raw_time is not None else 5.0
        except (TypeError, ValueError):
            wait_s = 5.0
        return max(FAST_MCP_TOOL_TIMEOUT_S, wait_s + 10.0)
    if tool_name in SLOW_MCP_TOOLS:
        return SLOW_MCP_TOOL_TIMEOUT_S
    return FAST_MCP_TOOL_TIMEOUT_S


def resolve_npx_invocation(platform: str | None = None) -> tuple[str, list[str]]:
    """Return an executable MCP launcher, avoiding direct .cmd spawning on Windows."""
    target_platform = platform or sys.platform
    if target_platform == "win32":
        env_node_dir = os.environ.get("NODE_BIN_DIR", "").strip()
        env_node = str(Path(env_node_dir) / "node.exe") if env_node_dir else None
        node = (
            shutil.which("node.exe")
            or shutil.which("node")
            or (env_node if env_node and Path(env_node).is_file() else None)
        )
        if not node:
            raise FileNotFoundError("Node.js executable was not found on PATH or NODE_BIN_DIR")
        npm_cli = Path(node).resolve().parent / "node_modules" / "npm" / "bin" / "npx-cli.js"
        if not npm_cli.is_file():
            raise FileNotFoundError(f"npm's npx-cli.js was not found beside Node.js: {npm_cli}")
        return node, [str(npm_cli), "-y"]
    return shutil.which("npx") or "npx", ["-y"]


DEFAULT_AD_BLOCK_ORIGINS = (
    "https://pagead2.googlesyndication.com",
    "https://tpc.googlesyndication.com",
    "https://googlesyndication.com",
    "https://googleads.g.doubleclick.net",
    "https://doubleclick.net",
    "https://www.googleadservices.com",
    "https://googleadservices.com",
    "https://adservice.google.com",
    "https://ep1.adtrafficquality.google",
    "https://ep2.adtrafficquality.google",
    "https://adtrafficquality.google",
)


def build_mcp_ad_block_args() -> list[str]:
    """Return @playwright/mcp --blocked-origins args unless QA_BLOCK_AD_HOSTS=0."""
    if os.environ.get("QA_BLOCK_AD_HOSTS", "1").strip() == "0":
        return []
    return ["--blocked-origins", ";".join(DEFAULT_AD_BLOCK_ORIGINS)]


class PlaywrightMCPBridge:
    def __init__(
        self,
        base_url: str | None = None,
        auth_path: Path | str | None = None,
        use_auth: bool = True,
        headless: bool = True,
        storage_state_path: Path | str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        ignore_https_errors: bool | None = None,
    ):
        self.use_auth = use_auth
        self.headless = headless
        self.base_url = base_url
        if ignore_https_errors is None:
            self.ignore_https_errors = os.environ.get("QA_IGNORE_HTTPS_ERRORS", "0").strip().lower() in (
                "1", "true", "yes", "on"
            )
        else:
            self.ignore_https_errors = bool(ignore_https_errors)
        self.storage_state_path = Path(storage_state_path).resolve() if storage_state_path else None
        self.extra_http_headers: dict[str, str] = {}
        if extra_http_headers:
            for k, v in extra_http_headers.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raise ValueError("extra_http_headers keys and values must be strings")
                if "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                    raise ValueError("CR/LF characters are not allowed in extra_http_headers")
                if k.strip():
                    self.extra_http_headers[k] = v
        self._applied_extra_http_headers: dict[str, str] | None = None
        self._connected = False
        self._exit_stack = None
        self._server_pid: int | None = None
        self.session = None
        # Resolve domain-isolated auth storage state path
        if auth_path:
            self.auth_path = Path(auth_path)
        elif os.getenv("AUTH_STATE_PATH") and current_workspace() is None:
            self.auth_path = Path(os.environ["AUTH_STATE_PATH"])
        elif base_url:
            self.auth_path = get_auth_state_path(base_url)
        else:
            self.auth_path = artifact_path("playwright/.auth/default.json")
        self.auth_path = owned_state_path(self.auth_path)
        self.auth_path.parent.mkdir(parents=True, exist_ok=True)

    async def connect(self) -> None:
        if self._connected:
            return
        log.info("mcp_connecting", server="@playwright/mcp")
        command, args = resolve_npx_invocation()
        args.append("@playwright/mcp")
        args.append("--caps=testing")
        args.extend(build_mcp_ad_block_args())
        # Always enforce deterministic desktop viewport so responsive React sidebars/filters stay visible
        args.extend(["--viewport-size", "1280x720"])
        if self.headless:
            args.append("--headless")
        if self.ignore_https_errors:
            args.append("--ignore-https-errors")
        if self.storage_state_path is not None:
            args.append("--isolated")
            args.extend(["--storage-state", str(self.storage_state_path)])
            log.info("storage_state_injected", path=str(self.storage_state_path))
        elif self.use_auth:
            # Use persistent profile to support IndexedDB (Firebase)
            profile_path = artifact_path("playwright/.profile")
            profile_path.mkdir(parents=True, exist_ok=True)
            # Remove stale SingletonLock if previous run died abruptly
            for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                lock_file = profile_path / lock_name
                if lock_file.exists():
                    try:
                        lock_file.unlink(missing_ok=True)
                    except Exception:
                        pass
            args.extend(["--user-data-dir", str(profile_path.resolve())])
            log.info("auth_profile_injected", path=str(profile_path))
        else:
            args.append("--isolated")

        node_dir = str(Path(command).resolve().parent)
        child_env = dict(os.environ)
        child_env["PATH"] = f"{node_dir};{child_env.get('PATH', '')}"
        child_env["PLAYWRIGHT_MCP_HEADLESS"] = "true" if self.headless else "false"

        self.server_params = StdioServerParameters(
            command=command,
            args=args,
            env=child_env,
        )
        self._exit_stack = AsyncExitStack()
        try:
            stdio_cm = stdio_client(self.server_params)
            self.stdio_transport = await self._exit_stack.enter_async_context(stdio_cm)
            self._server_pid = _extract_stdio_child_pid(stdio_cm)
            self.read, self.write = self.stdio_transport
            self.session = await self._exit_stack.enter_async_context(
                ClientSession(self.read, self.write)
            )
            await asyncio.wait_for(self.session.initialize(), timeout=SLOW_MCP_TOOL_TIMEOUT_S)
            self._connected = True
            tools = await asyncio.wait_for(self.session.list_tools(), timeout=FAST_MCP_TOOL_TIMEOUT_S)
            log.info("mcp_connected", tools=[t.name for t in tools.tools], server_pid=self._server_pid)
            if self.extra_http_headers:
                await self.apply_extra_http_headers(self.extra_http_headers)
        except Exception as e:
            await self.disconnect()
            raise RuntimeError(f"Failed to connect to @playwright/mcp: {e}")

    async def apply_extra_http_headers(self, headers: dict[str, str] | None = None) -> bool:
        """Apply extra HTTP headers onto the active Playwright browser context before navigation."""
        hdrs = dict(headers if headers is not None else self.extra_http_headers)
        if not hdrs or not self._connected:
            return False
        for k, v in hdrs.items():
            if not isinstance(k, str) or not isinstance(v, str) or "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                raise ValueError("Invalid extra_http_headers entry")
        headers_json = json.dumps(hdrs, ensure_ascii=False)
        code = f"async (page) => {{ await page.context().setExtraHTTPHeaders({headers_json}); return true; }}"
        try:
            await self.call_tool("browser_run_code_unsafe", {"code": code})
            self._applied_extra_http_headers = dict(hdrs)
            log.info("extra_http_headers_applied", count=len(hdrs), keys=sorted(hdrs.keys()))
            return True
        except Exception as exc:
            log.warning("extra_http_headers_apply_failed", error=str(exc))
            return False

    async def save_storage_state(self, path: Path | str | None = None) -> bool:
        """Persist current Playwright context storageState (cookies + localStorage) to disk."""
        target_path = Path(path) if path else self.auth_path
        target_path.parent.mkdir(parents=True, exist_ok=True)
        if self._connected and self.session is not None:
            try:
                raw = await self.call_tool(
                    "browser_run_code_unsafe",
                    {"code": "async (page) => JSON.stringify(await page.context().storageState())"},
                )
                txt = str(raw or "")
                if "### Result" in txt:
                    txt = txt.split("### Result", 1)[-1].split("### Ran", 1)[0].strip()
                if txt.startswith('"') and txt.endswith('"'):
                    txt = json.loads(txt)
                parsed = json.loads(txt) if isinstance(txt, str) else txt
                if isinstance(parsed, dict) and "cookies" in parsed and "origins" in parsed:
                    target_path.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
                    log.info("auth_profile_persisted", path=str(target_path), cookies=len(parsed["cookies"]))
                    return True
            except Exception:
                pass
        if not target_path.exists():
            target_path.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
        log.info("auth_profile_persisted")
        return True

    async def force_login(self, url: str) -> None:
        """
        React-compatible login via the active MCP browser.
        Uses native prototype value setter so React controlled inputs fire onChange
        and enable the submit button.
        """
        email = os.getenv("TEST_EMAIL") or os.getenv("TEST_USERNAME")
        password = os.getenv("TEST_PASSWORD")
        if not email or not password:
            log.warning(
                "auth_missing_env",
                msg="TEST_EMAIL/TEST_USERNAME or TEST_PASSWORD not set, skipping dynamic auth",
            )
            return

        log.info("mcp_force_login", step="navigating_to_auth_url", url=url)
        await self.call_tool("browser_navigate", {"url": url})
        await asyncio.sleep(3)

        log.info("mcp_force_login", step="dismissing_overlays")
        DISMISS_MODAL_FN = """
        () => {
            const DISMISS_WORDS = ['accept', 'close', 'dismiss', 'ok', 'got it', 'agree', 'continue'];
            const candidates = Array.from(document.querySelectorAll('button, [role="button"]'));
            for (const b of candidates) {
                const isVisible = typeof b.checkVisibility === 'function'
                    ? b.checkVisibility({ opacityProperty: true, visibilityProperty: true })
                    : ((b.offsetParent !== null) || (b.offsetWidth > 0 && b.offsetHeight > 0));
                if (!isVisible || b.disabled) continue;
                const text = (b.innerText || b.textContent || '').trim().toLowerCase();
                const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
                if (DISMISS_WORDS.some(w => text === w || aria === w || (text.length < 40 && text.startsWith(w)))) {
                    b.click();
                    return true;
                }
            }
            return false;
        }
        """
        await self.call_tool("browser_evaluate", {"function": DISMISS_MODAL_FN})
        await asyncio.sleep(1)

        log.info("mcp_force_login", step="filling_credentials_react_compatible")
        REACT_FILL_FN = (
            """
            () => {
                function setReactInputValue(el, value) {
                    let desc = null;
                    if (el instanceof HTMLInputElement) {
                        desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                    } else if (el instanceof HTMLTextAreaElement) {
                        desc = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
                    }
                    if (desc && desc.set) {
                        try { desc.set.call(el, value); } catch (_) { el.value = value; }
                    } else {
                        el.value = value;
                    }
                    el.dispatchEvent(new Event('input',  { bubbles: true, cancelable: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true, cancelable: true }));
                }
                const emailInput = document.querySelector('input[type="email"], input[name="email"], input[name="username"], input[id="username"], input[id="email"], input[autocomplete="email"], input[autocomplete="username"]');
                const passInput  = document.querySelector('input[type="password"], input[name="password"], input[autocomplete="current-password"]');
                if (emailInput) setReactInputValue(emailInput, __EMAIL_JSON__);
                if (passInput)  setReactInputValue(passInput,  __PASSWORD_JSON__);
                return { emailFound: !!emailInput, passFound: !!passInput };
            }
            """
            .replace("__EMAIL_JSON__", json.dumps(email))
            .replace("__PASSWORD_JSON__", json.dumps(password))
        )
        fill_result = await self.call_tool("browser_evaluate", {"function": REACT_FILL_FN})
        log.info("mcp_force_login", step="fill_result", result=str(fill_result)[:200])
        await asyncio.sleep(1)

        log.info("mcp_force_login", step="submitting_form")
        SUBMIT_FN = """
        () => {
            const allButtons = Array.from(document.querySelectorAll('button, input[type="submit"]'));
            const visible = allButtons.filter(b => {
                const r = b.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && !b.disabled;
            });
            const byText = visible.find(b => {
                const t = (b.innerText || b.textContent || b.value || '').trim().toLowerCase();
                return t.includes('sign in') || t.includes('log in') || t.includes('login') || t.includes('continue');
            });
            const passwordField = document.querySelector('input[type="password"]');
            let byType = null;
            if (passwordField && passwordField.form) {
                const formButtons = Array.from(passwordField.form.querySelectorAll('button, input[type="submit"]'));
                byType = formButtons.find(b => b.type === 'submit' && visible.includes(b));
            } else {
                byType = visible.find(b => b.type === 'submit');
            }
            const target = byText || byType;
            if (target) { target.click(); return target.innerText || target.value || 'clicked'; }
            const form = document.querySelector('form');
            if (form) { form.submit(); return 'form_submit'; }
            return null;
        }
        """
        submit_result = await self.call_tool("browser_evaluate", {"function": SUBMIT_FN})
        log.info("mcp_force_login", step="submit_result", result=str(submit_result)[:200])
        log.info("mcp_force_login", step="waiting_for_auth_settle")
        await asyncio.sleep(6)

        saved = await self.save_storage_state()
        if saved:
            log.info("mcp_force_login", step="auth_state_saved", path=str(self.auth_path))
        else:
            log.warning("mcp_force_login", step="auth_state_save_failed")

    async def disconnect(self) -> None:
        if not self._connected and self._exit_stack is None and self._server_pid is None:
            return
        pid = self._server_pid
        timed_out = False
        if self._exit_stack is not None:
            try:
                await asyncio.wait_for(self._exit_stack.aclose(), timeout=TEARDOWN_GRACE_TIMEOUT_S)
            except (TimeoutError, asyncio.TimeoutError):
                timed_out = True
                log.warning("mcp_disconnect_timeout_force_kill", pid=pid, timeout_s=TEARDOWN_GRACE_TIMEOUT_S)
            except Exception as exc:
                log.warning("mcp_disconnect_error", pid=pid, error=str(exc))
        if pid is not None and (timed_out or sys.platform == "win32"):
            force_kill_process_tree(pid)
        self.session = None
        self._exit_stack = None
        self._server_pid = None
        self._connected = False
        log.info("mcp_disconnected", force_killed=timed_out)

    async def _capture_live_frame_best_effort(self) -> None:
        """Optionally update live_frame.png when QA_LIVE_FRAME=1, bounded by a 3s cap."""
        if os.environ.get("QA_LIVE_FRAME", "0").strip() != "1":
            return
        try:
            snap = await asyncio.wait_for(
                self.session.call_tool("browser_take_screenshot", arguments={}),
                timeout=3.0,
            )
            if snap and hasattr(snap, "content"):
                for item in snap.content:
                    data = getattr(item, "data", None)
                    if data and getattr(item, "type", None) == "image":
                        raw_img = base64.b64decode(data)
                        target_paths = [Path("output/live_frame.png")]
                        try:
                            ap = artifact_path("output/live_frame.png")
                            if ap not in target_paths:
                                target_paths.append(ap)
                        except Exception:
                            pass
                        for tp in target_paths:
                            tp.parent.mkdir(parents=True, exist_ok=True)
                            tp.write_bytes(raw_img)
                        break
        except Exception:
            pass

    async def install_mutation_observer(self) -> bool:
        """Idempotently install the in-browser MutationObserver buffer via browser_evaluate."""
        try:
            from agents.explorer_v2.dom_probe import INSTALL_MUTATION_OBSERVER_JS

            raw = await self.call_tool("browser_evaluate", {"function": INSTALL_MUTATION_OBSERVER_JS})
            if isinstance(raw, str) and '"installed": true' in raw:
                return True
            return isinstance(raw, dict) and bool(raw.get("installed"))
        except Exception as exc:
            log.warning("mutation_observer_install_failed", error=str(exc))
            return False

    async def drain_mutation_observer(self) -> list[dict]:
        """Drain and deduplicate buffered MutationObserver events via browser_evaluate."""
        try:
            from agents.explorer_v2.dom_probe import (
                DRAIN_MUTATION_OBSERVER_JS,
                dedupe_and_prioritize_mutations,
            )

            raw = await self.call_tool("browser_evaluate", {"function": DRAIN_MUTATION_OBSERVER_JS})
            if isinstance(raw, str):
                text = raw.split("### Result", 1)[-1].strip() if "### Result" in raw else raw.strip()
                if text.startswith("["):
                    parsed, _ = json.JSONDecoder().raw_decode(text)
                    return dedupe_and_prioritize_mutations(parsed) if isinstance(parsed, list) else []
            elif isinstance(raw, list):
                return dedupe_and_prioritize_mutations(raw)
        except Exception as exc:
            log.warning("mutation_observer_drain_failed", error=str(exc))
        return []

    async def read_network_requests(self) -> list[dict]:
        """Read captured network requests from @playwright/mcp if supported."""
        try:
            raw = await self.call_tool("browser_network_requests", {})
            if isinstance(raw, list):
                return [r for r in raw if isinstance(r, dict)]
            if isinstance(raw, str):
                text = raw.split("### Result", 1)[-1].strip() if "### Result" in raw else raw.strip()
                if text.startswith("["):
                    parsed = json.loads(text)
                    return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []
        except Exception as exc:
            log.warning("mcp_network_requests_unavailable", error=str(exc))
        return []

    async def call_tool(self, tool_name: str, args: dict | None = None) -> Any:
        if not self._connected:
            raise RuntimeError("Bridge not connected. Call await bridge.connect() first.")
        args = dict(args or {})

        # 1. Tool name alias normalization
        tool_aliases = {
            "navigate": "browser_navigate",
            "snapshot": "browser_snapshot",
            "evaluate": "browser_evaluate",
            "click": "browser_click",
            "type": "browser_type",
            "handle_dialog": "browser_handle_dialog",
            "wait_for": "browser_wait_for",
            "fill_form": "browser_fill_form",
            "storage_state": "browser_storage_state",
            "set_storage_state": "browser_set_storage_state",
            "network_requests": "browser_network_requests",
        }
        tool_name = tool_aliases.get(tool_name, tool_name)

        # 2. Parameter normalization
        if tool_name in ("browser_click", "browser_type"):
            if "selector" in args and "target" not in args:
                args["target"] = args.pop("selector")
        elif tool_name == "browser_handle_dialog":
            args["accept"] = bool(args.get("accept", True))
            if "prompt_text" in args and "promptText" not in args:
                pt = args.pop("prompt_text")
                if pt:
                    args["promptText"] = str(pt)
            if args.get("promptText") is None:
                args.pop("promptText", None)
        elif tool_name == "browser_wait_for":
            if "time" in args and args["time"] is not None:
                args["time"] = max(0.5, min(20.0, float(args["time"])))
            for k in ("text", "textGone"):
                if k in args and not (isinstance(args[k], str) and args[k].strip()):
                    args.pop(k, None)
        elif tool_name == "browser_evaluate":
            if "script" in args and "function" not in args:
                args["function"] = args.pop("script")
            elif "expression" in args and "function" not in args:
                args["function"] = args.pop("expression")
            fn_code = args.get("function", "")
            if isinstance(fn_code, str):
                fn_code = fn_code.strip()
                is_wrapped = (
                    bool(re.match(r"^(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", fn_code))
                    or bool(re.match(r"^(?:async\s+)?function\b", fn_code))
                    or (fn_code.startswith("(") and fn_code.endswith(")"))
                )
                args["function"] = fn_code if is_wrapped else f"() => {{\n{fn_code}\n}}"

        logged_args = dict(args)
        if tool_name in ("browser_type", "browser_fill_form"):
            for key in ("text", "fields"):
                if key in logged_args:
                    logged_args[key] = "[REDACTED_INPUT]"
        log.info("mcp_tool_call", tool=tool_name, args=logged_args)

        # 3. Method-tiered IPC timeout guard (never hang indefinitely on a wedged server)
        call_timeout = resolve_tool_timeout(tool_name, args)
        if tool_name == "browser_navigate":
            call_timeout = min(call_timeout, NAVIGATE_MCP_TOOL_TIMEOUT_S)
        try:
            result = await asyncio.wait_for(
                self.session.call_tool(tool_name, arguments=args),
                timeout=call_timeout,
            )
        except TimeoutError as exc:
            if tool_name == "browser_navigate":
                # Interactive readiness fallback: if third-party ad/analytics scripts stall window.load,
                # stop subresource loading and accept the page if DOM is already interactive/complete.
                try:
                    probe_res = await asyncio.wait_for(
                        self.session.call_tool(
                            "browser_evaluate",
                            arguments={
                                "function": (
                                    "() => { try { window.stop(); } catch (_) {} "
                                    "const rs = document.readyState || ''; "
                                    "const txt = ((document.body && document.body.innerText) || '').trim(); "
                                    "return JSON.stringify({ readyState: rs, url: location.href, hasContent: txt.length > 0 }); }"
                                )
                            },
                        ),
                        timeout=4.0,
                    )
                    probe_text = probe_res.content[0].text if getattr(probe_res, "content", None) else ""
                    if '"readyState":"interactive"' in probe_text or '"readyState":"complete"' in probe_text or (
                        '"interactive"' in probe_text or '"complete"' in probe_text
                    ):
                        log.warning(
                            "mcp_navigate_interactive_fallback",
                            url=args.get("url", ""),
                            timeout_s=call_timeout,
                        )
                        return f"Navigated with domcontentloaded/interactive fallback after {call_timeout:g}s"
                except Exception:
                    pass
            raise TimeoutError(
                f"Tool {tool_name} timed out after {call_timeout:g}s waiting for @playwright/mcp"
            ) from exc

        is_err = getattr(result, "isError", getattr(result, "is_error", False))
        if is_err:
            error_msg = result.content[0].text if result.content else "Unknown error"
            raise RuntimeError(f"Tool {tool_name} returned error: {error_msg}")

        # Optional live dashboard frame capture (strictly opt-in via QA_LIVE_FRAME=1)
        if tool_name in (
            "browser_navigate",
            "browser_click",
            "browser_type",
            "browser_fill_form",
            "browser_press_key",
        ):
            await self._capture_live_frame_best_effort()

        if tool_name == "browser_take_screenshot":
            for block in result.content:
                if getattr(block, "type", None) == "image":
                    return {"base64": block.data, "mimeType": block.mimeType}
            raise RuntimeError("Screenshot tool returned no image content")

        return result.content[0].text if result.content else ""