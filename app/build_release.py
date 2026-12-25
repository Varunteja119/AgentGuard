"""Build an allowlisted, reproducible runtime source bundle."""

import argparse
import hashlib
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = (
    "README.md",
    "pyproject.toml",
    "uv.lock",
    "alembic.ini",
    ".python-version",
    ".env.example",
    "compose.yaml",
    "compose.deploy.yaml",
    "Dockerfile",
    ".dockerignore",
    ".env.deploy.example",
    "render.yaml",
    "agentguard.py",
    "demo.py",
    "app/dashboard/index.html",
    "app/dashboard/styles.css",
    "app/dashboard/app.js",
    "migrations/script.py.mako",
    "benchmarks/results/final_benchmark.json",
    "benchmarks/results/final_benchmark.md",
)
PATTERNS = (
    "app/**/*.py",
    "migrations/**/*.py",
    "policies/*.yaml",
    "benchmarks/*.json",
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry(archive: ZipFile, name: str, data: bytes) -> None:
    info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, data, compress_type=ZIP_DEFLATED)


def build_release(root: Path, revision: str) -> Path:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|local)", revision):
        raise ValueError("revision must be a full lowercase Git SHA or local")
    root = root.resolve()
    paths = {root / name for name in REQUIRED}
    for pattern in PATTERNS:
        for path in root.glob(pattern):
            if not any(
                part.startswith(".") or part == "__pycache__"
                for part in path.relative_to(root).parts
            ):
                paths.add(path)
    files = {}
    for path in sorted(paths):
        name = path.relative_to(root).as_posix()
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing or linked release input: {name}")
        files[name] = path.read_bytes()
    manifest = {
        "schema_version": 1,
        "revision": revision,
        "files": {
            name: {"sha256": _digest(data), "bytes": len(data)}
            for name, data in sorted(files.items())
        },
    }
    files["MANIFEST.json"] = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode()
    output = root / "dist"
    if output.resolve() != output:
        raise ValueError("Linked release output directory")
    output.mkdir(exist_ok=True)
    target = output / f"agentguard-{revision}.zip"
    checksum = target.with_suffix(".sha256")
    if target.is_symlink() or checksum.is_symlink():
        raise ValueError("Linked release output file")
    with ZipFile(target, "w") as archive:
        for name, data in sorted(files.items()):
            _entry(archive, name, data)
    with ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise ValueError("Release archive verification failed")
    checksum.write_text(
        f"{_digest(target.read_bytes())}  {target.name}\n", encoding="utf-8"
    )
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", default="local")
    args = parser.parse_args()
    print(build_release(ROOT, args.revision))


if __name__ == "__main__":
    main()
