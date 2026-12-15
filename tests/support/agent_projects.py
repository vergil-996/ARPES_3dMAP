# -*- coding: utf-8 -*-
"""ProjectHost 测试替身：无 Qt 的假插件会话/管理器、合成插件工程与自测执行替身。

只使用临时目录与合成数据；不依赖本机已安装插件、用户登记表、实验文件或网络。
真实 PluginSession 测试复用与 tests/integration/test_plugin_trial.py 相同的窗口桩。
"""
from __future__ import annotations

import json
import os
import runpy
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions.api import PluginRecord
from bandscope.extensions.projects import ProjectStore


@contextmanager
def project_root_env(root):
    """临时覆盖用户级插件制作根目录；退出时恢复。"""
    previous = os.environ.get("BANDSCOPE_PROJECT_ROOT")
    os.environ["BANDSCOPE_PROJECT_ROOT"] = str(root)
    try:
        yield Path(root)
    finally:
        if previous is None:
            os.environ.pop("BANDSCOPE_PROJECT_ROOT", None)
        else:
            os.environ["BANDSCOPE_PROJECT_ROOT"] = previous


class FakeManager:
    """最小插件管理器：内存记录，不写登记表。"""

    def __init__(self, root, *, app_version=APP_VERSION):
        self.root = Path(root)
        self.app_version = str(app_version)
        self.records = {}
        self.registry_error = ""
        self.notes = []

    def record(self, plugin_id):
        return self.records.get(str(plugin_id))

    def plugins(self):
        return list(self.records.values())

    def ready_plugins(self):
        return [record for record in self.records.values() if getattr(record, "ready", False)]

    def mark_not_running(self, plugin_id, reason=""):
        record = self.records.get(str(plugin_id))
        if record is not None:
            record.running = False
            record.instance = None
            record.load_error = str(reason or "")


class FakeSession:
    """无 Qt 的插件会话替身：真实实例替换语义 + 可配置的已加载动作门面。"""

    def __init__(self, manager):
        self.manager = manager
        self.replacements = []
        self.unloaded = []
        self.released = []
        self.actions = []
        self.describe_map = {}
        self.describe_calls = []
        self.run_calls = []
        self.run_result = None
        self.list_calls = 0

    # -- 生命周期 --------------------------------------------------------
    def plugin_lifecycle(self, plugin_id):
        record = self.manager.record(plugin_id)
        if record is not None and getattr(record, "ready", False):
            return ("running", "")
        return ("not_running", "")

    def poll_replacements(self):
        return None

    def replace_instance(self, plugin_id, candidate, *, timeout_ms=2000, **kwargs):
        self.replacements.append(str(plugin_id))
        record = self.manager.records.get(str(plugin_id))
        manifest = getattr(candidate, "manifest", None)
        version = str(getattr(manifest, "version", "") or "")
        old_instance = record.instance if record is not None else None
        try:
            candidate.create_panel(None)
        except Exception as exc:
            if old_instance is not None:
                try:
                    old_instance.release()
                except Exception:
                    pass
                self.released.append(str(plugin_id))
            if record is not None:
                record.instance = None
                record.running = False
            return SimpleNamespace(
                state="failed",
                message=f"面板创建失败：{type(exc).__name__}: {exc}",
            )
        if record is None:
            record = PluginRecord(
                plugin_id=str(plugin_id),
                version=version,
                manifest=manifest,
                origin="sandbox",
                instance=candidate,
                running=True,
                running_version=version,
            )
            self.manager.records[str(plugin_id)] = record
        else:
            record.instance = candidate
            record.manifest = manifest
            record.version = version
            record.running_version = version
            record.running = True
            record.load_error = ""
        if old_instance is not None and old_instance is not candidate:
            try:
                old_instance.release()
            except Exception:
                pass
            self.released.append(str(plugin_id))
        return SimpleNamespace(state="completed", message="")

    def unload_plugin(self, plugin_id, *, timeout_ms=2000, **kwargs):
        self.unloaded.append(str(plugin_id))
        record = self.manager.records.pop(str(plugin_id), None)
        if record is not None and record.instance is not None:
            try:
                record.instance.release()
            except Exception:
                pass
            self.released.append(str(plugin_id))
        return SimpleNamespace(state="completed", message="")

    # -- 已加载插件动作门面（与 PluginSession 同名同形） ------------------
    def list_actions(self):
        self.list_calls += 1
        return list(self.actions)

    def describe_action(self, action_id):
        self.describe_calls.append(action_id)
        if action_id in self.describe_map:
            return self.describe_map[action_id]
        return {
            "ok": False,
            "code": "unknown_action",
            "message": "动作不存在。",
            "details": {"action_id": action_id},
            "action_id": action_id,
        }

    def run_action(self, action_id, source_id="", page_id="", params=None, *,
                   trial=False, request_id="", **kwargs):
        self.run_calls.append({
            "action_id": action_id,
            "source_id": source_id,
            "page_id": page_id,
            "params": dict(params or {}),
            "trial": bool(trial),
            "request_id": request_id,
            "kwargs": dict(kwargs),
        })
        if self.run_result is not None:
            return self.run_result
        return {
            "ok": True,
            "status": "succeeded",
            "code": "",
            "action_id": action_id,
            "request_id": request_id,
            "trial": bool(trial),
            "binding": {"source_id": source_id, "page_id": page_id},
            "validation": {"ok": True},
            "result": {"kind": "curve", "registered": True, "page_id": "page_new"},
            "message": "",
        }


def simple_entry(*, fail: bool = False, marker: str = "one") -> str:
    body = "raise RuntimeError('panel boom')" if fail else "return None"
    return (
        "from bandscope.extensions.api import Plugin as Base\n"
        "\n"
        f"MARKER = {marker!r}\n"
        "\n"
        "\n"
        "class Plugin(Base):\n"
        "    def create_panel(self, host):\n"
        f"        {body}\n"
    )


def selftest_files(*, expected_y=(2.0, 4.0), entry=None) -> dict:
    """合成插件工程的三件套：入口、tests/selftest.py 与 tests/selftest.json。"""
    files = {
        "entry.py": simple_entry(),
        "tests/selftest.py": (
            "import numpy as np\n"
            "\n"
            "\n"
            "def run(inputs, params):\n"
            "    data = np.asarray(inputs['data'], dtype=np.float64)\n"
            "    y = np.asarray(inputs['y'], dtype=np.float64)\n"
            "    mask = (y >= params['low']) & (y <= params['high'])\n"
            "    return {\n"
            "        'x': np.asarray(inputs['x'], dtype=np.float64),\n"
            "        'y': np.nansum(data[:, mask], axis=1),\n"
            "    }\n"
        ),
        "tests/selftest.json": json.dumps({
            "schema": 1,
            "entry": "tests/selftest.py",
            "function": "run",
            "timeout": 10,
            "tests": [
                {
                    "name": "integrate_window",
                    "inputs": {
                        "x": [0.0, 1.0],
                        "y": [0.0, 1.0],
                        "data": [[1.0, 2.0], [3.0, 4.0]],
                    },
                    "params": {"low": 0.5, "high": 1.0},
                    "expected": {"x": [0.0, 1.0], "y": list(expected_y)},
                }
            ],
        }),
    }
    if entry is not None:
        files["tests/selftest.py"] = entry
    return files


class FakeProjectRunner:
    """自测受限运行器的替身：在测试侧执行工程自测并写 result.npz。"""

    def __init__(self, handler=None):
        self.handler = handler
        self.calls = []
        self.closed = False
        self._temp_root = Path(tempfile.mkdtemp(prefix="fake-project-runner-"))

    @contextmanager
    def workdir(self):
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._temp_root))
        try:
            yield work
        finally:
            shutil.rmtree(str(work), ignore_errors=True)

    def start(self, work, seconds):
        self.calls.append({"work": Path(work), "seconds": float(seconds)})
        return len(self.calls) - 1

    def wait(self, handle):
        call = self.calls[handle]
        work = Path(call["work"])
        request = json.loads((work / "request.json").read_text(encoding="utf-8"))
        if self.handler is not None:
            outcome = self.handler(work, request)
            if outcome is not None:
                return outcome
        with np.load(str(work / "input.npz"), allow_pickle=False) as archive:
            inputs = {name: np.array(archive[name], dtype=np.float64)
                      for name in archive.files}
        project = work / "project"
        sys.path.insert(0, str(project))
        try:
            namespace = runpy.run_path(str(project / request["entry"]))
            function = namespace.get(request["function"])
            if not callable(function):
                (work / "contract.json").write_text(
                    json.dumps({"reason": "missing_entry"}), encoding="utf-8"
                )
                return {"state": "exited", "exit_code": 32}
            returned = function(inputs, request["params"])
            if not isinstance(returned, dict):
                (work / "contract.json").write_text(
                    json.dumps({"reason": "missing_field"}), encoding="utf-8"
                )
                return {"state": "exited", "exit_code": 32}
            fields = {}
            for name in request["fields"]:
                if name not in returned:
                    (work / "contract.json").write_text(
                        json.dumps({"reason": "missing_field", "field": name}),
                        encoding="utf-8",
                    )
                    return {"state": "exited", "exit_code": 32}
                fields[name] = np.asarray(returned[name], dtype=np.float64)
        except BaseException as exc:
            (work / "error.json").write_text(
                json.dumps({"type": type(exc).__name__, "message": str(exc)}),
                encoding="utf-8",
            )
            return {"state": "exited", "exit_code": 1}
        finally:
            try:
                sys.path.remove(str(project))
            except ValueError:
                pass
        meta = np.array(json.dumps({"units": {}}))
        np.savez(str(work / "result.npz"), __meta__=meta, **fields)
        return {"state": "exited", "exit_code": 0}

    def close(self):
        self.closed = True
        shutil.rmtree(str(self._temp_root), ignore_errors=True)


class _PageStub:
    def __init__(self):
        self.mounted = {}
        self.removed = []
        self.visible = {}

    def mount_extension_card(self, plugin_id, title, panel):
        self.mounted[plugin_id] = (title, panel)
        return plugin_id

    def remove_extension_card(self, plugin_id):
        self.removed.append(plugin_id)
        self.mounted.pop(plugin_id, None)

    def set_extension_card_visible(self, plugin_id, visible, *, animate=True):
        self.visible[plugin_id] = bool(visible)


class _SettingsStub:
    def __init__(self):
        self._values = {}

    def value(self, key, default="", type=None):
        return self._values.get(key, default)

    def setValue(self, key, value):
        self._values[key] = value


def real_window_stubs():
    """与 test_plugin_trial 相同的最小窗口桩，供真实 PluginSession 使用。"""
    page = _PageStub()
    window = SimpleNamespace(
        page_render=page,
        request_refresh=lambda *args, **kwargs: None,
        toast_manager=None,
        settings=_SettingsStub(),
    )
    return window, page


def make_store(projects_root, extensions_root):
    return ProjectStore(
        root=Path(projects_root),
        extension_root=Path(extensions_root),
        app_version=APP_VERSION,
    )
