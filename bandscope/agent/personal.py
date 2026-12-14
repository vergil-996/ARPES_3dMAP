"""Local personal plugin library: immutable revisions of flows and algorithm declarations.

Separate from the installed plugin store. Nothing here is loaded at startup, nothing
here executes code, and a revision stays alive while the manifest lists it — a flow's
binding is what keeps an algorithm revision from being removed. The manifest is the
only thing read after a restart: it carries no data, no credentials and no grants.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from bandscope.app_metadata import APP_NAME

SCHEMA = 1
KINDS = ("flow", "algorithm")
DRAFT = "draft"
USABLE = "usable"
MAX_PAYLOAD = 256 * 1024

_ID = re.compile(r"[a-z][a-z0-9_-]{1,47}")
_ACTION = re.compile(r"library:([a-z][a-z0-9_-]{1,47})(?:@([1-9][0-9]{0,5}))?")


class LibraryError(ValueError):
    """A refused library operation; the code is stable, the details are JSON-safe."""

    def __init__(self, code, **details):
        self.code = code
        self.details = details
        super().__init__(code)


def library_root() -> Path:
    """User-level personal library root; tests and portable setups may override it."""
    override = os.environ.get("BANDSCOPE_PERSONAL_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "personal"


def canonical(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"),
                      allow_nan=False).encode()


def digest_of(payload) -> str:
    return hashlib.sha256(canonical(payload)).hexdigest()


def parse_action(reference):
    """library:<id>[@<version>] -> (plugin_id, version | None); None for other actions."""
    match = _ACTION.fullmatch(str(reference or ""))
    return (match.group(1), int(match.group(2)) if match.group(2) else None) if match else None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Revision:
    version: int
    digest: str
    state: str
    created: str
    record: dict = field(default_factory=dict)
    enabled: bool = True

    def as_dict(self) -> dict:
        return {"version": self.version, "digest": self.digest, "state": self.state,
                "created": self.created, "record": self.record, "enabled": self.enabled}


@dataclass(frozen=True)
class Entry:
    plugin_id: str
    kind: str
    name: str
    description: str
    enabled: bool
    default_version: int | None
    revisions: tuple = ()

    def as_dict(self) -> dict:
        return {"plugin_id": self.plugin_id, "kind": self.kind, "name": self.name,
                "description": self.description, "enabled": self.enabled,
                "default_version": self.default_version,
                "revisions": [revision.as_dict() for revision in self.revisions]}


def _revision(raw) -> Revision:
    return Revision(int(raw["version"]), str(raw["digest"]), str(raw.get("state", DRAFT)),
                    str(raw.get("created", "")), dict(raw.get("record") or {}),
                    bool(raw.get("enabled", True)))


def _entry(plugin_id, raw) -> Entry:
    default = raw.get("default_version")
    return Entry(str(plugin_id), str(raw.get("kind", "")), str(raw.get("name", plugin_id)),
                 str(raw.get("description", "")), bool(raw.get("enabled", True)),
                 None if default is None else int(default),
                 tuple(_revision(item) for item in raw.get("revisions") or ()))


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class PersonalLibrary:
    """Immutable revisions on disk, one manifest, content addressed by digest."""

    def __init__(self, root=None):
        self.root = Path(root) if root is not None else library_root()
        self.manifest_path = self.root / "library.json"
        self.revisions_dir = self.root / "revisions"

    # ------------------------------------------------------------------ reading

    def _manifest(self) -> dict:
        if not self.manifest_path.is_file():
            return {"schema": SCHEMA, "entries": {}}
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LibraryError("library_unreadable") from exc
        if (not isinstance(data, dict) or data.get("schema") != SCHEMA
                or not isinstance(data.get("entries"), dict)):
            raise LibraryError("library_unreadable")
        return data

    def _payload_path(self, plugin_id, revision) -> Path:
        return self.revisions_dir / plugin_id / f"{revision['version']}-{revision['digest']}.json"

    def entries(self) -> tuple:
        manifest = self._manifest()
        return tuple(_entry(plugin_id, raw) for plugin_id, raw in sorted(manifest["entries"].items()))

    def entry(self, plugin_id) -> Entry | None:
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        return None if raw is None else _entry(plugin_id, raw)

    def revision(self, plugin_id, version) -> Revision | None:
        entry = self.entry(plugin_id)
        if entry is None:
            return None
        return next((item for item in entry.revisions if item.version == int(version)), None)

    def payload(self, plugin_id, version) -> dict:
        """The stored declaration, re-checked against the digest the manifest recorded."""
        revision = self.revision(plugin_id, version)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=int(version))
        path = self._payload_path(str(plugin_id), revision.as_dict())
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LibraryError("revision_unreadable", plugin_id=str(plugin_id), version=int(version)) from exc
        if digest_of(data) != revision.digest:
            raise LibraryError("content_mismatch", plugin_id=str(plugin_id), version=int(version))
        return data

    def default(self, plugin_id):
        entry = self.entry(plugin_id)
        if entry is None or entry.default_version is None:
            return None
        return self.revision(plugin_id, entry.default_version)

    def actions(self) -> tuple:
        """Callable actions: enabled entries whose default revision is usable."""
        found = []
        for entry in self.entries():
            revision = self.default(entry.plugin_id)
            if (not entry.enabled or revision is None or revision.state != USABLE
                    or not revision.enabled):
                continue
            try:
                payload = self.payload(entry.plugin_id, revision.version)
            except LibraryError:
                continue
            found.append({
                "action_id": f"library:{entry.plugin_id}", "plugin_id": entry.plugin_id,
                "version": revision.version, "digest": revision.digest, "kind": entry.kind,
                "name": entry.name, "description": entry.description,
                "parameters": payload.get("parameters", []), "inputs": payload.get("inputs", []),
                "outputs": payload.get("outputs", []), "writes": payload.get("writes", []),
            })
        return tuple(found)

    def describe(self, plugin_id, version=None) -> dict:
        entry = self.entry(plugin_id)
        if entry is None:
            raise LibraryError("entry_missing", plugin_id=str(plugin_id))
        revision = self.default(plugin_id) if version is None else self.revision(plugin_id, version)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id),
                               version=None if version is None else int(version))
        payload = self.payload(plugin_id, revision.version)
        return {**entry.as_dict(), "selected": revision.as_dict(),
                "declaration": {key: payload.get(key) for key in
                                ("parameters", "inputs", "outputs", "writes", "steps", "source") if key in payload},
                "dependencies": [{"plugin_id": item[0], "version": item[1], "digest": item[2]}
                                 for item in self.dependencies(plugin_id, revision.version)]}

    def dependencies(self, plugin_id, version) -> tuple:
        """(plugin_id, version, digest) triples a flow revision binds to."""
        payload = self.payload(plugin_id, version)
        found = []
        for step in payload.get("steps") or ():
            if not isinstance(step, dict):
                continue
            parsed = parse_action(step.get("action"))
            if parsed:
                found.append((parsed[0], parsed[1], str(step.get("digest", ""))))
        return tuple(found)

    def referenced_by(self, plugin_id, version) -> tuple:
        """(flow_id, flow_version) of every flow revision bound to this revision."""
        found = []
        for entry in self.entries():
            if entry.kind != "flow":
                continue
            for revision in entry.revisions:
                try:
                    bound = self.dependencies(entry.plugin_id, revision.version)
                except LibraryError:
                    continue
                if any(item[0] == str(plugin_id) and item[1] == int(version) for item in bound):
                    found.append((entry.plugin_id, revision.version))
        return tuple(found)

    def diff(self, plugin_id, before, after) -> dict:
        """What changed between two revisions, field by field and step by step."""
        left, right = self.payload(plugin_id, before), self.payload(plugin_id, after)
        changes = []
        for key in sorted(set(left) | set(right)):
            if left.get(key) == right.get(key):
                continue
            change = {"field": key, "from": left.get(key), "to": right.get(key)}
            if key == "steps":
                change["detail"] = _step_changes(left.get("steps") or (), right.get("steps") or ())
            elif key == "source":
                change["detail"] = list(difflib.unified_diff(
                    str(left.get("source", "")).splitlines(), str(right.get("source", "")).splitlines(),
                    lineterm="", n=1))[:200]
            changes.append(change)
        return {"plugin_id": str(plugin_id),
                "from": self.revision(plugin_id, before).as_dict(),
                "to": self.revision(plugin_id, after).as_dict(), "changes": changes}

    # ------------------------------------------------------------------ writing

    def _commit(self, manifest) -> None:
        try:
            _write_atomic(self.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=1).encode())
        except OSError as exc:
            raise LibraryError("write_failed") from exc

    def save_draft(self, plugin_id, kind, payload, *, name="", description="", version=None) -> Revision:
        """Store one complete revision as a draft. Same content is stored once."""
        plugin_id = str(plugin_id)
        if not _ID.fullmatch(plugin_id):
            raise LibraryError("invalid_plugin_id")
        if kind not in KINDS:
            raise LibraryError("invalid_kind")
        if not isinstance(payload, dict):
            raise LibraryError("invalid_payload")
        try:
            blob = canonical(payload)
        except (TypeError, ValueError) as exc:
            raise LibraryError("invalid_payload") from exc
        if len(blob) > MAX_PAYLOAD:
            raise LibraryError("payload_too_large")
        digest = hashlib.sha256(blob).hexdigest()
        manifest = self._manifest()
        raw = manifest["entries"].get(plugin_id)
        if raw is not None and raw.get("kind") != kind:
            raise LibraryError("kind_conflict", plugin_id=plugin_id)
        revisions = list(raw.get("revisions") or ()) if raw else []
        for item in revisions:
            if item["digest"] == digest:
                return _revision(item)
        newest = max((int(item["version"]) for item in revisions), default=0)
        if version is None:
            version = newest + 1
        else:
            version = int(version)
            if any(int(item["version"]) == version for item in revisions):
                raise LibraryError("version_conflict", plugin_id=plugin_id, version=version)
            if not 1 <= version <= newest + 1:
                raise LibraryError("invalid_version", plugin_id=plugin_id, version=version)
        revision = {"version": version, "digest": digest, "state": DRAFT, "created": _now(),
                     "record": {}, "enabled": True}
        try:
            _write_atomic(self._payload_path(plugin_id, revision), blob)
        except OSError as exc:
            raise LibraryError("write_failed") from exc
        revisions.append(revision)
        manifest["entries"][plugin_id] = {
            "kind": kind,
            "name": str(name or (raw or {}).get("name") or plugin_id)[:80],
            "description": str(description or (raw or {}).get("description") or "")[:500],
            "enabled": bool((raw or {}).get("enabled", True)),
            "default_version": (raw or {}).get("default_version"),
            "revisions": revisions,
        }
        self._commit(manifest)
        return _revision(revision)

    def mark_usable(self, plugin_id, version, record, *, publish=True) -> Revision:
        """Record a passed host validation; publishing makes it the default revision."""
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        revision = next((item for item in (raw or {}).get("revisions") or ()
                         if int(item["version"]) == int(version)), None)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=int(version))
        revision["state"] = USABLE
        # A revision is content addressed, so a re-check keeps what was recorded about the
        # same content: a stored test outcome is not erased by another static check.
        revision["record"] = {**(revision.get("record") or {}), **dict(record or {})}
        if publish:
            raw["default_version"] = int(version)
        self._commit(manifest)
        return _revision(revision)

    def record_test(self, plugin_id, version, record) -> Revision:
        """Store the outcome of a synthetic test without changing the revision's state."""
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        revision = next((item for item in (raw or {}).get("revisions") or ()
                         if int(item["version"]) == int(version)), None)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=int(version))
        revision["record"] = {**(revision.get("record") or {}), **dict(record or {})}
        self._commit(manifest)
        return _revision(revision)

    def set_enabled(self, plugin_id, enabled) -> None:
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        if raw is None:
            raise LibraryError("entry_missing", plugin_id=str(plugin_id))
        raw["enabled"] = bool(enabled)
        self._commit(manifest)

    def set_default(self, plugin_id, version) -> None:
        """Point the unbound action at a usable revision; rollback is an earlier one."""
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        revision = next((item for item in (raw or {}).get("revisions") or ()
                         if int(item["version"]) == int(version)), None)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=int(version))
        if revision.get("state") != USABLE or not revision.get("enabled", True):
            raise LibraryError("revision_not_usable", plugin_id=str(plugin_id), version=int(version))
        raw["default_version"] = int(version)
        self._commit(manifest)

    def set_revision_enabled(self, plugin_id, version, enabled) -> None:
        """Stop one revision from being used without deleting it; bindings report it as disabled."""
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        revision = next((item for item in (raw or {}).get("revisions") or ()
                         if int(item["version"]) == int(version)), None)
        if revision is None:
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=int(version))
        revision["enabled"] = bool(enabled)
        self._commit(manifest)

    def remove_revision(self, plugin_id, version) -> None:
        """Drop one revision unless a flow binds it, it is the default or the last usable one."""
        manifest = self._manifest()
        raw = manifest["entries"].get(str(plugin_id))
        version = int(version)
        revisions = list((raw or {}).get("revisions") or ())
        if not any(int(item["version"]) == version for item in revisions):
            raise LibraryError("revision_missing", plugin_id=str(plugin_id), version=version)
        bound = self.referenced_by(plugin_id, version)
        if bound:
            raise LibraryError("revision_referenced", plugin_id=str(plugin_id), version=version,
                               flows=[{"plugin_id": item[0], "version": item[1]} for item in bound])
        if raw.get("default_version") == version:
            raise LibraryError("revision_default", plugin_id=str(plugin_id), version=version)
        remaining = [item for item in revisions if int(item["version"]) != version]
        if (not any(item.get("state") == USABLE for item in remaining)
                and any(item.get("state") == USABLE for item in revisions)):
            raise LibraryError("last_usable", plugin_id=str(plugin_id), version=version)
        raw["revisions"] = remaining
        self._commit(manifest)
        self.cleanup()

    def cleanup(self) -> tuple:
        """Delete payload files the manifest no longer lists; listed revisions stay."""
        manifest = self._manifest()
        keep = {self._payload_path(plugin_id, revision).name
                for plugin_id, raw in manifest["entries"].items()
                for revision in raw.get("revisions") or ()}
        removed = []
        if self.revisions_dir.is_dir():
            for path in sorted(self.revisions_dir.glob("*/*.json")):
                if path.name not in keep:
                    try:
                        path.unlink()
                    except OSError:
                        continue
                    removed.append(f"{path.parent.name}/{path.name}")
        return tuple(removed)


def _step_changes(before, after) -> list:
    left = {str(step.get("id")): step for step in before if isinstance(step, dict)}
    right = {str(step.get("id")): step for step in after if isinstance(step, dict)}
    changes = []
    for step_id in sorted(set(left) | set(right)):
        if step_id not in right:
            changes.append({"step": step_id, "change": "removed"})
        elif step_id not in left:
            changes.append({"step": step_id, "change": "added", "action": right[step_id].get("action")})
        elif left[step_id] != right[step_id]:
            changes.append({"step": step_id, "change": "modified",
                            "from": left[step_id].get("action"), "to": right[step_id].get("action"),
                            "args_changed": left[step_id].get("args") != right[step_id].get("args")})
    return changes
