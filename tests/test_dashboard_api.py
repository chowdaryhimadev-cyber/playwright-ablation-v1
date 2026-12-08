import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import dashboard.server as server


def _seed_disk_run(base_dir: Path, run_id: str, url: str = "https://example.com", ablation: str = "KILLED") -> None:
    run_dir = base_dir / "qa-artifacts" / run_id
    (run_dir / "output" / "tests").mkdir(parents=True, exist_ok=True)
    (run_dir / "output" / "pages").mkdir(parents=True, exist_ok=True)
    (run_dir / "output" / "ir").mkdir(parents=True, exist_ok=True)
    (run_dir / "workspace.json").write_text(
        json.dumps({"run_id": run_id, "target_url": url, "prompt": "Verify login flow"}),
        encoding="utf-8",
    )
    (run_dir / "verdict.json").write_text(
        json.dumps({"run_id": run_id, "exit_code": 0, "ablation": ablation, "counts": {"PASSED": 1, "FAILED": 0}}),
        encoding="utf-8",
    )
    (run_dir / "output" / "tests" / "example.spec.ts").write_text(
        'import { test, expect } from "@playwright/test";\n',
        encoding="utf-8",
    )
    (run_dir / "output" / "pages" / "ExamplePage.ts").write_text(
        "export class ExamplePage {}\n",
        encoding="utf-8",
    )
    (run_dir / "output" / "ir" / "plan.json").write_text(
        json.dumps({"pom_class_name": "ExamplePage", "locators": [], "spec_flow": []}),
        encoding="utf-8",
    )
    (run_dir / "run.log").write_text("[PASS] Verified\n", encoding="utf-8")


def test_dashboard_serves_polished_index():
    client = TestClient(server.app)
    res = client.get("/")
    assert res.status_code == 200
    assert "ir_compiler_history_v1" in res.text
    assert "deleteSessionRun" in res.text
    assert "resultAblationPill" in res.text


def test_disk_runs_index_get_and_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "BASE_DIR", tmp_path)
    _seed_disk_run(tmp_path, "run_alpha", "https://www.saucedemo.com", ablation="KILLED")
    _seed_disk_run(tmp_path, "run_beta", "https://www.ycombinator.com/companies", ablation="SURVIVED")

    client = TestClient(server.app)
    listing = client.get("/api/runs")
    assert listing.status_code == 200
    runs = listing.json()["runs"]
    ids = {r["id"] for r in runs}
    assert ids == {"run_alpha", "run_beta"}
    alpha = next(r for r in runs if r["id"] == "run_alpha")
    assert alpha["ablation"] == "KILLED"
    assert alpha["source"] == "disk"
    assert alpha["host"] == "www.saucedemo.com"

    detail = client.get("/api/runs/run_alpha")
    assert detail.status_code == 200
    body = detail.json()
    assert "playwright/test" in body["spec_code"]
    assert "ExamplePage" in body["pom_code"]
    assert body["ir_json"]["pom_class_name"] == "ExamplePage"
    assert body["logs"] == ["[PASS] Verified"]

    deleted = client.delete("/api/runs/run_alpha")
    assert deleted.status_code == 200
    assert deleted.json()["ok"] is True

    after_listing = client.get("/api/runs").json()["runs"]
    assert [r["id"] for r in after_listing] == ["run_beta"]
    assert client.get("/api/runs/run_alpha").status_code == 404


def test_disk_runs_rejects_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "BASE_DIR", tmp_path)
    (tmp_path / "qa-artifacts").mkdir(parents=True, exist_ok=True)
    client = TestClient(server.app)

    for bad_id in ("..%2F..%2Fetc", "..\\..\\secret", "..", "foo..bar"):
        res_get = client.get(f"/api/runs/{bad_id}")
        res_del = client.delete(f"/api/runs/{bad_id}")
        assert res_get.status_code in (400, 404)
        assert res_del.status_code in (400, 404)
