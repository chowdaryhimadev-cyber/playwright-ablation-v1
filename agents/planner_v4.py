"""Upfront Single-Source Contract Planner for v4 Scoped TAO Engine.

Two entry paths producing the exact same validated `TestContract`:
  1. `load_contract(path)` — zero-LLM load from user-authored YAML or JSON.
  2. `plan_contract_from_goal(raw_goal, start_url, ...)` — one structured LLM call decomposing
     a plain-English ticket upfront into ordered `SubGoal`s and immutable `Postcondition`s.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable

import yaml

from schemas.execution_plan import TestContract

_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{ENV:[A-Za-z_][A-Za-z0-9_]*\}$")
_SECRET_KEY_RE = re.compile(
    r"(?:^|[_.\-])(?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|client_?secret|credential)s?(?:$|[_.\-])",
    re.IGNORECASE,
)

_SYNTHETIC_SNAKE_SIGNAL_RE = re.compile(r"^[a-z0-9]+_[a-z0-9_]+$")
_SYNTHETIC_COLON_CODE_RE = re.compile(r"^[a-z0-9_-]+:\d+$", re.IGNORECASE)
_ABSTRACT_PROSE_SIGNAL_RE = re.compile(
    r"\b(?:visible|displayed|shown|loaded|rendered|opened|logged\s+in|appears|present|updated|filtered)\b",
    re.IGNORECASE,
)
_URL_SLUG_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "into", "onto", "that", "this", "page", "pages",
        "url", "matches", "match", "navigated", "navigate", "navigation", "redirect", "redirected",
        "loads", "loaded", "load", "cleanly", "open", "opened", "opens", "opening", "article",
        "confirm", "verify", "verified", "user", "screen", "view", "site", "section", "destination",
        "target", "current", "browser", "shows", "show", "shown", "display", "displayed", "displays",
        "visible", "appears", "appear", "after", "click", "clicking", "search", "result", "results",
    }
)


def _extract_url_slug_tokens(text: str, max_tokens: int = 3) -> list[str]:
    """Deterministically extract concrete non-stopword URL/slug tokens from a description or intent."""
    tokens: list[str] = []
    seen: set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]{2,}", text or ""):
        low = raw_tok.lower().strip("_-")
        if len(low) < 3 or low in _URL_SLUG_STOPWORDS or low in seen:
            continue
        seen.add(low)
        tokens.append(low)
        if len(tokens) >= max_tokens:
            break
    return tokens

_PLANNER_PROMPT_TEMPLATE = """You are a senior QA test architect decomposing a user workflow ONCE upfront into a strict JSON `TestContract`.
Return ONLY valid JSON (no markdown fences, no commentary) matching this exact schema:
{{
  "contract_id": "CT-...",
  "title": "Short descriptive title",
  "start_url": "{start_url}",
  "raw_goal": {raw_goal_json},
  "auth_profile": {auth_profile_json},
  "reset_state_cmd": {reset_state_cmd_json},
  "subgoals": [
    {{
      "id": "SG-1",
      "order": 1,
      "kind": "auth | navigate | act | assert | reload_verify",
      "intent": "Single focused sub-goal",
      "inputs": {{ "key": "value" }},
      "postconditions": [
        {{
          "id": "PC-1",
          "kind": "url_matches | text_visible | element_state | network_status | entity_persisted | error_displayed | dialog_handled",
          "description": "Atomic verifiable expectation",
          "expected_signals": ["short_signal_hint"],
          "required": true,
          "immutable": true
        }}
      ],
      "max_actions": 5
    }}
  ]
}}

STRICT RULES:
1. SubGoal IDs MUST be sequential: "SG-1", "SG-2", ..., "SG-N" with order 1..N.
2. Postcondition IDs MUST be unique across the contract: "PC-1", "PC-2", ...
3. Every Postcondition MUST have "immutable": true. Include at least 1 required Postcondition.
4. NEVER put raw plaintext passwords/tokens/secrets in `inputs`. Map any valid password to "${{ENV:TEST_PASSWORD}}" and any deliberately invalid password to "${{ENV:TEST_INVALID_PASSWORD}}" (or another `${{ENV:...}}` placeholder).
5. When the workflow creates a new uniquely named entity (project/repo/item/account) that must survive repeat runs without collision, include "{{{{unique_slug}}}}" inside that input value (e.g., "item-{{{{unique_slug}}}}").
6. Keep each SubGoal focused so it completes in <= 5 UI actions. If the goal requires reloading to verify persistence, emit a dedicated "reload_verify" SubGoal with an "entity_persisted" Postcondition.
7. EPISTEMIC HONESTY & CONCRETE SIGNALS (ALL POSTCONDITIONS): `expected_signals` MUST contain ONLY concrete observable UI tokens, labels, counts, or URL fragments literally named in `raw_goal` — NEVER abstract English prose descriptions (e.g., "tag articles visible", "user is logged in", "filtered list displayed", "form loaded cleanly"), NEVER unseen URL paths (e.g., "/dashboard", "/home", "/projects"), unseen API endpoint paths, synthetic snake_case identifiers (e.g., "login_error_visible", "email_field_filled"), colon-codes (e.g., "cart-badge:1"), or unseen exact UI text quotes unless that exact string literally appears in `raw_goal`. When no exact UI token is named in `raw_goal` for a sub-goal's outcome, set `expected_signals: []` so the runtime binds the actual observed DOM/URL evidence live.
8. INITIAL URL ALREADY LOADED: The browser ALREADY navigates to `start_url` before `SG-1` begins. Do NOT emit a redundant `SG-1` solely to navigate to `start_url` unless the user explicitly asks to visit a different URL.
9. COHESIVE SUB-GOALS: Group cohesive form interactions (fill inputs + click submit) into ONE `SubGoal` whose postcondition verifies the real observable outcome (error banner, route change, created item, status change), rather than splitting "fill fields" and "click submit" into separate sub-goals.
10. SAME-URL DRAWERS & MODALS: NEVER emit `kind="url_matches"` with guessed keywords (e.g., "cart", "checkout", "profile", "settings") when `raw_goal` only asks to "open X" without naming an explicit URL path (`/` or `http`). Opening a cart, menu, filter panel, or settings view on a modern SPA often renders a same-URL drawer/modal/popover — prefer `kind="element_state"` or `kind="text_visible"` verifying the revealed view/controls.
11. COMPLETE RESULT VERIFICATION: When `raw_goal` asks to fill multiple specific inputs and confirm the submitted values appear on a results page, include verifiable postconditions for every explicitly requested submitted value (using "${{ENV:...}}" placeholders for any env-backed secret field when echoed).
12. SAVED AUTH SESSION: When `auth_profile` is non-null, the browser ALREADY starts logged in via saved `storageState`. NEVER emit a login/sign-in SubGoal unless `raw_goal` explicitly asks to log in.
"""


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            body = parts[1].strip()
            if body.lower().startswith("json"):
                body = body[4:].strip()
            text = body
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Planner LLM response did not contain a valid JSON object.")


def load_contract(path: str | Path) -> TestContract:
    """Load and validate a user-authored YAML or JSON TestContract with zero LLM calls."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Contract file not found: {file_path}")
    raw = file_path.read_text(encoding="utf-8")
    suffix = file_path.suffix.lower()
    if suffix == ".json":
        data = json.loads(raw)
    elif suffix in (".yaml", ".yml"):
        data = yaml.safe_load(raw)
    else:
        try:
            data = json.loads(raw)
        except Exception:
            data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Contract file '{file_path}' must decode to a JSON/YAML object.")
    return TestContract.from_dict(data, validate=True)


def _sanitize_planned_payload(
    payload: dict[str, Any],
    *,
    raw_goal: str,
    start_url: str,
    auth_profile: str | None,
    reset_state_cmd: str | None,
) -> dict[str, Any]:
    """Normalize metadata, enforce immutable postconditions, and sanitize secret inputs before strict validation."""
    digest = hashlib.sha256(f"{start_url}|{raw_goal}".encode("utf-8")).hexdigest()[:10]
    cleaned = dict(payload)
    cleaned["contract_id"] = str(cleaned.get("contract_id") or f"CT-{digest}").strip()
    cleaned["title"] = str(cleaned.get("title") or raw_goal[:80]).strip()
    cleaned["start_url"] = start_url
    cleaned["raw_goal"] = raw_goal
    cleaned["auth_profile"] = auth_profile
    cleaned["reset_state_cmd"] = reset_state_cmd

    subgoals = cleaned.get("subgoals")
    if not isinstance(subgoals, list):
        raise ValueError("Planned contract payload must include a 'subgoals' list.")

    pc_counter = 1
    normalized_sgs: list[dict[str, Any]] = []
    for idx, raw_sg in enumerate(subgoals, start=1):
        if not isinstance(raw_sg, dict):
            raise ValueError(f"SubGoal at index {idx} must be an object.")
        sg = dict(raw_sg)
        sg["id"] = str(sg.get("id") or f"SG-{idx}").strip()
        sg["order"] = int(sg.get("order") or idx)
        sg_inputs = dict(sg.get("inputs") or {})
        env_email = (os.getenv("TEST_EMAIL") or "").strip()
        env_user = (os.getenv("TEST_USERNAME") or "").strip()
        for k, v in list(sg_inputs.items()):
            v_str = str(v or "").strip()
            if _SECRET_KEY_RE.search(str(k)):
                if not _ENV_PLACEHOLDER_RE.match(v_str):
                    if "invalid" in str(k).lower() or "wrong" in str(k).lower():
                        sg_inputs[k] = "${ENV:TEST_INVALID_PASSWORD}"
                    else:
                        sg_inputs[k] = "${ENV:TEST_PASSWORD}"
            elif not _ENV_PLACEHOLDER_RE.match(v_str) and v_str:
                if env_email and v_str == env_email:
                    sg_inputs[k] = "${ENV:TEST_EMAIL}"
                elif env_user and v_str == env_user:
                    sg_inputs[k] = "${ENV:TEST_USERNAME}"
        sg["inputs"] = {str(k): str(v) for k, v in sg_inputs.items()}
        estimated_inputs = len(sg["inputs"])
        raw_max_actions = int(sg.get("max_actions") or 6)
        sg["max_actions"] = min(10, max(raw_max_actions, max(6, estimated_inputs + 3)))

        pcs = sg.get("postconditions") or []
        if not isinstance(pcs, list):
            raise ValueError(f"SubGoal '{sg['id']}' postconditions must be a list.")
        norm_pcs: list[dict[str, Any]] = []
        for raw_pc in pcs:
            if not isinstance(raw_pc, dict):
                continue
            pc = dict(raw_pc)
            pc["id"] = str(pc.get("id") or f"PC-{pc_counter}").strip()
            pc["immutable"] = True
            if isinstance(pc.get("expected_signals"), list):
                raw_goal_lower = raw_goal.lower()
                kept_signals: list[str] = []
                for sig in pc["expected_signals"]:
                    s = str(sig or "").strip()
                    if not s:
                        continue
                    if pc.get("kind") == "url_matches":
                        if s.startswith(("/", "http://", "https://")) and s.lower() in raw_goal_lower:
                            kept_signals.append(s)
                        continue
                    if (_SYNTHETIC_SNAKE_SIGNAL_RE.match(s) or _SYNTHETIC_COLON_CODE_RE.match(s)) and (
                        s.lower() not in raw_goal_lower
                    ):
                        continue
                    # Drop abstract multi-word English prose descriptions (e.g. "X articles visible", "user is logged in")
                    # unless that exact phrase literally appears in raw_goal.
                    if (
                        len(s.split()) >= 3
                        and _ABSTRACT_PROSE_SIGNAL_RE.search(s)
                        and s.lower() not in raw_goal_lower
                    ):
                        continue
                    kept_signals.append(s)
                if (
                    pc.get("kind") == "url_matches"
                    and not kept_signals
                    and len(pc["expected_signals"]) == 0
                    and sg["order"] > 1
                    and str(sg.get("kind") or "") != "auth"
                ):
                    kept_signals = _extract_url_slug_tokens(
                        f"{pc.get('description') or ''} {sg.get('intent') or ''}"
                    )
                pc["expected_signals"] = kept_signals
            elif pc.get("kind") == "url_matches" and sg["order"] > 1 and str(sg.get("kind") or "") != "auth":
                pc["expected_signals"] = _extract_url_slug_tokens(
                    f"{pc.get('description') or ''} {sg.get('intent') or ''}"
                )
            pc_counter += 1
            norm_pcs.append(pc)
        sg["postconditions"] = norm_pcs
        normalized_sgs.append(sg)

    cleaned["subgoals"] = normalized_sgs
    return cleaned


def plan_contract_from_goal(
    raw_goal: str,
    start_url: str,
    *,
    auth_profile: str | None = None,
    reset_state_cmd: str | None = None,
    llm_callable: Callable[[str], str] | None = None,
) -> TestContract:
    """Decompose a plain-English goal ONCE upfront into a validated `TestContract`."""
    if not raw_goal or not raw_goal.strip():
        raise ValueError("raw_goal must be non-empty.")
    if not start_url or not start_url.strip():
        raise ValueError("start_url must be non-empty.")

    prompt = _PLANNER_PROMPT_TEMPLATE.format(
        start_url=start_url.strip(),
        raw_goal_json=json.dumps(raw_goal.strip()),
        auth_profile_json=json.dumps(auth_profile),
        reset_state_cmd_json=json.dumps(reset_state_cmd),
    )

    if llm_callable is None:
        from utils.llm_client import call_llm

        raw_response = call_llm(prompt, tier="reasoning")
    else:
        raw_response = llm_callable(prompt)

    payload = _extract_json_object(raw_response)
    sanitized = _sanitize_planned_payload(
        payload,
        raw_goal=raw_goal.strip(),
        start_url=start_url.strip(),
        auth_profile=auth_profile,
        reset_state_cmd=reset_state_cmd,
    )
    return TestContract.from_dict(sanitized, validate=True)
