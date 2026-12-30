# -*- coding: utf-8 -*-
r"""QA-6 static audit of a frozen BandScope package.

Verifies zero `plugins/` source leakage, zero `.bsplugin` files, the 15 bundled
plugin manifests and entry.py files, bundled file parity against the repo, and
CUDA runtime presence/absence for CPU vs NVIDIA flavors.

Usage (repo root)::

    .\.venv\Scripts\python.exe scripts\validation\qa_wave6\qa6\frozen_static_check.py \
        --dist-dir dist\BandScope --flavor cpu \
        --json-out .local\outputs\wave6-c\cpu-static.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[4]
OFFICIAL_PLUGIN_IDS = (
    "flat_band_opacity",
    "integral_demo",
    "edc_waterfall",
    "voxel_swarm_intro",
)
BENIGN_PLUGIN_DIR_PREFIXES = (
    "_internal/jedi/third_party/",
    "_internal/PyQt5/Qt5/plugins/",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tree_hashes(root: Path) -> Dict[str, str]:
    result: Dict[str, str] = {}
    if not root.is_dir():
        return result
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        result[path.relative_to(root).as_posix()] = sha256_file(path)
    return result


def translation_issues(directory: Path, source: Path) -> list[str]:
    """Require all three usable tables even if a file was omitted in the source tree."""
    issues = []
    keys = None
    for code in ("zh", "en", "de"):
        name = f"{code}.json"
        try:
            raw = (directory / name).read_bytes()
            table = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(table, dict) or not table or not all(
                isinstance(text, str) and text.strip() for text in table.values()
            ):
                issues.append(f"{name}: empty or malformed translations")
                continue
            if keys is None:
                keys = table.keys()
            elif keys != table.keys():
                issues.append(f"{name}: translation keys differ")
            if raw != (source / name).read_bytes():
                issues.append(f"{name}: content differs from source")
        except (OSError, ValueError, RecursionError) as exc:
            issues.append(f"{name}: missing or invalid ({type(exc).__name__})")
    return issues


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def inspect_pyz(exe: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {"available": False}
    try:
        from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader

        reader = CArchiveReader(str(exe))
        pyz_names = [name for name in reader.toc if name.upper().startswith("PYZ")]
        if not pyz_names:
            info["error"] = "PYZ entry not found in exe archive"
            return info
        data = reader.extract(pyz_names[0])
        with tempfile.NamedTemporaryFile(suffix=".pyz", delete=False) as handle:
            handle.write(data)
            temp_path = Path(handle.name)
        try:
            archive = ZlibArchiveReader(str(temp_path))
            keys = list(archive.toc)
        finally:
            try:
                temp_path.unlink()
            except OSError:
                pass
        leakage = [
            key
            for key in keys
            if key == "plugins"
            or key.startswith("plugins.")
            or any(plugin_id in key for plugin_id in OFFICIAL_PLUGIN_IDS)
        ]
        info.update(
            {
                "available": True,
                "entry_count": len(keys),
                "graphlib": "graphlib" in keys,
                "builtin_module_count": len(
                    [key for key in keys if key.startswith("bandscope.builtin")]
                ),
                "leakage": leakage[:20],
            }
        )
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--flavor", choices=("cpu", "nvidia"), required=True)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    dist_dir = args.dist_dir.resolve()
    internal = dist_dir / "_internal"
    if not dist_dir.is_dir():
        print(f"dist dir not found: {dist_dir}")
        return 2

    checks: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, detail: Any = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})
        suffix = f" -- {detail}" if detail and not passed else ""
        print(f"[{'PASS' if passed else 'FAIL'}] {name}{suffix}", flush=True)

    # Never descend into user trees or print their contents in the release logs.
    # Include empty directories because Inno uses createallsubdirs.
    contamination = [
        item.relative_to(dist_dir).as_posix()
        for root in (dist_dir, internal) if root.is_dir()
        for item in root.iterdir()
        if item.name.casefold() in ("userdata", "cache")
        or item.name.casefold().startswith(".bandscope-")
    ]
    check("no user data, cache or migration artifacts", not contamination, sorted(contamination))
    if contamination:
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps({
                "dist_dir": str(dist_dir), "flavor": args.flavor, "checks": checks, "passed": False,
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 1
    items = list(dist_dir.rglob("*"))
    files = [item for item in items if item.is_file()]
    total_bytes = sum(item.stat().st_size for item in files)
    total_mib = round(total_bytes / (1024 * 1024), 2)
    total_mb = round(total_bytes / 1_000_000, 1)
    print(f"dist_dir={dist_dir} flavor={args.flavor}")
    print(f"files={len(files)} total={total_mib} MiB ({total_mb} MB)")

    exe_name = "BandScope_NVIDIA.exe" if args.flavor == "nvidia" else "BandScope.exe"
    exe = dist_dir / exe_name
    exe_size = exe.stat().st_size if exe.is_file() else 0
    check(f"期望可执行文件存在：{exe_name}", exe.is_file(), str(exe))
    optional_wmi = [item.name for item in files if item.name.lower().startswith("_wmi.")
                    and item.suffix.lower() == ".pyd"]
    check("启动平台信息采用 Windows 本机回退", not optional_wmi, ", ".join(optional_wmi))
    print(f"exe={exe_name} size={exe_size} bytes")

    # ---------------- leakage checks ----------------
    bsplugin = [p for p in files if p.suffix.lower() == ".bsplugin"]
    check(
        "zero .bsplugin files",
        not bsplugin,
        [p.relative_to(dist_dir).as_posix() for p in bsplugin[:5]],
    )
    top_plugins = [
        p
        for p in items
        if p.is_dir() and p.name.lower() == "plugins" and p.parent in (dist_dir, internal)
    ]
    check(
        "no plugins directory at dist root or _internal root",
        not top_plugins,
        [p.relative_to(dist_dir).as_posix() for p in top_plugins[:5]],
    )
    official_hits = [
        p
        for p in items
        if any(plugin_id in p.as_posix().lower() for plugin_id in OFFICIAL_PLUGIN_IDS)
    ]
    check(
        "zero official external plugin paths (4 plugin ids absent)",
        not official_hits,
        [p.relative_to(dist_dir).as_posix() for p in official_hits[:5]],
    )
    bandscope_plugin_paths = []
    suspicious_plugin_files = []
    benign_plugin_roots: Dict[str, int] = {}
    for item in items:
        rel = item.relative_to(dist_dir).as_posix()
        low = rel.lower()
        if low.startswith("plugins/") or "/bandscope/plugins/" in low:
            bandscope_plugin_paths.append(rel)
        if not item.is_file():
            continue
        parts = [part.lower() for part in Path(rel).parts[:-1]]
        if "plugins" not in parts:
            continue
        if any(low.startswith(prefix.lower()) for prefix in BENIGN_PLUGIN_DIR_PREFIXES):
            root = low.split("/plugins/")[0] + "/plugins"
            benign_plugin_roots[root] = benign_plugin_roots.get(root, 0) + 1
        else:
            suspicious_plugin_files.append(rel)
    check(
        "zero top-level plugins/ or bandscope/plugins paths",
        not bandscope_plugin_paths,
        bandscope_plugin_paths[:10],
    )
    check(
        "no plugin source files outside benign third-party plugins dirs",
        not suspicious_plugin_files,
        suspicious_plugin_files[:10],
    )
    print(f"benign third-party plugins dirs: {benign_plugin_roots}")

    # ---------------- bundled plugins ----------------
    manifest_path = internal / "bandscope" / "builtin" / "product_manifest.json"
    repo_manifest = REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json"
    manifest: Dict[str, Any] = {}
    manifest_ok = manifest_path.is_file()
    if manifest_ok:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            manifest_ok = False
            manifest = {"_parse_error": f"{type(exc).__name__}: {exc}"}
    check("bundled product_manifest.json exists and parses", manifest_ok, str(manifest_path))
    bundled = manifest.get("bundled_plugins") if isinstance(manifest, dict) else None
    bundled = bundled if isinstance(bundled, list) else []
    entries_ok = bool(bundled) and all(
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str)
        and isinstance(entry.get("directory"), str)
        and entry.get("status") == "implemented"
        for entry in bundled
    )
    # 目标宿主版本以仓库清单为准，避免把版本号写死在这里（每次升版都要改）。
    repo_target_version = ""
    if repo_manifest.is_file():
        try:
            repo_target_version = str(
                json.loads(repo_manifest.read_text(encoding="utf-8")).get("target_app_version") or ""
            )
        except Exception:  # noqa: BLE001
            repo_target_version = ""
    check(
        f"product_manifest declares 15 implemented bundled plugins for {repo_target_version or 'the target host'}",
        manifest_ok
        and entries_ok
        and len(bundled) == 15
        and len({str(entry.get("id")) for entry in bundled}) == 15
        and manifest.get("product") == "BandScope"
        and bool(repo_target_version)
        and manifest.get("target_app_version") == repo_target_version,
        {
            "count": len(bundled),
            "target_app_version": manifest.get("target_app_version"),
            "product": manifest.get("product"),
        },
    )
    manifest_identical = (
        manifest_path.is_file()
        and repo_manifest.is_file()
        and manifest_path.read_bytes() == repo_manifest.read_bytes()
    )
    check(
        "bundled product_manifest.json byte-identical to repo",
        manifest_identical,
        {
            "dist_sha256": sha256_file(manifest_path) if manifest_path.is_file() else "",
            "repo_sha256": sha256_file(repo_manifest) if repo_manifest.is_file() else "",
        },
    )

    builtin_dist_root = internal / "bandscope" / "builtin"
    repo_builtin_root = REPO_ROOT / "bandscope" / "builtin"
    expected_dirs = {str(entry.get("directory")) for entry in bundled if isinstance(entry, dict)}
    actual_dirs = (
        {
            p.name
            for p in builtin_dist_root.iterdir()
            if p.is_dir() and p.name != "__pycache__"
        }
        if builtin_dist_root.is_dir()
        else set()
    )
    check(
        "bundled plugin directories match product_manifest exactly",
        actual_dirs == expected_dirs and len(expected_dirs) == 15,
        {
            "missing": sorted(expected_dirs - actual_dirs),
            "extra": sorted(actual_dirs - expected_dirs),
        },
    )

    per_plugin: List[Dict[str, Any]] = []
    locale_issues = {}
    shared = translation_issues(internal / "assets/ui/i18n", REPO_ROOT / "assets/ui/i18n")
    if shared:
        locale_issues["assets/ui/i18n"] = shared
    for entry in bundled:
        if not isinstance(entry, dict):
            continue
        plugin_id = str(entry.get("id"))
        directory = str(entry.get("directory"))
        repo_dir = repo_builtin_root / directory
        plugin_dir = builtin_dist_root / directory
        errors = translation_issues(plugin_dir / "i18n", repo_dir / "i18n")
        if errors:
            locale_issues[plugin_id] = errors
        plugin_json = plugin_dir / "plugin.json"
        entry_py = plugin_dir / "entry.py"
        issues: List[str] = []
        if not plugin_json.is_file():
            issues.append("missing plugin.json")
        if not entry_py.is_file():
            issues.append("missing entry.py")
        if plugin_json.is_file():
            try:
                payload = json.loads(plugin_json.read_text(encoding="utf-8"))
                if payload.get("id") != plugin_id:
                    issues.append(f"id mismatch: {payload.get('id')}")
                if payload.get("manifest_version") != 2:
                    issues.append(f"manifest_version={payload.get('manifest_version')}")
            except Exception as exc:  # noqa: BLE001
                issues.append(f"plugin.json parse error: {exc}")
        repo_tree = tree_hashes(repo_dir)
        dist_tree = tree_hashes(plugin_dir)
        missing = sorted(set(repo_tree) - set(dist_tree))
        extra = sorted(set(dist_tree) - set(repo_tree))
        differs = sorted(
            key for key in set(repo_tree) & set(dist_tree) if repo_tree[key] != dist_tree[key]
        )
        if missing:
            issues.append(f"missing files: {missing[:3]}")
        if extra:
            issues.append(f"extra files: {extra[:3]}")
        if differs:
            issues.append(f"content differs: {differs[:3]}")
        per_plugin.append(
            {
                "id": plugin_id,
                "directory": directory,
                "plugin_json": plugin_json.is_file(),
                "entry_py": entry_py.is_file(),
                "repo_file_count": len(repo_tree),
                "issues": issues,
            }
        )
    bad_plugins = [item for item in per_plugin if item["issues"]]
    check("offline zh/en/de translations for the host and 15 bundled plugins",
          len(per_plugin) == 15 and not locale_issues, locale_issues)
    check(
        "15 bundled plugins each have plugin.json and entry.py",
        len(per_plugin) == 15
        and all(item["plugin_json"] and item["entry_py"] for item in per_plugin),
        {"count": len(per_plugin), "bad": bad_plugins[:5]},
    )
    check(
        "15 bundled plugin trees byte-identical to repo",
        not bad_plugins and len(per_plugin) == 15,
        bad_plugins[:5],
    )
    dist_plugin_json = list(builtin_dist_root.rglob("plugin.json")) if builtin_dist_root.is_dir() else []
    dist_entry_py = list(builtin_dist_root.rglob("entry.py")) if builtin_dist_root.is_dir() else []
    check(
        "dist builtin has exactly 15 plugin.json and 15 entry.py files",
        len(dist_plugin_json) == 15 and len(dist_entry_py) == 15,
        {"plugin_json": len(dist_plugin_json), "entry_py": len(dist_entry_py)},
    )

    # ---------------- resources ----------------
    resource_files = [
        internal / "bandscope" / "exporting" / "blender_script.py",
        internal / "assets" / "app.ico",
    ]
    asset_ui = internal / "assets" / "ui"
    resources_ok = all(path.is_file() for path in resource_files) and asset_ui.is_dir() and any(
        asset_ui.iterdir()
    )
    check(
        "required resources present (blender_script.py, assets/app.ico, assets/ui)",
        resources_ok,
        {
            "missing": [str(p.relative_to(dist_dir)) for p in resource_files if not p.is_file()],
            "assets_ui_files": len(list(asset_ui.iterdir())) if asset_ui.is_dir() else 0,
        },
    )

    # ---------------- PYZ TOC ----------------
    pyz = inspect_pyz(exe) if exe.is_file() else {"available": False, "error": "exe missing"}
    check("exe embedded PYZ archive readable", bool(pyz.get("available")), pyz)
    if pyz.get("available"):
        check(
            "PYZ module table contains zero plugins/official plugin modules",
            not pyz.get("leakage"),
            pyz.get("leakage"),
        )

    # ---------------- CUDA runtime audit ----------------
    cuda_top: List[str] = []
    cuda_sizes: Dict[str, float] = {}
    if internal.is_dir():
        for child in internal.iterdir():
            if child.name.lower() in ("cupy", "cupyx", "cupy_backends", "nvidia", "cuda"):
                cuda_top.append(child.name)
                cuda_sizes[child.name] = round(dir_size(child) / (1024 * 1024), 1)
    cupy_paths = [p for p in items if "cupy" in p.relative_to(dist_dir).as_posix().lower()]
    cuda_related = [
        p
        for p in files
        if any(token in p.name.lower() for token in ("cupy", "cudart", "nvrtc", "cublas", "cudnn"))
    ]
    nvidia_root = internal / "Lib" / "site-packages" / "nvidia"
    nvidia_files = [p for p in files if nvidia_root in p.parents]
    if nvidia_root.is_dir():
        cuda_top.append("Lib/site-packages/nvidia")
        cuda_sizes["Lib/site-packages/nvidia"] = round(sum(p.stat().st_size for p in nvidia_files)/1024**2, 1)
    if args.flavor == "cpu":
        check(
            "CPU package has zero CUDA runtime (cupy/cupyx/cuda/nvidia)",
            not cuda_top and not cupy_paths and not cuda_related,
            {
                "cuda_top": cuda_top,
                "cupy_paths": [p.relative_to(dist_dir).as_posix() for p in cupy_paths[:5]],
                "cuda_related": [p.name for p in cuda_related[:10]],
            },
        )
    else:
        has_cupy = (internal / "cupy").is_dir() or bool(cupy_paths)
        nvrtc_dirs = {p.parent for p in nvidia_files
                      if p.name.lower().startswith("nvrtc64_") and p.suffix.lower() == ".dll"}
        has_nvidia = bool(nvrtc_dirs)
        builtin_dirs = {p.parent for p in nvidia_files
                        if p.name.lower().startswith("nvrtc-builtins64_") and p.suffix.lower() == ".dll"}
        check("NVRTC has adjacent compiler builtins", has_nvidia and nvrtc_dirs <= builtin_dirs)
        misplaced = [str(p.relative_to(internal)) for p in files
                     if (internal / "nvidia") in p.parents and p.suffix.lower() == ".dll"]
        check("CUDA wheel DLLs use one site-packages layout", not misplaced, misplaced)
        check("Compiled CuPy dependencies include graphlib", pyz.get("graphlib") is True)
        backend = internal / "cupy_backends" / "cuda"
        check("CuPy compiled CUDA loader is present",
              any(p.is_file() for p in backend.glob("_softlink*.pyd")), str(backend))
        check(
            "NVIDIA package includes CUDA runtime dirs (cupy + nvidia/cuda)",
            has_cupy and has_nvidia,
            {"cuda_top": sorted(cuda_top), "sizes_MiB": cuda_sizes, "nvidia_files": len(nvidia_files)},
        )

    passed = all(item["passed"] for item in checks)
    report = {
        "dist_dir": str(dist_dir),
        "flavor": args.flavor,
        "exe": exe_name,
        "exe_size_bytes": exe_size,
        "total_bytes": total_bytes,
        "total_mib": total_mib,
        "total_mb": total_mb,
        "file_count": len(files),
        "checks": checks,
        "passed": passed,
        "bundled_plugins": per_plugin,
        "pyz": pyz,
        "cuda_top": sorted(cuda_top),
        "cuda_sizes_mib": cuda_sizes,
        "benign_third_party_plugin_files": benign_plugin_roots,
    }
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"report written: {args.json_out}")
    print("RESULT:", "PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
