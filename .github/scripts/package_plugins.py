from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path

EXCLUDE_DIRS = {
    "__pycache__",
    ".git",
    ".github",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "node_modules",
    "tests",
    "dist",
}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".pyd", ".zip"}


def discover_plugin_dirs(repo_root: Path) -> list[Path]:
    """Find AstrBot plugin directories (depth 1 or 2) containing metadata.yaml and main.py."""
    found: list[Path] = []
    for candidate in sorted(repo_root.iterdir()):
        if not candidate.is_dir() or candidate.name.startswith(".") or candidate.name == "dist":
            continue
        if (candidate / "metadata.yaml").is_file() and (candidate / "main.py").is_file():
            found.append(candidate)
            continue
        for sub in sorted(candidate.iterdir()):
            if not sub.is_dir() or sub.name.startswith(".") or sub.name in EXCLUDE_DIRS:
                continue
            if (sub / "metadata.yaml").is_file() and (sub / "main.py").is_file():
                found.append(sub)
    return found


def parse_metadata_fields(metadata_path: Path) -> dict[str, str]:
    """Extract basic top-level scalar fields from metadata.yaml without external deps."""
    fields: dict[str, str] = {}
    for line in metadata_path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([a-zA-Z0-9_]+)\s*:\s*(.+?)\s*$", line)
        if not match:
            continue
        key, val = match.group(1), match.group(2).strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        fields[key] = val
    return fields


def sanitize_zip_stem(name: str, fallback: str) -> str:
    """Convert display_name into a safe cross-platform ZIP stem."""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or fallback


def package_plugin(
    plugin_dir: Path,
    dist_dir: Path,
) -> tuple[Path, str, dict[str, str]]:
    """Package a single plugin directory into dist/<plugin_dir.name>.zip."""
    folder_name = plugin_dir.name
    meta = parse_metadata_fields(plugin_dir / "metadata.yaml")
    display = meta.get("display_name") or meta.get("name") or folder_name
    label_stem = sanitize_zip_stem(display, folder_name)
    zip_path = dist_dir / f"{folder_name}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(plugin_dir):
            dirs[:] = sorted(
                d for d in dirs if d not in EXCLUDE_DIRS and not d.startswith(".")
            )
            root_path = Path(root)
            for fname in sorted(files):
                if fname == ".DS_Store":
                    continue
                file_path = root_path / fname
                if file_path.suffix.lower() in EXCLUDE_SUFFIXES:
                    continue
                rel = file_path.relative_to(plugin_dir)
                arcname = Path(folder_name) / rel
                zf.write(file_path, arcname.as_posix())

    return zip_path, f"{label_stem}.zip", meta


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    dist_dir = repo_root / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    for old_zip in dist_dir.glob("*.zip"):
        old_zip.unlink()

    plugin_dirs = discover_plugin_dirs(repo_root)
    if not plugin_dirs:
        raise SystemExit("No AstrBot plugins found in repository.")

    notes_lines = [
        "自动打包仓库内所有 AstrBot 插件（每个 `.zip` 均可直接在 AstrBot WebUI 中上传安装）。",
        "",
        "| 插件目录 | 显示名称 | 版本 | Release 展示名 | 文件名 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    asset_specs: list[str] = []

    for pdir in plugin_dirs:
        zip_path, label_name, meta = package_plugin(pdir, dist_dir)
        display = meta.get("display_name") or meta.get("name") or pdir.name
        version = meta.get("version") or "-"
        notes_lines.append(
            f"| `{pdir.name}` | {display} | `{version}` | `{label_name}` | `{zip_path.name}` |"
        )
        asset_specs.append(f"dist/{zip_path.name}#{label_name}")
        print(f"Packaged: {zip_path.name} -> label={label_name} ({display} {version})")

    commit_sha = os.environ.get("GITHUB_SHA", "")[:7]
    if commit_sha:
        notes_lines.extend(["", f"构建提交：`{commit_sha}`"])

    (dist_dir / "RELEASE_NOTES.md").write_text(
        "\n".join(notes_lines) + "\n", encoding="utf-8"
    )
    (dist_dir / "assets.txt").write_text(
        "\n".join(asset_specs) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
