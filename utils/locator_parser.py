"""Strict allowlist parser & canonical serializer for live-captured Playwright locators (v1.2 Step 1).

Two-step architecture:
  1. `parse_raw_locator_expr(raw)` parses a Playwright locator expression into a typed
     `ParsedLocator` dataclass using a strict allowlist grammar (rejecting XPath, raw CSS,
     `:root`/`html`/`body`, template literals, and unsafe JS) WITHOUT running Pydantic Rule 13
     validation yet.
  2. Callers in `perception.py` can strip `.first()`/`.nth()`, scope naked interactive roles
     to a narrow semantic container while the browser is open, serialize the canonical JS
     expression safely via `serialize_parsed_locator(...)` (`json.dumps` quoting only), and
     verify `loc.count() === 1` live before `parsed_to_locator_chain_ir(...)` enforces
     Pydantic AST Rule 13 invariants.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Literal, Optional

from schemas.test_plan_ir import (
    ContainerScopeIR,
    FrameSelectorIR,
    INTERACTIVE_ROLES_REQUIRING_NAME,
    LocatorChainIR,
    MatchMode,
    VALID_LANDMARK_ROLES,
)

NARROW_SEMANTIC_CONTAINERS = frozenset({"row", "listitem", "region", "group", "article", "dialog"})
_FORBIDDEN_SNIPPETS = ("`", ";", "\n", "\r", "=>", "process.", "eval(", "Function(", "window.", "document.")
_ALLOWED_REGEX_FLAGS = frozenset("gimsuy")


@dataclass(frozen=True)
class ParsedContainer:
    role: str
    match_mode: MatchMode = MatchMode.NONE
    name: Optional[str] = None
    regex_pattern: Optional[str] = None
    regex_flags: str = "i"
    has_text: Optional[str] = None
    has_text_exact: bool = False
    nth_index: Optional[int] = None


@dataclass(frozen=True)
class ParsedLocator:
    frames: tuple[FrameSelectorIR, ...] = field(default_factory=tuple)
    container: Optional[ParsedContainer] = None
    method: Literal["getByRole", "getByLabel", "getByPlaceholder", "getByTitle", "getByText", "getByTestId"] = "getByRole"
    role: Optional[str] = None
    value: Optional[str] = None
    is_regex: bool = False
    regex_flags: str = "i"
    exact: bool = False
    has_text: Optional[str] = None
    visible_only: bool = False
    trailing_index: Optional[int] = None

    @property
    def is_naked_interactive_role(self) -> bool:
        return (
            self.method == "getByRole"
            and (self.role or "").lower() in INTERACTIVE_ROLES_REQUIRING_NAME
            and not self.value
            and self.container is None
            and not (self.has_text and self.has_text.strip())
        )


def strip_trailing_index(parsed: ParsedLocator) -> ParsedLocator:
    """Return a copy with trailing .first()/.nth(k) removed for un-indexed count() verification."""
    return replace(parsed, trailing_index=None)


def attach_narrow_container(parsed: ParsedLocator, container_role: str, anchor_text: str) -> Optional[ParsedLocator]:
    """Attach a narrow semantic container scope (e.g., row/listitem/region/group/article/dialog)."""
    c_role = (container_role or "").strip().lower()
    c_anchor = (anchor_text or "").strip()
    if c_role not in NARROW_SEMANTIC_CONTAINERS or not c_anchor or len(c_anchor) > 120:
        return None
    if parsed.container is not None:
        return None
    return replace(
        parsed,
        container=ParsedContainer(
            role=c_role,
            match_mode=MatchMode.NONE,
            has_text=c_anchor,
            has_text_exact=False,
        ),
        trailing_index=None,
    )


def _split_chained_calls(expr: str) -> Optional[list[tuple[str, str]]]:
    """Tokenize `a(...).b(...).c(...)` into [(name, raw_args), ...] respecting quotes, regexes, and braces."""
    s = expr.strip()
    if not s or len(s) >= 240:
        return None
    for bad in _FORBIDDEN_SNIPPETS:
        if bad in s:
            return None
    if s.startswith("page."):
        s = s[len("page."):].strip()

    calls: list[tuple[str, str]] = []
    i = 0
    n = len(s)
    while i < n:
        if calls:
            if s[i] != ".":
                return None
            i += 1
        m_name = re.match(r"[A-Za-z_][A-Za-z0-9_]*", s[i:])
        if not m_name:
            return None
        name = m_name.group(0)
        i += len(name)
        if i >= n or s[i] != "(":
            return None
        i += 1  # consume '('
        arg_start = i
        depth = 1
        in_quote: Optional[str] = None
        in_regex = False
        in_regex_class = False
        while i < n and depth > 0:
            ch = s[i]
            if in_quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
            elif in_regex:
                if ch == "\\":
                    i += 2
                    continue
                if ch == "[":
                    in_regex_class = True
                elif ch == "]":
                    in_regex_class = False
                elif ch == "/" and not in_regex_class:
                    in_regex = False
            else:
                if ch in ("'", '"'):
                    in_quote = ch
                elif ch == "/":
                    # Start of regex literal only after :, (, ,, or whitespace
                    prev = s[arg_start:i].rstrip()
                    if not prev or prev[-1] in (":", "(", ",", "{"):
                        in_regex = True
                        in_regex_class = False
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            i += 1
        if depth != 0 or in_quote or in_regex:
            return None
        raw_args = s[arg_start:i].strip()
        i += 1  # consume ')'
        calls.append((name, raw_args))
    return calls if calls else None


def _split_top_level_args(raw_args: str) -> Optional[list[str]]:
    """Split comma-separated arguments at top level respecting quotes, regexes, braces, and parens."""
    if not raw_args.strip():
        return []
    parts: list[str] = []
    cur_start = 0
    depth_brace = 0
    depth_paren = 0
    in_quote: Optional[str] = None
    in_regex = False
    in_regex_class = False
    i = 0
    n = len(raw_args)
    while i < n:
        ch = raw_args[i]
        if in_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        elif in_regex:
            if ch == "\\":
                i += 2
                continue
            if ch == "[":
                in_regex_class = True
            elif ch == "]":
                in_regex_class = False
            elif ch == "/" and not in_regex_class:
                in_regex = False
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "/":
                prev = raw_args[cur_start:i].rstrip()
                if not prev or prev[-1] in (":", "(", ",", "{"):
                    in_regex = True
                    in_regex_class = False
            elif ch == "{":
                depth_brace += 1
            elif ch == "}":
                depth_brace -= 1
                if depth_brace < 0:
                    return None
            elif ch == "(":
                depth_paren += 1
            elif ch == ")":
                depth_paren -= 1
                if depth_paren < 0:
                    return None
            elif ch == "," and depth_brace == 0 and depth_paren == 0:
                parts.append(raw_args[cur_start:i].strip())
                cur_start = i + 1
        i += 1
    if depth_brace != 0 or depth_paren != 0 or in_quote or in_regex:
        return None
    tail = raw_args[cur_start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_js_string(token: str) -> Optional[str]:
    """Decode a single-quoted or double-quoted JS string literal safely."""
    t = token.strip()
    if len(t) < 2 or t[0] not in ("'", '"') or t[-1] != t[0]:
        return None
    quote = t[0]
    inner = t[1:-1]
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = inner[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "r":
                out.append("\r")
            elif nxt in ("'", '"', "\\"):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        elif ch == quote:
            return None
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _parse_js_regex(token: str) -> Optional[tuple[str, str]]:
    """Decode a JS regex literal `/pattern/flags`."""
    t = token.strip()
    if not t.startswith("/"):
        return None
    i = 1
    in_class = False
    n = len(t)
    end_slash = -1
    while i < n:
        ch = t[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            end_slash = i
            break
        i += 1
    if end_slash <= 1:
        return None
    pattern = t[1:end_slash]
    flags = t[end_slash + 1 :]
    if any(f not in _ALLOWED_REGEX_FLAGS for f in flags):
        return None
    return pattern, flags


def _parse_js_object(token: str) -> Optional[dict[str, str]]:
    """Parse a flat JS object literal `{ key: value, ... }` into raw value tokens."""
    t = token.strip()
    if not (t.startswith("{") and t.endswith("}")):
        return None
    inner = t[1:-1].strip()
    if not inner:
        return {}
    entries = _split_top_level_args(inner)
    if entries is None:
        return None
    result: dict[str, str] = {}
    for entry in entries:
        if ":" not in entry:
            return None
        k, v = entry.split(":", 1)
        k = k.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            return None
        result[k] = v.strip()
    return result


def _parse_frame_selector(raw_selector: str, nth_index: Optional[int] = None) -> Optional[FrameSelectorIR]:
    """Parse an iframe selector string into FrameSelectorIR; reject non-iframe / XPath / :root selectors."""
    sel = raw_selector.strip()
    if not sel:
        return None
    low = sel.lower()
    if any(bad in low for bad in ("xpath=", "//", ":root", "html", "body", "..")):
        return None
    if sel == "iframe":
        return FrameSelectorIR(selector="iframe", nth_index=nth_index)
    m_attr = re.fullmatch(r"iframe\[([^\]]+)\]", sel)
    if not m_attr:
        return None
    attr_expr = m_attr.group(1).strip()
    m_title = re.fullmatch(r"""title\s*=\s*(['"])([^'"]+)\1""", attr_expr)
    if m_title:
        return FrameSelectorIR(title=m_title.group(2), nth_index=nth_index)
    m_name = re.fullmatch(r"""name\s*=\s*(['"])([^'"]+)\1""", attr_expr)
    if m_name:
        return FrameSelectorIR(name=m_name.group(2), nth_index=nth_index)
    m_src = re.fullmatch(r"""src\*?\s*=\s*(['"])([^'"]+)\1""", attr_expr)
    if m_src:
        return FrameSelectorIR(url_substring=m_src.group(2), nth_index=nth_index)
    # Allow safe iframe attribute selectors like iframe[id="..."] or iframe[data-testid="..."]
    if re.fullmatch(r"""[A-Za-z_][A-Za-z0-9_-]*\*?\s*=\s*(['"])[^'"]+\1""", attr_expr):
        return FrameSelectorIR(selector=sel, nth_index=nth_index)
    return None


def parse_raw_locator_expr(raw: str) -> Optional[ParsedLocator]:
    """Step 1 parser: strict allowlist Playwright locator grammar -> ParsedLocator (pre-Rule 13)."""
    if not isinstance(raw, str):
        return None
    calls = _split_chained_calls(raw)
    if not calls:
        return None

    frames: list[FrameSelectorIR] = []
    idx = 0
    n = len(calls)

    # 1. Optional frame prefix (0..N hops)
    while idx < n:
        cname, cargs = calls[idx]
        if cname == "frameLocator":
            args = _split_top_level_args(cargs)
            if not args or len(args) != 1:
                return None
            sel = _parse_js_string(args[0])
            if sel is None:
                return None
            nth_idx: Optional[int] = None
            if idx + 1 < n and calls[idx + 1][0] == "nth":
                nth_args = _split_top_level_args(calls[idx + 1][1])
                if not nth_args or len(nth_args) != 1 or not re.fullmatch(r"\d+", nth_args[0]):
                    return None
                nth_idx = int(nth_args[0])
                idx += 1
            fsel = _parse_frame_selector(sel, nth_index=nth_idx)
            if fsel is None:
                return None
            frames.append(fsel)
            idx += 1
        elif cname == "locator":
            # Only allowed as `locator('iframe[...]').contentFrame()`
            if idx + 1 >= n or calls[idx + 1][0] != "contentFrame" or calls[idx + 1][1] != "":
                return None
            args = _split_top_level_args(cargs)
            if not args or len(args) != 1:
                return None
            sel = _parse_js_string(args[0])
            if sel is None:
                return None
            fsel = _parse_frame_selector(sel)
            if fsel is None:
                return None
            frames.append(fsel)
            idx += 2
        else:
            break

    if idx >= n:
        return None

    def _parse_role_call(raw_args: str) -> Optional[tuple[str, Optional[str], bool, str, bool]]:
        args = _split_top_level_args(raw_args)
        if not args or len(args) > 2:
            return None
        role_val = _parse_js_string(args[0])
        if not role_val or not re.fullmatch(r"[a-z][a-z0-9_-]*", role_val):
            return None
        name_val: Optional[str] = None
        is_regex = False
        regex_flags = "i"
        exact = False
        if len(args) == 2:
            opts = _parse_js_object(args[1])
            if opts is None:
                return None
            for k in opts:
                if k not in ("name", "exact", "level", "checked", "pressed", "selected", "expanded", "disabled"):
                    return None
            if "exact" in opts:
                if opts["exact"] == "true":
                    exact = True
                elif opts["exact"] == "false":
                    exact = False
                else:
                    return None
            if "name" in opts:
                nv = _parse_js_string(opts["name"])
                if nv is not None:
                    name_val = nv
                else:
                    rv = _parse_js_regex(opts["name"])
                    if rv is None:
                        return None
                    name_val, regex_flags = rv
                    is_regex = True
        return role_val, name_val, is_regex, regex_flags, exact

    # 2. Optional single container scope if another semantic query follows
    container: Optional[ParsedContainer] = None
    has_later_semantic = any(
        calls[j][0] in ("getByRole", "getByLabel", "getByPlaceholder", "getByText", "getByTestId")
        for j in range(idx + 1, n)
    )
    if has_later_semantic:
        if calls[idx][0] != "getByRole":
            return None
        parsed_c = _parse_role_call(calls[idx][1])
        if parsed_c is None:
            return None
        c_role, c_name, c_is_re, c_flags, _c_exact = parsed_c
        if c_role not in VALID_LANDMARK_ROLES:
            return None
        c_mode = MatchMode.NONE
        c_regex_pat: Optional[str] = None
        if c_name is not None:
            if c_is_re:
                c_mode = MatchMode.REGEX
                c_regex_pat = c_name
                c_name = None
            else:
                c_mode = MatchMode.EXACT
        idx += 1

        c_has_text: Optional[str] = None
        c_has_text_exact = False
        c_nth: Optional[int] = None
        while idx < n and calls[idx][0] in ("filter", "nth", "first"):
            mc_name, mc_args = calls[idx]
            if mc_name == "filter":
                f_args = _split_top_level_args(mc_args)
                if not f_args or len(f_args) != 1:
                    return None
                f_opts = _parse_js_object(f_args[0])
                if not f_opts or set(f_opts.keys()) != {"hasText"}:
                    return None
                ht_str = _parse_js_string(f_opts["hasText"])
                if ht_str is not None:
                    c_has_text = ht_str
                    c_has_text_exact = False
                else:
                    ht_re = _parse_js_regex(f_opts["hasText"])
                    if ht_re is None:
                        return None
                    pat = ht_re[0]
                    if pat.startswith("^") and pat.endswith("$"):
                        c_has_text = re.sub(r"\\([.*+?^${}()|[\]\\/])", r"\1", pat[1:-1])
                        c_has_text_exact = True
                    else:
                        c_has_text = re.sub(r"\\([.*+?^${}()|[\]\\/])", r"\1", pat)
                        c_has_text_exact = False
            elif mc_name == "nth":
                n_args = _split_top_level_args(mc_args)
                if not n_args or len(n_args) != 1 or not re.fullmatch(r"\d+", n_args[0]):
                    return None
                c_nth = int(n_args[0])
            elif mc_name == "first":
                if mc_args != "":
                    return None
                c_nth = 0
            idx += 1

        container = ParsedContainer(
            role=c_role,
            match_mode=c_mode,
            name=c_name,
            regex_pattern=c_regex_pat,
            regex_flags=c_flags,
            has_text=c_has_text,
            has_text_exact=c_has_text_exact,
            nth_index=c_nth,
        )

    if idx >= n:
        return None

    # 3. Required terminal semantic query
    t_name, t_args_raw = calls[idx]
    idx += 1
    role_val: Optional[str] = None
    val_str: Optional[str] = None
    is_regex = False
    regex_flags = "i"
    exact = False

    if t_name == "getByRole":
        parsed_t = _parse_role_call(t_args_raw)
        if parsed_t is None:
            return None
        role_val, val_str, is_regex, regex_flags, exact = parsed_t
    elif t_name in ("getByLabel", "getByPlaceholder", "getByTitle", "getByText"):
        t_args = _split_top_level_args(t_args_raw)
        if not t_args or len(t_args) > 2:
            return None
        sv = _parse_js_string(t_args[0])
        if sv is not None:
            val_str = sv
        else:
            rv = _parse_js_regex(t_args[0])
            if rv is None or t_name != "getByText":
                return None
            val_str, regex_flags = rv
            is_regex = True
        if len(t_args) == 2:
            opts = _parse_js_object(t_args[1])
            if not opts or set(opts.keys()) != {"exact"}:
                return None
            if opts["exact"] == "true":
                exact = True
            elif opts["exact"] == "false":
                exact = False
            else:
                return None
    elif t_name == "getByTestId":
        t_args = _split_top_level_args(t_args_raw)
        if not t_args or len(t_args) != 1:
            return None
        sv = _parse_js_string(t_args[0])
        if not sv:
            return None
        val_str = sv
        exact = True
    else:
        return None

    # 4. Optional .filter({ hasText: ... }), .filter({ visible: true }), and/or trailing .first() / .nth(k)
    has_text: Optional[str] = None
    visible_only = False
    trailing_index: Optional[int] = None
    while idx < n:
        tail_name, tail_args = calls[idx]
        if tail_name == "filter" and trailing_index is None:
            f_args = _split_top_level_args(tail_args)
            if not f_args or len(f_args) != 1:
                return None
            f_opts = _parse_js_object(f_args[0])
            if not f_opts:
                return None
            if set(f_opts.keys()) == {"visible"} and f_opts["visible"] == "true" and not visible_only:
                visible_only = True
                idx += 1
            elif set(f_opts.keys()) == {"hasText"} and has_text is None:
                ht_val = _parse_js_string(f_opts["hasText"])
                if not ht_val:
                    return None
                has_text = ht_val
                idx += 1
            else:
                return None
        elif tail_name == "first" and tail_args == "" and trailing_index is None:
            trailing_index = 0
            idx += 1
            if idx != n:
                return None
        elif tail_name == "nth" and trailing_index is None:
            n_args = _split_top_level_args(tail_args)
            if not n_args or len(n_args) != 1 or not re.fullmatch(r"\d+", n_args[0]):
                return None
            trailing_index = int(n_args[0])
            idx += 1
            if idx != n:
                return None
        else:
            return None

    return ParsedLocator(
        frames=tuple(frames),
        container=container,
        method=t_name,  # type: ignore[arg-type]
        role=role_val,
        value=val_str,
        is_regex=is_regex,
        regex_flags=regex_flags,
        exact=exact,
        has_text=has_text,
        visible_only=visible_only,
        trailing_index=trailing_index,
    )


def _format_regex_literal(pattern: str, flags: str = "i") -> str:
    safe_pat = pattern.replace("\\/", "/").replace("/", "\\/")
    safe_flags = "".join(c for c in flags if c in _ALLOWED_REGEX_FLAGS) or "i"
    return f"/{safe_pat}/{safe_flags}"


def _format_frame_selector(fsel: FrameSelectorIR) -> str:
    if fsel.selector:
        sel = fsel.selector
    elif fsel.title:
        sel = f'iframe[title="{fsel.title}"]'
    elif fsel.name:
        sel = f'iframe[name="{fsel.name}"]'
    elif fsel.url_substring:
        sel = f'iframe[src*="{fsel.url_substring}"]'
    else:
        sel = "iframe"
    out = f"frameLocator({json.dumps(sel)})"
    if fsel.nth_index is not None:
        out += f".nth({fsel.nth_index})"
    return out


def serialize_parsed_locator(parsed: ParsedLocator, *, include_index: bool = False) -> str:
    """Safely serialize a ParsedLocator into a canonical Playwright expression using json.dumps quoting."""
    parts: list[str] = [_format_frame_selector(f) for f in parsed.frames]

    if parsed.container is not None:
        c = parsed.container
        if c.match_mode == MatchMode.EXACT and c.name:
            c_expr = f"getByRole({json.dumps(c.role)}, {{ name: {json.dumps(c.name)}, exact: true }})"
        elif c.match_mode == MatchMode.REGEX and c.regex_pattern:
            c_expr = f"getByRole({json.dumps(c.role)}, {{ name: {_format_regex_literal(c.regex_pattern, c.regex_flags)} }})"
        else:
            c_expr = f"getByRole({json.dumps(c.role)})"
        if c.has_text:
            if c.has_text_exact:
                esc = re.escape(c.has_text).replace("/", "\\/")
                c_expr += f".filter({{ hasText: /^{esc}$/ }})"
            else:
                c_expr += f".filter({{ hasText: {json.dumps(c.has_text)} }})"
        if c.nth_index is not None:
            c_expr += f".nth({c.nth_index})"
        parts.append(c_expr)

    if parsed.method == "getByRole":
        if not parsed.value:
            t_expr = f"getByRole({json.dumps(parsed.role or '')})"
        elif parsed.is_regex:
            t_expr = f"getByRole({json.dumps(parsed.role or '')}, {{ name: {_format_regex_literal(parsed.value, parsed.regex_flags)} }})"
        elif parsed.exact:
            t_expr = f"getByRole({json.dumps(parsed.role or '')}, {{ name: {json.dumps(parsed.value)}, exact: true }})"
        else:
            t_expr = f"getByRole({json.dumps(parsed.role or '')}, {{ name: {json.dumps(parsed.value)} }})"
    elif parsed.method == "getByLabel":
        if parsed.exact:
            t_expr = f"getByLabel({json.dumps(parsed.value or '')}, {{ exact: true }})"
        else:
            t_expr = f"getByLabel({json.dumps(parsed.value or '')})"
    elif parsed.method == "getByPlaceholder":
        if parsed.exact:
            t_expr = f"getByPlaceholder({json.dumps(parsed.value or '')}, {{ exact: true }})"
        else:
            t_expr = f"getByPlaceholder({json.dumps(parsed.value or '')})"
    elif parsed.method == "getByTitle":
        if parsed.exact:
            t_expr = f"getByTitle({json.dumps(parsed.value or '')}, {{ exact: true }})"
        else:
            t_expr = f"getByTitle({json.dumps(parsed.value or '')})"
    elif parsed.method == "getByText":
        if parsed.is_regex:
            t_expr = f"getByText({_format_regex_literal(parsed.value or '', parsed.regex_flags)})"
        elif parsed.exact:
            t_expr = f"getByText({json.dumps(parsed.value or '')}, {{ exact: true }})"
        else:
            t_expr = f"getByText({json.dumps(parsed.value or '')})"
    elif parsed.method == "getByTestId":
        t_expr = f"getByTestId({json.dumps(parsed.value or '')})"
    else:
        raise ValueError(f"Unsupported locator method: {parsed.method!r}")

    if parsed.has_text:
        t_expr += f".filter({{ hasText: {json.dumps(parsed.has_text)} }})"
    if parsed.visible_only:
        t_expr += ".filter({ visible: true })"
    if include_index and parsed.trailing_index is not None:
        t_expr += f".nth({parsed.trailing_index})"
    parts.append(t_expr)
    return ".".join(parts)


def parsed_to_locator_chain_ir(
    parsed: ParsedLocator,
    property_name: str,
    *,
    locator_source: Literal["live_captured", "offline_fallback"] = "live_captured",
    observed_role: Optional[str] = None,
) -> LocatorChainIR:
    """Step 2 converter: build a validated LocatorChainIR (enforces AST Rule 13 fail-closed)."""
    container_ir: Optional[ContainerScopeIR] = None
    if parsed.container is not None:
        c = parsed.container
        container_ir = ContainerScopeIR(
            role=c.role,
            match_mode=c.match_mode,
            name=c.name,
            regex_pattern=c.regex_pattern,
            regex_flags=c.regex_flags,
            has_text=c.has_text,
            has_text_exact=c.has_text_exact,
            nth_index=c.nth_index,
        )

    exact_flag: Optional[bool] = None
    if parsed.method == "getByRole":
        if not parsed.value:
            match_mode = MatchMode.NONE
        elif parsed.is_regex:
            match_mode = MatchMode.REGEX
        else:
            match_mode = MatchMode.EXACT
            exact_flag = parsed.exact
    elif parsed.method == "getByLabel":
        match_mode = MatchMode.LABEL_EXACT
        exact_flag = parsed.exact
    elif parsed.method == "getByPlaceholder":
        match_mode = MatchMode.PLACEHOLDER_EXACT
        exact_flag = parsed.exact
    elif parsed.method == "getByTitle":
        match_mode = MatchMode.TITLE_EXACT
        exact_flag = parsed.exact
    elif parsed.method == "getByText":
        if parsed.is_regex:
            match_mode = MatchMode.REGEX
        elif parsed.exact:
            match_mode = MatchMode.TEXT_EXACT
            exact_flag = True
        else:
            match_mode = MatchMode.TEXT_SUBSTRING
            exact_flag = False
    elif parsed.method == "getByTestId":
        match_mode = MatchMode.TEST_ID
        exact_flag = True
    else:
        raise ValueError(f"Unsupported locator method: {parsed.method!r}")

    norm_obs_role = (observed_role or "").strip().lower() or None
    if norm_obs_role == (parsed.role or "").strip().lower():
        norm_obs_role = None

    return LocatorChainIR(
        property_name=property_name,
        frames=list(parsed.frames),
        container=container_ir,
        role=parsed.role,
        observed_role=norm_obs_role,
        match_mode=match_mode,
        value=parsed.value,
        exact=exact_flag,
        regex_flags=parsed.regex_flags,
        has_text=parsed.has_text,
        nth_index=parsed.trailing_index,
        visible_only=parsed.visible_only,
        locator_source=locator_source,
    )


def parse_captured_locator(
    raw: str,
    property_name: str,
    *,
    observed_role: Optional[str] = None,
) -> Optional[LocatorChainIR]:
    """Convenience wrapper: parse raw locator string and convert to validated LocatorChainIR."""
    parsed = parse_raw_locator_expr(raw)
    if parsed is None:
        return None
    return parsed_to_locator_chain_ir(
        parsed,
        property_name,
        locator_source="live_captured",
        observed_role=observed_role,
    )
