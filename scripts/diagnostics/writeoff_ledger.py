# -*- coding: utf-8 -*-
"""核销矩阵台账生成器：把 full-pluginization-inventory.md §2.2 的每个模块落到「现状」。

用法（仓库根）::

    .venv/Scripts/python.exe scripts/diagnostics/writeoff_ledger.py

输出：

* ``docs/plans/full-pluginization-writeoff.md``：197 个源码模块的核销台账（状态主记录）。
* ``.local/outputs/wave5_workpackages.md``：按责任组拆开的模块清单（Wave 5 派发用，不提交）。

「现状」只做机械判定（文件是否存在、2.0 侧是否仍导入），不替代能力等价核对：
迁入类模块即使旧文件已删，仍需责任组在交接里给出目标位置与测试证据。
"""
from __future__ import annotations

import ast
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Set, Tuple

REPO = Path(__file__).resolve().parents[2]
INVENTORY = REPO / "docs" / "plans" / "full-pluginization-inventory.md"
LEDGER = REPO / "docs" / "plans" / "full-pluginization-writeoff.md"
WORKPACKAGES = REPO / ".local" / "outputs" / "wave5_workpackages.md"

#: 包初始化文件不计入 197 个源码模块（`app_metadata.py` 计入）。
META_MODULES: Set[str] = {"bandscope/__init__.py"}

#: 2.0 侧文件：只有这些文件导入旧模块才算「2.0 仍依赖」。
SURVIVOR_PREFIXES: Tuple[str, ...] = (
    "bandscope/builtin/",
    "bandscope/kernel/",
    "bandscope/contracts/",
    "bandscope/core/",
    "bandscope/processing/",
    "bandscope/rendering/",
    "bandscope/exporting/",
    "plugins/",
    "tests/builtin/",
    "tests/kernel/",
    "tests/plugins/",
    "tests/architecture/",
    "tests/rendering/",
    "tests/processing/",
    "tests/core/",
    "tests/exporting/",
    "tests/integration/test_v2_",
)
SURVIVOR_EXACT: Tuple[str, ...] = ("start.py",)

#: 守护测试两张白名单涉及的文件（责任组 R13）。
ALLOWLIST_FILES: Set[str] = {
    "bandscope/core/local_enhancement.py",
    "bandscope/core/result_1d.py",
    "bandscope/processing/edc_operation.py",
    "bandscope/processing/scientific_analysis.py",
    "bandscope/exporting/blender_batch.py",
    "bandscope/exporting/publication_export.py",
    "bandscope/exporting/publication_models.py",
    "bandscope/exporting/publication_renderers.py",
    "bandscope/processing/display_transfer.py",
    "bandscope/ui/theme.py",
}

#: 迁入后被新实现等价取代、2.0 目标文件已无生产导入方的模块。Merge Gate 5 独立审查判定其
#: 能力由新实现等价承接，文件保留只为兼容与测试辅助——避免「测试只测孤儿模块」造成等价假象，
#: 能力等价以新实现与其测试为准。
SUPERSEDED_REMARKS: Dict[str, str] = {
    "bandscope/agent/grants.py": "2.0 目标 bandscope/builtin/agent/grants.py 现无生产导入方（授权由三档矩阵与 kernel.policy 承接），保留为兼容与测试辅助",
    "bandscope/agent/runs.py": "2.0 目标 bandscope/builtin/agent/runs.py 现无生产导入方（运行记录由新 runtime / jobs 承接），保留为兼容与测试辅助",
    "bandscope/agent/tasks.py": "2.0 目标 bandscope/builtin/agent/tasks.py 现无生产导入方（任务状态由新 runtime 承接），保留为兼容与测试辅助",
    "bandscope/app/agent_memory.py": "2.0 目标 bandscope/builtin/agent/memory.py 现无生产导入方（会话记忆由新 runtime 承接），保留为兼容与测试辅助",
    "bandscope/app/result_export_operations.py": "2.0 目标 bandscope/builtin/export/direct.py 现无生产导入方（定向导出由新 runtime → IExportService.export_page 承接），保留为兼容与测试辅助",
}

OWNER_BY_PLUGIN: Dict[str, str] = {
    "display_controls": "R12A 显示控件",
    "workspace": "R12B 工作区",
    "canvas": "R12C 画布",
    "denoise": "R12D1 去噪/增强/切片/裁剪",
    "local_enhancement": "R12D1 去噪/增强/切片/裁剪",
    "slicing": "R12D1 去噪/增强/切片/裁剪",
    "crop_selection": "R12D1 去噪/增强/切片/裁剪",
    "calibration": "R12D2 定标/数据/外壳/能谱/持久化",
    "data": "R12D2 定标/数据/外壳/能谱/持久化",
    "shell": "R12D2 定标/数据/外壳/能谱/持久化",
    "spectral_analysis": "R12D2 定标/数据/外壳/能谱/持久化",
    "persistence": "R12D2 定标/数据/外壳/能谱/持久化",
    "export": "R12E 导出",
    "agent": "R0 收口（R9C 完成后）",
    "updates": "R0 收口",
}

#: 插件 ID：核销矩阵里出现在括号说明中的插件名不是模块名，解析时跳过。
PLUGIN_IDS: Set[str] = set(OWNER_BY_PLUGIN)


def module_name(path: Path) -> str:
    parts = list(path.relative_to(REPO).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def package_of(path: Path) -> str:
    name = module_name(path)
    if path.name == "__init__.py":
        return name
    return name.rsplit(".", 1)[0] if "." in name else ""


def imports_of(tree: ast.Module, package: str) -> List[Tuple[int, str]]:
    out: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = [p for p in package.split(".") if p]
                keep = len(parts) - (node.level - 1)
                parts = parts[: max(keep, 0)]
                base = ".".join(parts + ([base] if base else []))
            out.append((node.lineno, base))
            for alias in node.names:
                out.append((node.lineno, (base + "." + alias.name) if base else alias.name))
    return out


def is_survivor(rel: str) -> bool:
    return rel in SURVIVOR_EXACT or rel.startswith(SURVIVOR_PREFIXES)


def parse_inventory() -> List[Dict[str, str]]:
    """把 §2.2 的每一行拆成 (包, 模块, 归属分类, 处置要求, 目标插件)。"""
    text = INVENTORY.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("### 2.2"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("## 3."))
    rows: List[Dict[str, str]] = []
    for line in lines[start:end]:
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[0].startswith("---") or cells[0] == "既有包":
            continue
        pkg_cell, modules_cell, class_cell, note_cell = cells[:4]
        pkg = re.sub(r"[`*]", "", pkg_cell).strip()
        if pkg.endswith("顶层"):
            pkg = ""
        else:
            if pkg.endswith("/"):
                pkg = pkg[:-1]
            if pkg.startswith("bandscope/"):
                pkg = pkg[len("bandscope/"):]
        groups: List[Tuple[str, List[str]]] = []
        if "（→" in modules_cell:
            for segment in modules_cell.split("；"):
                match = re.search(r"（→`([a-z_]+)`）", segment)
                dest = match.group(1) if match else ""
                tokens = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*(?:\.py)?)`", segment.split("（→")[0])
                groups.append((dest, tokens))
        else:
            tokens = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*(?:\.py)?)`", modules_cell)
            groups.append(("", tokens))
        # 括号说明里的目标插件名（如「拆卡后迁入 `display_controls`」「（→`shell`）」）不是模块：
        # 只有紧跟在「→」或「迁入」后面的插件 ID 才按目标插件名跳过；模块清单里的同名模块
        # （如 `bandscope/agent/export.py`——`export` 同时是插件 ID）必须保留为台账行。
        destination_tokens = {
            match.group(1)
            for match in re.finditer(r"(?:→|迁入)\s*`([A-Za-z_][A-Za-z0-9_]*(?:\.py)?)`", modules_cell)
        }
        for dest, tokens in groups:
            for token in tokens:
                name = token if token.endswith(".py") else token + ".py"
                rel = f"bandscope/{pkg}/{name}" if pkg else f"bandscope/{name}"
                if (
                    token.removesuffix(".py") in PLUGIN_IDS
                    and token in destination_tokens
                    and not (REPO / rel).is_file()
                ):
                    continue
                rows.append(
                    {
                        "package": pkg or "（顶层）",
                        "module": name,
                        "rel": rel,
                        "classification": re.sub(r"\*+", "", class_cell).strip(),
                        "note": note_cell,
                        "dest": dest,
                    }
                )
    return rows


def classify(row: Dict[str, str]) -> Tuple[str, str]:
    """返回 (处置, 目标)。"""
    text = row["classification"]
    if row["rel"] == "bandscope/core/source_session.py":
        # 核销矩阵允许「迁入 builtin.workspace（或其底层纯数据留在 core/）」；本仓库选择留在 core。
        return "保留（core）", "原地（矩阵允许）"
    if "退役删除" in text or "彻底拆解并删除" in text:
        return "删除", "—"
    if row["dest"]:
        return "迁入插件", f"builtin.{row['dest']}"
    match = re.search(r"(?:重构)?迁入 `(builtin\.[a-z_]+)`", text)
    if match:
        return "迁入插件", match.group(1)
    if "迁入 `bandscope/kernel/bootstrap.py`" in text:
        return "迁入内核", "bandscope/kernel/bootstrap.py"
    if "迁入 `bandscope/kernel/policy.py`" in text:
        return "迁入内核", "bandscope/kernel/policy.py"
    if "迁入 `bandscope/kernel/`" in text:
        return "迁入内核", "bandscope/kernel/"
    if "迁入 `bandscope/contracts/ui.py`" in text:
        return "迁入契约", "bandscope/contracts/ui.py"
    if "保留" in text or "留在共享纯库" in text or "常驻微内核" in text:
        return "保留", "原地"
    return "待判定", "—"


def owner_for(row: Dict[str, str], disposition: str, target: str) -> str:
    if row["rel"] == "bandscope/core/source_session.py":
        return "R12B 工作区"
    if disposition == "迁入插件":
        plugin = target.split(".", 1)[1] if "." in target else target
        return OWNER_BY_PLUGIN.get(plugin, "R0 收口")
    if row["rel"] in ALLOWLIST_FILES:
        return "R13 白名单清零"
    if disposition in ("删除", "迁入内核", "迁入契约"):
        return "R0 收口"
    if disposition.startswith("保留"):
        return "R0 守护"
    return "R0 收口"


def survivor_importers(rels: Set[str]) -> Dict[str, List[str]]:
    wanted = {rel[:-3].replace("/", ".") for rel in rels}
    hits: Dict[str, Set[str]] = defaultdict(set)
    for path in REPO.rglob("*.py"):
        if any(part in (".venv", ".local", ".git", "__pycache__") for part in path.parts):
            continue
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        if not is_survivor(rel):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        for line, name in imports_of(tree, package_of(path)):
            for module in wanted:
                if name == module or name.startswith(module + "."):
                    hits[module].add(f"{rel}:{line}")
    return {module: sorted(values) for module, values in hits.items()}


def main() -> int:
    rows = [row for row in parse_inventory() if row["rel"] not in META_MODULES]
    rels = {row["rel"] for row in rows}
    importers = survivor_importers(rels)

    entries = []
    for row in rows:
        disposition, target = classify(row)
        owner = owner_for(row, disposition, target)
        exists = (REPO / row["rel"]).is_file()
        module = row["rel"][:-3].replace("/", ".")
        imported_by = importers.get(module, [])
        if row["rel"] == "bandscope/app/startup.py":
            status = "保留（薄转发入口）" if exists else "异常（薄转发入口缺失）"
        elif disposition == "删除":
            status = "待删除" if exists else "已核销（已删除）"
        elif disposition.startswith("迁入"):
            if not exists:
                status = "已核销（旧文件已删）"
            elif imported_by:
                status = "待迁（2.0 仍导入旧文件）"
            else:
                status = "待删（2.0 已不导入，待删旧文件）"
        elif disposition.startswith("保留"):
            status = "保留" if exists else "异常（文件缺失）"
        else:
            status = "待判定"
        entries.append(
            {
                "rel": row["rel"],
                "package": row["package"],
                "module": row["module"],
                "disposition": disposition,
                "target": target,
                "owner": owner,
                "status": status,
                "importers": imported_by,
                "note": row["note"],
                "remark": "；".join(
                    part
                    for part in (
                        "守护白名单条目" if row["rel"] in ALLOWLIST_FILES else "",
                        SUPERSEDED_REMARKS.get(row["rel"], ""),
                    )
                    if part
                ),
            }
        )

    entries.sort(key=lambda item: item["rel"])
    missing = sorted(rel for rel in rels if not (REPO / rel).is_file())
    # 矩阵自称「无遗漏」：列出 bandscope 下既不在矩阵里、也不是 2.0 新增目录的模块。
    new_prefixes = ("bandscope/builtin/", "bandscope/kernel/", "bandscope/contracts/")
    uncovered: List[str] = []
    for path in sorted((REPO / "bandscope").rglob("*.py")):
        rel = str(path.relative_to(REPO)).replace("\\", "/")
        if path.name == "__init__.py" or rel in META_MODULES or rel in rels or rel.startswith(new_prefixes):
            continue
        uncovered.append(rel)
    counts: Dict[str, int] = defaultdict(int)
    for entry in entries:
        counts[entry["status"]] += 1

    lines: List[str] = []
    lines.append(f"# BandScope 2.0 源码模块核销台账（{len(entries)} 项）")
    lines.append("")
    lines.append("> 由 ``scripts/diagnostics/writeoff_ledger.py`` 生成；状态主记录，勿手改表格。")
    lines.append("> 判定口径来自 [核销矩阵](full-pluginization-inventory.md) §2.2：每个模块必须「已迁入目标插件 /")
    lines.append("> 留在纯库且通过零副作用静态检查 / 已按 2.0 退役清单删除」。")
    lines.append("> **机械判定不等于能力等价**：迁入类模块即使旧文件已删，仍需责任组在交接里给出目标位置与测试证据，")
    lines.append("> 并由 Merge Gate 5 独立审查与 Wave 6 的 QA-1 复核。")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append(f"- 清单模块数：{len(entries)}（核销矩阵 §2.2；包初始化文件 ``bandscope/__init__.py`` 不计入，``app_metadata.py`` 计入）")
    for status in sorted(counts):
        lines.append(f"- {status}：{counts[status]}")
    lines.append(f"- 清单提到但仓库里不存在的路径：{len(missing)}")
    for rel in missing:
        lines.append(f"  - `{rel}`")
    lines.append(f"- 矩阵未覆盖的 bandscope 模块（基线之外的 2.0 新增模块会出现在这里）：{len(uncovered)}")
    for rel in uncovered:
        lines.append(f"  - `{rel}`")
    lines.append("")
    lines.append("## 台账")
    lines.append("")
    lines.append("| # | 模块 | 处置 | 目标 | 责任组 | 现状 | 备注 | 2.0 侧导入方 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for index, entry in enumerate(entries, 1):
        imp = "、".join(f"`{item}`" for item in entry["importers"]) if entry["importers"] else "—"
        lines.append(
            f"| {index} | `{entry['rel']}` | {entry['disposition']} | {entry['target']} | {entry['owner']} | {entry['status']} | {entry['remark'] or '—'} | {imp} |"
        )
    lines.append("")
    LEDGER.write_text("\n".join(lines) + "\n", encoding="utf-8")

    by_owner: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for entry in entries:
        by_owner[entry["owner"]].append(entry)
    wp: List[str] = ["# Wave 5 工作包模块清单（由 writeoff_ledger.py 生成）", ""]
    for owner in sorted(by_owner):
        items = by_owner[owner]
        wp.append(f"## {owner}（{len(items)} 个模块）")
        wp.append("")
        for entry in items:
            imp = "、".join(entry["importers"]) if entry["importers"] else "—"
            remark = f"｜备注：{entry['remark']}" if entry["remark"] else ""
            wp.append(
                f"- `{entry['rel']}`｜{entry['disposition']} → {entry['target']}｜{entry['status']}{remark}｜2.0 导入方：{imp}"
            )
        wp.append("")
    WORKPACKAGES.parent.mkdir(parents=True, exist_ok=True)
    WORKPACKAGES.write_text("\n".join(wp) + "\n", encoding="utf-8")

    print(f"模块数 {len(entries)}；缺失路径 {len(missing)}；矩阵未覆盖 {len(uncovered)}")
    for rel in uncovered:
        print(f"  未覆盖: {rel}")
    for status in sorted(counts):
        print(f"  {status}: {counts[status]}")
    print(f"台账 -> {LEDGER.relative_to(REPO)}")
    print(f"工作包 -> {WORKPACKAGES.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
