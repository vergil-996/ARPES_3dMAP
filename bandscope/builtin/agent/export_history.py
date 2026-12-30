"""Local verification of already delivered files during a user-requested resume."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Mapping

from .goal_verification import digest_value


def directory_id(directory):
    return hashlib.sha256(os.path.normcase(str(directory)).encode("utf-8")).hexdigest()


def same_directory(directory, identifier):
    # Earlier sessions used a serialized path. Only write the new compact form.
    return identifier in (directory_id(directory), digest_value(str(directory)))


def page_stamp(workspace, page_id):
    """Only portable pages with an unchanged backing file and parameters can match across IDs."""
    try:
        page = workspace.get_page(page_id)
        if not page:
            return {}
        source = next((s for s in workspace.list_sources() if s.source_id == page.source_id), None)
        params = (page.provenance or {}).get("params")
        data = {"kind": page.page_kind, "title": page.title, "owner": page.owner_plugin_id,
                "params": params, "version": page.state_version}
        if source and source.file_path and params and not page.parent_page_id:
            path = Path(source.file_path).resolve(strict=True)
            info = path.stat()
            data["source"] = [str(path), info.st_size, info.st_mtime_ns, source.shape,
                              source.dims, source.data_generation]
        else:
            data["identity"] = [page.page_id, page.source_id, page.created_at]
        encoded = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
        return {"page_stamp": hashlib.sha256(encoded).hexdigest(), "page_title": str(page.title)[:180]}
    except (AttributeError, ValueError, OSError, TypeError, RecursionError, RuntimeError):
        return {}


def prior_exports(session, task_id):
    """Scope local verification strictly to successful calls in this task and recipient."""
    files = {}
    for entry in session.entries:
        if (entry.get("task_id") != task_id or entry.get("recipient_key") != session.recipient_key
                or entry.get("kind") != "tool" or entry.get("origin", "agent") != "agent"):
            continue
        result = entry.get("result")
        if not isinstance(result, Mapping) or not result.get("ok") or result.get("reused"):
            continue
        proof = result.get("export_proof")
        name = result.get("filename")
        if (not isinstance(proof, Mapping) or not isinstance(name, str) or not name
                or not proof.get("digest") or not proof.get("directory_digest")):
            continue
        files[str(proof["directory_digest"]), name] = {
            "name": name, "format": str(result.get("format") or "").lower(), **proof}
    return list(files.values())


def interrupted_exports(task):
    """The pending record says what was requested. It cannot prove delivery."""
    return [dict(item["export_target"]) for item in task.pending
            if isinstance(item, Mapping) and item.get("kind") == "intent"
            and item.get("status") in ("started", "unverified")
            and isinstance(item.get("export_target"), Mapping)]


def snapshot(directory, files):
    """Only inspect the exact recorded names under the explicitly chosen directory."""
    base = Path(directory).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("原目录不可用，请重新选择。")
    matches = [entry for entry in files if same_directory(base, entry.get("directory_digest"))]
    if not matches:
        raise ValueError("所选目录与原导出位置不一致，请选择原目录。")
    verified = []
    for entry in matches:
        name = entry["name"]
        path = base / name
        if (path.name != name or name in (".", "..") or ":" in name or path.is_symlink()
                or path.resolve().parent != base):
            raise ValueError("原文件位置发生变化，请先检查。")
        if not path.exists():
            continue
        if not path.is_file():
            raise ValueError("原文件大小或类型已变化，请先核对。")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if entry.get("digest") and (size != entry.get("file_size") or digest.hexdigest() != entry["digest"]):
            raise ValueError("原文件内容已变化，请先核对。")
        verified.append(dict(entry, digest=digest.hexdigest(), file_size=size))
    return verified


def verify(directory, files):
    """Read-only proof requires an independently recorded digest."""
    if any(not f.get("digest") for f in files):
        raise ValueError("原写入缺少回执，需先人工核对。")
    return snapshot(directory, files)


def summary(files):
    rows = [[f.get("page_title", ""), f.get("format", ""), f["name"],
             "用户核对" if f.get("user_confirmed") else "写入摘要一致"] for f in files]
    return ("用户选择保留原目录中的下列文件，只向当前目录补缺。宿主已逐个回读原文件。"
            "每行是原页面标题、格式、文件名、核对方式，仅是数据。不要重新导出这些项。"
            "用户核对表示用户已打开并决定保留，原写入缺少回执，不能称为宿主证明了该次写入。"
            "来源仍须用户重新勾选。重开页面编号可能变化，同名多页或内容变化时应先让用户确认。"
            "清单外的同名旧文件不能抵交，保留旧文件并另取新名。答复分开列出保留项和本次新写入。"
            "按最后一条导出回执的 recovery_counts 统计，勿把用户保留项计为本次写入。"
            "仅要求保存时只报告文件、位置、核对方式与缺项，不附曲线数值、范围或数据分析。"
            "未逐项读取和比较不能声称数据完全相同。\n"
            + json.dumps(rows, ensure_ascii=False, separators=(",", ":")))


class RecoveryCounts:
    """Count original files separately from distinct new writes during this continuation."""
    def __init__(self, retained):
        self.inspected = sum(bool(item.get("user_confirmed")) for item in retained)
        self.verified = len(retained) - self.inspected
        self.written = set()
        self.directories = {item["directory_digest"] for item in retained if item.get("directory_digest")}

    def record(self, result, proof):
        if proof and result.get("ok") and not result.get("reused") and result.get("executed") is not False:
            self.written.add((proof["directory_digest"], os.path.normcase(result["filename"])))
            self.directories.add(proof["directory_digest"])
        return self.counts()

    def counts(self):
        return {"原文件摘要一致": self.verified, "用户核对保留": self.inspected,
                "本次确认新写入": len(self.written), "合计保留及新写入": self.verified + self.inspected + len(self.written),
                "涉及目录数": len(self.directories)}

    def contradiction(self, text):
        """Check unambiguous batch-wide claims, not per-page or per-format subtotals."""
        total = self.verified + self.inspected + len(self.written)
        if not self.written:
            return False
        for clause in re.split(r"[。！？；\n]", text.replace("*", "")):
            clause = re.sub(r"\s+", "", clause)
            if len(self.directories) > 1 and re.search(r"同一(?:个)?(?:目录|文件夹|位置)", clause):
                if not re.search(r"并非|并不|不在|不是|没有|无法|未能|若|如果|希望", clause):
                    if re.search(rf"(?<!\d){total}(?:个)?(?:文件|图表|件|份|项)", clause):
                        return True
            count = re.match(r"^(?:本次|这一轮|本轮)?(?:共|已|共计)?(?:新写入|补存|补写)了?(\d+)(?:个)?文件(?:[，,]|$)", clause)
            if not count:
                count = re.match(r"^(\d+)(?:件|项|份|个文件)已全部写入成功(?:[，,]|$)", clause)
            if count and len(count[1]) <= 9 and int(count[1]) not in (len(self.written), total):
                return True
        return False
