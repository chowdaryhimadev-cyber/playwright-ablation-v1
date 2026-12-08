"""Shared deterministic fixture hooks; generated specs never hand patched."""
import json
import os
from pathlib import Path

from schemas import ApiFixtureModel
from engine.run_workspace import owned_state_path

SOURCE = Path(__file__).resolve().parents[1] / "test_utils" / "resource_lifecycle.ts"


def install_resource_helper(directory: Path) -> Path:
    target = owned_state_path(directory / "resource_lifecycle.ts")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(SOURCE.read_bytes())
    return target


def lifecycle_hooks(fixtures: list[ApiFixtureModel], spec_directory: Path,
                    helper_directory: Path | None = None) -> tuple[str, str]:
    helper = install_resource_helper(helper_directory or spec_directory.parent / "fixtures")
    relative = os.path.relpath(helper.with_suffix(""), spec_directory).replace("\\", "/")
    if not relative.startswith("."):
        relative = "./" + relative
    unique = {fixture.fixture_id: fixture for fixture in fixtures}
    serialized = []
    for fixture in unique.values():
        from agents.api_fixture_generator import sanitize_payload
        data = fixture.model_dump(mode="json")
        data["setup_payload"] = sanitize_payload(data["setup_payload"])
        data.pop("entity_name")
        data.pop("isolated")
        serialized.append("    await resourceLifecycle.seed(" + json.dumps(data) + ");")
    hooks = "\n".join([
        "  let resourceLifecycle: ResourceLifecycle;",
        "  test.beforeEach(async ({ request }, testInfo) => {",
        "    resourceLifecycle = new ResourceLifecycle(request, testInfo);",
        *serialized,
        "  });",
        "  test.afterEach(async () => {",
        "    if (resourceLifecycle) await resourceLifecycle.cleanup();",
        "  });",
    ])
    return f"import {{ ResourceLifecycle }} from {json.dumps(relative)};", hooks
