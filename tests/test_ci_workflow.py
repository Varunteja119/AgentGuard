import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from app.build_release import REQUIRED, build_release

ROOT = Path(__file__).resolve().parents[1]


def _fixture(root):
    for name in (
        *REQUIRED,
        "app/main.py",
        "migrations/versions/001.py",
        "policies/shop.yaml",
        "benchmarks/data.json",
        ".env",
        "agent_traces/private.json",
        "app/__pycache__/private.py",
        "benchmarks/results/performance_local.json",
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")


def test_release_allowlist_and_integrity(tmp_path):
    _fixture(tmp_path)
    artifact = build_release(tmp_path, "a" * 40)
    with ZipFile(artifact) as archive:
        manifest = json.loads(archive.read("MANIFEST.json"))
        assert set(archive.namelist()) == set(manifest["files"]) | {"MANIFEST.json"}
        assert set(REQUIRED) <= set(manifest["files"])
        assert {
            "app/main.py",
            "migrations/versions/001.py",
            "policies/shop.yaml",
            "benchmarks/data.json",
        } <= set(manifest["files"])
        assert not {
            ".env",
            "agent_traces/private.json",
            "app/__pycache__/private.py",
            "benchmarks/results/performance_local.json",
        } & set(archive.namelist())
        assert manifest["revision"] == "a" * 40
        for name, metadata in manifest["files"].items():
            data = archive.read(name)
            assert metadata == {
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
    original = artifact.read_bytes()
    assert artifact.with_suffix(".sha256").read_text().split() == [
        hashlib.sha256(original).hexdigest(),
        artifact.name,
    ]
    assert build_release(tmp_path, "a" * 40).read_bytes() == original


def test_release_rejects_invalid_revision(tmp_path):
    with pytest.raises(ValueError, match="revision"):
        build_release(tmp_path, "../escape")


def test_release_rejects_incomplete_inputs(tmp_path):
    with pytest.raises(ValueError, match="Missing"):
        build_release(tmp_path, "local")


def test_ci_gates_and_isolation():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    assert set(workflow["on"]) == {"push", "pull_request", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["verify-and-deliver"]
    assert job["env"]["AGENTGUARD_TEST_POSTGRES"] == "1"
    assert job["services"]["postgres"]["image"] == "postgres:17"
    steps = job["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)
    assert "--live" not in commands
    assert "uv sync --locked" in commands
    assert "alembic upgrade head" in commands
    assert "alembic check" in commands
    assert "pytest -q" in commands
    assert "run_benchmark --final" in commands
    assert "run_performance --postgres" in commands
    release = next(step for step in steps if step.get("name") == "Build tested release")
    assert all(
        commands.index(command) < commands.index("app.build_release")
        for command in (
            "pytest -q",
            "run_benchmark --final",
            "run_performance --postgres",
        )
    )
    assert "success()" in release["if"] and "!= 'pull_request'" in release["if"]
    for step in steps:
        if "uses" in step:
            assert len(step["uses"].split("@")[1]) == 40
