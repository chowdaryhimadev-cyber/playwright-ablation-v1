"""
utils/naming.py
================
Canonical Naming Authority for the QA Automation Pipeline.
Enforces 100% agreement across all agents for module slugs, POM class names,
POM file names, spec file names, handoff JSON paths, and auth state paths.
"""

from pathlib import Path
import hashlib
import re
from typing import Union
from urllib.parse import urlparse, urljoin
from engine.run_workspace import artifact_path


def resolve_target_route(base_url: str, route: str) -> str:
    """Resolve supplied/observed routes without changing the target origin."""
    def origin(value: str) -> tuple:
        if not isinstance(value, str) or not value or any(ord(char) <= 32 for char in value) or "\\" in value:
            raise ValueError("Invalid target route characters")
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Target routes require HTTP(S) without credentials")
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)

    expected = origin(base_url)
    if not isinstance(route, str) or not route or any(ord(char) <= 32 for char in route) or "\\" in route:
        raise ValueError("Invalid target route characters")
    resolved = urljoin(base_url, route)
    if origin(resolved) != expected:
        raise ValueError("Target route changes application origin")
    return resolved


def get_module_slug(module: str) -> str:
    """
    Return a readable route slug, retaining query/fragment identity by digest.

    Examples:
        "/" -> "home"
        "" -> "home"
        "/forgot-password.html" -> "forgot_password_html"
        "/dashboard.html" -> "dashboard_html"
        "/settings/profile" -> "settings_profile"
        "/search?query=test&sort=asc" -> "search_route_<identity digest>"
        "https://oppex.io/forgot-password.html" -> "forgot_password_html"
    """
    if not module or not isinstance(module, str):
        return "home"

    s = module.strip()

    # If full URL, strip scheme and domain (e.g. https://oppex.io/path -> /path)
    s = re.sub(r'^https?://[^/]+', '', s)

    # Query/fragment values are route identity, not readable filename content.
    route_identity = s if "?" in s or "#" in s else None
    if route_identity is not None:
        s = re.split(r"[?#]", s, maxsplit=1)[0]

    # Replace all non-alphanumeric characters with underscores
    s = re.sub(r'[^a-zA-Z0-9]+', '_', s)

    # Collapse multiple consecutive underscores and strip leading/trailing
    s = re.sub(r'_+', '_', s).strip('_')

    # Convert to lowercase
    s = s.lower()

    slug = s or "home"
    if route_identity is not None:
        slug += "_route_" + hashlib.sha256(route_identity.encode("utf-8")).hexdigest()[:16]
    return slug


def get_pom_class_name(module: str) -> str:
    """
    Returns the PascalCase class name with a 'Page' suffix.

    Examples:
        "/" -> "HomePage"
        "/forgot-password.html" -> "ForgotPasswordHtmlPage"
        "/login-page" -> "LoginPage"
        "/settings/user-profile" -> "SettingsUserProfilePage"
    """
    slug = get_module_slug(module)
    words = [w for w in slug.split('_') if w]
    class_name = "".join(w.capitalize() for w in words)

    if not class_name.endswith("Page"):
        class_name += "Page"

    # Ensure class name is a valid TypeScript identifier (cannot start with a digit)
    if class_name and class_name[0].isdigit():
        class_name = f"Route{class_name}"

    # Avoid collisions with imported Playwright 'Page' type or base POM classes
    reserved_names = {
        "Page": "PageModulePage",
        "BasePage": "BasePageModulePage",
        "BaseComponent": "BaseComponentModulePage",
    }
    if class_name in reserved_names:
        return reserved_names[class_name]

    return class_name


def get_pom_file_name(module: str, include_ext: bool = True) -> str:
    """
    Returns the canonical POM file name.

    Examples:
        "/forgot-password.html" -> "forgot_password_htmlPage.ts" (include_ext=True)
        "/forgot-password.html" -> "forgot_password_htmlPage" (include_ext=False)
    """
    slug = get_module_slug(module)
    base = f"{slug}Page"
    return f"{base}.ts" if include_ext else base


def get_pom_file_stem(module: str) -> str:
    """Returns the POM file stem without extension."""
    return get_pom_file_name(module, include_ext=False)


def get_pom_import_path(module: str) -> str:
    """
    Returns the relative TypeScript import specifier for use in spec files.
    Example: "../pages/forgot_password_htmlPage"
    """
    return f"../pages/{get_pom_file_stem(module)}"


def get_spec_file_name(module: str, include_ext: bool = True) -> str:
    """
    Returns the canonical test spec file name.

    Examples:
        "/forgot-password.html" -> "forgot_password_html.spec.ts" (include_ext=True)
        "/forgot-password.html" -> "forgot_password_html.spec" (include_ext=False)
    """
    slug = get_module_slug(module)
    if slug and slug[0].isdigit():
        slug = f"route_{slug}"
    return f"{slug}.spec.ts" if include_ext else f"{slug}.spec"


def get_spec_file_stem(module: str) -> str:
    """Returns the spec file stem without extension."""
    return get_spec_file_name(module, include_ext=False)


def get_handoff_file_name(module: str) -> str:
    """
    Returns the canonical handoff contract JSON filename.
    Example: "forgot_password_html_handoff.json"
    """
    return f"{get_module_slug(module)}_handoff.json"


def get_auth_cache_key(url_or_domain: str) -> str:
    """
    Return hostname + short hash of base path for path-isolated auth caches.
    Example:
        'https://marmelab.com/react-admin-todo' -> 'marmelab_com_62060446'
        'https://marmelab.com/react-admin-helpdesk' -> 'marmelab_com_b34eaaf7'
        'https://oppex.io' -> 'oppex_io'
    """
    if not url_or_domain or not isinstance(url_or_domain, str):
        return "default"

    raw = url_or_domain.strip()
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or (parsed.netloc.split('@')[-1].split(':')[0] if parsed.netloc else "")).lower()
        path = (parsed.path or "").rstrip('/')
    else:
        parts = raw.split('/', 1)
        host = parts[0].split('@')[-1].split(':')[0].lower()
        path = ('/' + parts[1].rstrip('/')) if len(parts) > 1 and parts[1] else ""

    host_slug = re.sub(r'[^a-zA-Z0-9]+', '_', host).strip('_') or "default"
    if path and path != "/":
        path_hash = hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
        return f"{host_slug}_{path_hash}"
    return host_slug


def get_domain_slug(url_or_domain: str) -> str:
    """
    Normalizes a domain or full URL into a safe domain slug for storage states.
    Uses path-isolated auth cache key when a path is present.
    Example: "https://oppex.io" -> "oppex_io"
    """
    return get_auth_cache_key(url_or_domain)


def get_storage_state_file_name(url_or_domain: str) -> str:
    """
    Returns the canonical storage state filename for domain/path-isolated auth.
    Example: "oppex_io.json" or "marmelab_com_62060446.json"
    """
    return f"{get_auth_cache_key(url_or_domain)}.json"


# ── Path Resolution Helpers ──────────────────────────────────────────────────

def get_pom_path(module: str, base_dir: Union[str, Path] = "output/pages") -> Path:
    """Resolves the full Path to the module's POM file."""
    return artifact_path(base_dir) / get_pom_file_name(module, include_ext=True)


def get_spec_path(module: str, base_dir: Union[str, Path] = "output/tests") -> Path:
    """Resolves the full Path to the module's spec file."""
    return artifact_path(base_dir) / get_spec_file_name(module, include_ext=True)


def get_handoff_path(module: str, base_dir: Union[str, Path] = "qa-artifacts") -> Path:
    """Resolves the full Path to the module's handoff JSON contract."""
    return artifact_path(base_dir) / get_handoff_file_name(module)


def get_auth_state_path(url_or_domain: str, base_dir: Union[str, Path] = "playwright/.auth") -> Path:
    """
    Resolves the full Path to the domain-isolated auth storage state JSON.
    If the exact domain file does not exist, checks for the alternative www/non-www variant.
    """
    base = artifact_path(base_dir)
    canonical_file = base / get_storage_state_file_name(url_or_domain)
    if canonical_file.exists():
        return canonical_file

    # Check alternate (strip or add www)
    slug = get_domain_slug(url_or_domain)
    if slug.startswith("www_"):
        alt_slug = slug[4:]
        alt_file = base / f"{alt_slug}.json"
        if alt_file.exists():
            return alt_file
    else:
        alt_file = base / f"www_{slug}.json"
        if alt_file.exists():
            return alt_file

    return canonical_file


__all__ = [
    "get_module_slug",
    "get_pom_class_name",
    "get_pom_file_name",
    "get_pom_file_stem",
    "get_pom_import_path",
    "get_spec_file_name",
    "get_spec_file_stem",
    "get_handoff_file_name",
    "get_domain_slug",
    "get_auth_cache_key",
    "get_storage_state_file_name",
    "get_pom_path",
    "get_spec_path",
    "get_handoff_path",
    "get_auth_state_path",
]
