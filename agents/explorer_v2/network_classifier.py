"""Origin-classified 4xx/5xx network response filtering and mutation summaries."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

_STATIC_RESOURCE_TYPES = frozenset({"font", "image", "media", "stylesheet"})
_STATIC_EXTENSIONS = (".woff", ".woff2", ".ttf", ".png", ".svg", ".ico", ".map")
_MUTATION_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_API_OR_DOC_TYPES = frozenset({"fetch", "xhr", "document"})


def _effective_origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url or "")
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
    return (scheme, host, port)


def _is_static_asset(url: str, resource_type: str) -> bool:
    rtype = (resource_type or "").lower()
    if rtype in _STATIC_RESOURCE_TYPES:
        return True
    path = (urlparse(url or "").path or "").lower()
    return path.endswith("/favicon.ico") or any(path.endswith(ext) for ext in _STATIC_EXTENSIONS)


def classify_network_response(
    page_url: str,
    request_url: str,
    method: str,
    status: int,
    resource_type: str = "fetch",
) -> dict[str, Any]:
    """Classify an HTTP response strictly by origin, resource type, method, and status."""
    page_orig = _effective_origin(page_url)
    req_orig = _effective_origin(request_url)
    origin_class = "same_origin" if (page_orig[1] and page_orig == req_orig) else "third_party"
    upper_method = (method or "GET").upper()
    rtype = (resource_type or "fetch").lower()

    if status < 400:
        severity = "info"
        reason = "ok"
    elif origin_class == "third_party":
        severity = "warning"
        reason = f"third_party_{status}"
    elif _is_static_asset(request_url, rtype):
        severity = "warning"
        reason = f"static_asset_{status}"
    elif upper_method in _MUTATION_METHODS:
        severity = "fatal"
        reason = f"same_origin_mutation_{upper_method}_{status}"
    elif rtype in _API_OR_DOC_TYPES and status >= 500:
        severity = "fatal"
        reason = f"same_origin_{rtype}_{status}"
    else:
        severity = "info"
        reason = f"same_origin_non_mutation_{upper_method}_{status}"

    return {
        "url": request_url,
        "origin_class": origin_class,
        "method": upper_method,
        "status": int(status),
        "resource_type": rtype,
        "severity": severity,
        "reason": reason,
    }


def summarize_network_events(
    page_url: str,
    raw_events: list[dict[str, Any]],
    *,
    max_warnings: int = 20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(fatal_errors, warnings_capped, same_origin_mutations)` from raw network events."""
    fatal_errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    same_origin_mutations: list[dict[str, Any]] = []

    for ev in raw_events:
        if not isinstance(ev, dict):
            continue
        req_url = str(ev.get("url") or "")
        method = str(ev.get("method") or "GET").upper()
        status = int(ev.get("status") or 0)
        rtype = str(ev.get("resource_type") or ev.get("type") or "fetch").lower()
        classified = classify_network_response(page_url, req_url, method, status, rtype)

        if classified["severity"] == "fatal":
            fatal_errors.append(classified)
        elif classified["severity"] == "warning" and len(warnings) < max_warnings:
            warnings.append(classified)

        if classified["origin_class"] == "same_origin" and method in _MUTATION_METHODS:
            summary: dict[str, Any] = {
                "method": method,
                "path": urlparse(req_url).path or "/",
                "status": status,
            }
            if ev.get("entity_id") is not None:
                summary["entity_id"] = ev["entity_id"]
            same_origin_mutations.append(summary)

    return fatal_errors, warnings, same_origin_mutations
