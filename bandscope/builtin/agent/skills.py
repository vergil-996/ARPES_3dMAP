"""User Skill store: one stable-ID folder per Skill holding a SKILL.md (no Qt)."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from bandscope.app_metadata import APP_NAME

NAME_MAX = 60
SUMMARY_MAX = 200
BODY_MAX = 20000
FILE_MAX = 64 * 1024
BUILTIN_NAMES = ("计划模式", "目标模式")
_RESERVED = frozenset(name.casefold() for name in BUILTIN_NAMES)
_SKILL_ID = re.compile(r"[0-9a-f]{16,32}")
_SKILL_FILE = "SKILL.md"

_APPLICABILITY_DEFAULT = "未单独指定；根据执行步骤与当前数据、用户需求判断。"
_PARAMETERS_DEFAULT = "未单独指定；缺少必要参数时向用户询问。"

_WINDOWS_PATH = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|\\\\[A-Za-z0-9_.-]+\\|%LOCALAPPDATA%|%APPDATA%|\$\(?HOME\)?|~/")
_POSIX_PATH = re.compile(r"(?<![A-Za-z0-9_.-])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+")
_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_\-]{16,}")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}")
_ASSIGNED = re.compile(r"(?i)(api[_-]?key|token|secret|password|authorization)(\s*[:=：]\s*)([^\s\"',;]{4,})")
_URL_CREDENTIALS = re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@")
_ID_ASSIGNED = re.compile(
    r"(?i)\b(?:source[_-]?id|page[_-]?id|result[_-]?id|revision)\b\s*[:=：]\s*[\"']?[A-Za-z0-9_\-]{4,}")
_UUID = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_DATA_URL = re.compile(r"data:image/[A-Za-z0-9.+\-]+;base64,")
_BASE64 = re.compile(r"[A-Za-z0-9+/]{512,}={0,2}")
_NUMBER_RUN = re.compile(r"(?<![\w.])(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\s*,\s*){31,}"
                         r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")

_HEADING = re.compile(r"^\s{0,3}#{1,4}\s*(.+?)\s*$")


class SkillError(Exception):
    """A readable Skill failure with a stable code."""

    def __init__(self, code, message="", **details):
        self.code = code
        self.details = details
        super().__init__(message or code)


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    summary: str
    body: str
    path: str
    modified: float

    def to_dict(self, include_body=True):
        data = {"id": self.id, "name": self.name, "summary": self.summary,
                "path": self.path, "modified": self.modified}
        if include_body:
            data["body"] = self.body
        return data


def default_root(*, storage=None) -> Path:
    """Where user Skills live for the current user."""
    override = os.environ.get("BANDSCOPE_AGENT_HOME", "").strip()
    if override:
        return Path(override).expanduser() / "skills"
    if storage is not None:
        return Path(storage.path("skills"))
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "agent" / "skills"


def _one_line(value, field, limit):
    if not isinstance(value, str):
        raise SkillError("invalid_" + field, field + " must be text", field=field)
    text = " ".join(value.split())
    if not text:
        raise SkillError("invalid_" + field, field + " must not be empty", field=field)
    if len(text) > limit:
        raise SkillError("invalid_" + field, field + " is too long (max %d)" % limit,
                         field=field, max_length=limit)
    return text


def _valid_name(name):
    text = _one_line(name, "name", NAME_MAX)
    if text.casefold() in _RESERVED:
        raise SkillError("reserved_name", "built-in Skill names are reserved", name=text)
    return text


def _valid_content(text, field):
    for label, pattern in (
        ("absolute_path", _WINDOWS_PATH), ("absolute_path", _POSIX_PATH),
        ("secret", _KEY_LIKE), ("secret", _BEARER), ("secret", _ASSIGNED),
        ("secret", _URL_CREDENTIALS), ("data_source_id", _ID_ASSIGNED),
        ("data_source_id", _UUID), ("experimental_data", _DATA_URL),
        ("experimental_data", _BASE64), ("experimental_data", _NUMBER_RUN),
    ):
        if pattern.search(text):
            raise SkillError("invalid_content", "Skill content contains forbidden %s" % label,
                             field=field, reason=label)


def _split_body(body):
    """Split an optional Markdown body into applicability, parameters and steps."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    buckets = {"applicability": [], "parameters": [], "steps": []}
    found = False
    current = "steps"
    for line in lines:
        match = _HEADING.match(line)
        if match:
            title = match.group(1).strip()
            target = None
            if "适用" in title:
                target = "applicability"
            elif "参数" in title:
                target = "parameters"
            elif any(word in title for word in ("执行步骤", "执行说明", "步骤", "流程")):
                target = "steps"
            if target is not None:
                found = True
                current = target
                continue
        buckets[current].append(line)
    parts = {key: "\n".join(value).strip() for key, value in buckets.items()}
    if not found:
        return "", "", body.strip()
    if not parts["steps"]:
        raise SkillError("invalid_body", "Skill body must include execution steps",
                         field="body", reason="missing_steps")
    return parts["applicability"], parts["parameters"], parts["steps"]


def _render(name, summary, body):
    applicability, parameters, steps = _split_body(body)
    app = applicability or _APPLICABILITY_DEFAULT
    params = parameters or _PARAMETERS_DEFAULT
    return (
        "# " + name + "\n\n"
        "简介：" + summary + "\n\n"
        "## 适用条件\n" + app + "\n\n"
        "## 参数说明\n" + params + "\n\n"
        "## 执行步骤\n" + steps + "\n"
    )


def _parse(text, skill_id, path, modified):
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or not lines[0].startswith("# "):
        raise ValueError("missing_name")
    name = lines[0][2:].strip()
    summary = None
    sections = {"applicability": None, "parameters": None, "steps": None}
    current = None
    buffers = {"applicability": [], "parameters": [], "steps": []}
    for line in lines[1:]:
        if summary is None and line.startswith("简介："):
            summary = line[3:].strip()
            continue
        match = _HEADING.match(line)
        if match and line.lstrip().startswith("## "):
            title = match.group(1).strip()
            target = None
            if "适用条件" in title:
                target = "applicability"
            elif "参数说明" in title:
                target = "parameters"
            elif "执行步骤" in title:
                target = "steps"
            if target is not None:
                if sections[target] is not None:
                    raise ValueError("duplicate_section")
                sections[target] = True
                current = target
                continue
        if current is not None:
            buffers[current].append(line)
    if not name:
        raise ValueError("missing_name")
    if summary is None:
        raise ValueError("missing_summary")
    if sections["steps"] is None:
        raise ValueError("missing_steps")
    applicability = "\n".join(buffers["applicability"]).strip()
    parameters = "\n".join(buffers["parameters"]).strip()
    steps = "\n".join(buffers["steps"]).strip()
    if not summary or not steps:
        raise ValueError("empty_field")
    if len(name) > NAME_MAX or len(summary) > SUMMARY_MAX or len(steps) > BODY_MAX:
        raise ValueError("too_long")
    if name.casefold() in _RESERVED:
        raise ValueError("reserved_name")
    if applicability and applicability != _APPLICABILITY_DEFAULT:
        explicit_app = True
    else:
        explicit_app = False
    if parameters and parameters != _PARAMETERS_DEFAULT:
        explicit_params = True
    else:
        explicit_params = False
    if explicit_app or explicit_params:
        parts = []
        if explicit_app:
            parts.append("## 适用条件\n" + applicability)
        if explicit_params:
            parts.append("## 参数说明\n" + parameters)
        parts.append("## 执行步骤\n" + steps)
        body = "\n\n".join(parts)
    else:
        body = steps
    if len(body) > BODY_MAX:
        raise ValueError("too_long")
    return Skill(id=skill_id, name=name, summary=summary, body=body,
                 path=str(path), modified=modified)


def _write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".SKILL.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class SkillStore:
    """User-level Skill folder store; one stable internal ID per Skill."""

    def __init__(self, root=None, *, storage=None):
        self.root = Path(root) if root is not None else default_root(storage=storage)
        managed = root is None and not os.environ.get("BANDSCOPE_AGENT_HOME", "").strip()
        self._check_data = getattr(storage, "check_data", None) if managed else None

    def _check_write_location(self):
        if self._check_data:
            try:
                self._check_data()
            except (OSError, ValueError) as exc:
                raise SkillError("write_failed", "Skill 所在的用户数据目录不可用，请重新定位。") from exc

    def _skill_dir(self, skill_id):
        if not isinstance(skill_id, str) or not _SKILL_ID.fullmatch(skill_id):
            raise SkillError("invalid_id", "Invalid Skill id", id=skill_id)
        return self.root / skill_id

    def _load_dir(self, directory):
        if not _SKILL_ID.fullmatch(directory.name):
            raise ValueError("invalid_id")
        path = directory / _SKILL_FILE
        stat = path.stat()
        if stat.st_size > FILE_MAX:
            raise ValueError("too_large")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        return _parse(text, directory.name, path, stat.st_mtime)

    def _find_by_name(self, name):
        wanted = name.casefold()
        for skill in self.list():
            if skill.name.casefold() == wanted:
                return skill
        return None

    def list(self):
        """Every readable user Skill, ordered by name."""
        skills = []
        if not self.root.is_dir():
            return skills
        for directory in self.root.iterdir():
            if not directory.is_dir() or not _SKILL_ID.fullmatch(directory.name):
                continue
            if not (directory / _SKILL_FILE).is_file():
                continue
            try:
                skills.append(self._load_dir(directory))
            except (OSError, ValueError, UnicodeError):
                continue
        return sorted(skills, key=lambda skill: (skill.name.casefold(), skill.id))

    def get(self, skill_id):
        if not isinstance(skill_id, str) or not _SKILL_ID.fullmatch(skill_id):
            return None
        directory = self.root / skill_id
        if not (directory / _SKILL_FILE).is_file():
            return None
        try:
            return self._load_dir(directory)
        except (OSError, ValueError, UnicodeError):
            return None

    def damaged(self):
        """Malformed entries, reported separately; their original files stay untouched."""
        broken = []
        if not self.root.is_dir():
            return broken
        for directory in sorted(self.root.iterdir(), key=lambda item: item.name):
            if not directory.is_dir():
                continue
            path = directory / _SKILL_FILE
            has_file = path.is_file()
            looks_like_skill = bool(_SKILL_ID.fullmatch(directory.name)) or has_file
            if not looks_like_skill:
                continue
            error = ""
            if not has_file:
                error = "missing_file"
            else:
                try:
                    self._load_dir(directory)
                    continue
                except SkillError as exc:
                    error = exc.code
                except (OSError, ValueError, UnicodeError) as exc:
                    error = str(exc) or "invalid"
            broken.append({"id": directory.name,
                           "path": str(path if has_file else directory),
                           "error": error})
        return broken

    def save(self, name, summary, body, skill_id=None, replace=False):
        self._check_write_location()
        name = _valid_name(name)
        summary = _one_line(summary, "summary", SUMMARY_MAX)
        if not isinstance(body, str) or not body.strip():
            raise SkillError("invalid_body", "Skill body must not be empty", field="body")
        body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(body) > BODY_MAX:
            raise SkillError("invalid_body", "Skill body is too long (max %d)" % BODY_MAX,
                             field="body", max_length=BODY_MAX)
        _valid_content(name, "name")
        _valid_content(summary, "summary")
        _valid_content(body, "body")
        existing_by_name = self._find_by_name(name)
        if skill_id is not None:
            directory = self._skill_dir(skill_id)
            if existing_by_name is not None and existing_by_name.id != skill_id:
                raise SkillError("name_conflict", "Another Skill already uses this name",
                                 existing=existing_by_name.to_dict(include_body=False))
            if directory.exists():
                target = self.get(skill_id)
                if target is None:
                    raise SkillError("damaged", "The existing Skill entry is damaged",
                                     id=skill_id)
                created_new = False
            else:
                created_new = True
        else:
            if existing_by_name is not None:
                if not replace:
                    raise SkillError("name_conflict", "Another Skill already uses this name",
                                     existing=existing_by_name.to_dict(include_body=False))
                skill_id = existing_by_name.id
                directory = self.root / skill_id
                created_new = False
            else:
                skill_id = uuid.uuid4().hex
                directory = self.root / skill_id
                created_new = True
        text = _render(name, summary, body)
        if len(text.encode("utf-8")) > FILE_MAX:
            raise SkillError("invalid_body", "Skill file is too large", field="body",
                             max_length=FILE_MAX)
        try:
            _write_atomic(directory / _SKILL_FILE, text)
        except OSError as exc:
            if created_new:
                try:
                    directory.rmdir()
                except OSError:
                    pass
            raise SkillError("write_failed", "Could not save Skill", reason=str(exc)) from exc
        loaded = self.get(skill_id)
        if loaded is None:
            raise SkillError("write_failed", "Saved Skill could not be read back", id=skill_id)
        return loaded

    def rename(self, skill_id, name):
        self._check_write_location()
        directory = self._skill_dir(skill_id)
        skill = self.get(skill_id)
        if skill is None:
            raise SkillError("not_found", "Skill not found", id=skill_id)
        name = _valid_name(name)
        _valid_content(name, "name")
        existing = self._find_by_name(name)
        if existing is not None and existing.id != skill_id:
            raise SkillError("name_conflict", "Another Skill already uses this name",
                             existing=existing.to_dict(include_body=False))
        if name == skill.name:
            return skill
        text = _render(name, skill.summary, skill.body)
        if len(text.encode("utf-8")) > FILE_MAX:
            raise SkillError("invalid_body", "Skill file is too large", field="name")
        try:
            _write_atomic(directory / _SKILL_FILE, text)
        except OSError as exc:
            raise SkillError("write_failed", "Could not rename Skill", reason=str(exc)) from exc
        renamed = self.get(skill_id)
        if renamed is None:
            raise SkillError("write_failed", "Renamed Skill could not be read back", id=skill_id)
        return renamed

    def delete(self, skill_id):
        self._check_write_location()
        directory = self._skill_dir(skill_id)
        if not directory.is_dir():
            return False
        shutil.rmtree(directory)
        return True
