"""按页保存的框选条目与活动编号。

纯数据对象：不导入 Qt，也不持有渲染面，调用方凭 ``page_id`` 就能读写某一页的
框选。同一主窗口里打开的各数据源共用一个实例，页面 ID 全局唯一，因此切页、切源
都不需要搬运数据；删页或关闭所属源时按页清理即可。
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class SelectionBoxEntry:
    """一个框选盒框：页内编号、自定义名称（空串表示未改名）与几何。"""

    selection_id: int
    name: str
    selection: Any
    instance_uid: int = field(default=0, compare=False)

    @property
    def label(self) -> str:
        """画布标号与弹窗标题用：自定义名称优先，未改名时是 Z{编号}。"""
        return self.name or f"Z{self.selection_id}"


class PageSelections:
    """页级框选记录：每页独立的编号池、条目与活动编号。

    ``page_id`` 为 ``None`` 表示"当前没有页面"：读出空集合与空活动编号，写入一律
    拒绝。条目按创建顺序保存；删除后空出的编号由下一次新建复填（页内最小的空闲
    正整数）。
    """

    def __init__(self) -> None:
        self._entries: Dict[Any, Dict[int, SelectionBoxEntry]] = {}
        self._active_ids: Dict[Any, int] = {}
        self._sequence = 0
        self._last_addition = {}

    def copy_page(self, source, destination):
        """复制到新页面，保留中间有空缺的编号和当前活动框。"""
        if destination is None or destination in self._entries:
            raise ValueError("Expected a new page")
        if self._entries.get(source):
            self._entries[destination] = deepcopy(self._entries[source])
            if source in self._active_ids:
                self._active_ids[destination] = self._active_ids[source]
            self._sequence += 1
            self._last_addition[destination] = self._sequence

    def creation_revision(self, page_id) -> int:
        """Distinguish a redrawn box even if its number and bounds were reused."""
        return self._last_addition.get(page_id, 0)

    # ------------------------------------------------------------------ 读取
    def page_ids(self) -> Tuple[Any, ...]:
        """当前登记着框选的页面 ID。"""
        return tuple(self._entries)

    def entries_for_page(self, page_id) -> Tuple[SelectionBoxEntry, ...]:
        """这一页的全部盒框，按创建顺序；空页读出空元组。"""
        if page_id is None:
            return ()
        return tuple(self._entries.get(page_id, {}).values())

    def selections_for_page(self, page_id) -> Tuple[Tuple[int, Any], ...]:
        """``(页内编号, 几何)`` 对：与控制器的读取口径一致，下游消费方直接用。"""
        return tuple(
            (entry.selection_id, entry.selection) for entry in self.entries_for_page(page_id)
        )

    def entry(self, page_id, selection_id) -> Optional[SelectionBoxEntry]:
        """这一页的某个盒框；页面或编号不存在时是 ``None``。"""
        if page_id is None or selection_id is None:
            return None
        return self._entries.get(page_id, {}).get(selection_id)

    def active_id(self, page_id) -> Optional[int]:
        """这一页的活动编号；空页（编号不在条目里）时是 ``None``。"""
        if page_id is None:
            return None
        selection_id = self._active_ids.get(page_id)
        return selection_id if selection_id in self._entries.get(page_id, {}) else None

    # ------------------------------------------------------------------ 写入
    def next_id(self, page_id) -> int:
        """这一页编号池里最小的空闲正整数：删除后空出的编号由下一次新建复填。"""
        used = self._entries.get(page_id, {}) if page_id is not None else {}
        selection_id = 1
        while selection_id in used:
            selection_id += 1
        return selection_id

    def add(self, page_id, selection, *, name="") -> Optional[int]:
        """新增一个盒框并设为活动框；返回页内编号（没有页面时返回 ``None``）。"""
        if page_id is None:
            return None
        entries = self._entries.setdefault(page_id, {})
        selection_id = self.next_id(page_id)
        self._sequence += 1
        entries[selection_id] = SelectionBoxEntry(
            selection_id, str(name or "").strip(), selection, instance_uid=self._sequence
        )
        self._last_addition[page_id] = self._sequence
        self._active_ids[page_id] = selection_id
        return selection_id

    @contextmanager
    def add_batch(self, page_id, selections, *, names=None):
        """Stage entries off-page, publish once, and undo only our entries on UI failure."""
        if page_id is None or not selections:
            raise ValueError("Expected a page and at least one selection")
        selections_list = list(selections)
        if names is not None and len(names) != len(selections_list):
            raise ValueError("Names length must match selections length")
        previous = self.active_id(page_id)
        staged = PageSelections()
        staged._sequence = self._sequence
        staged._entries[page_id] = dict(self._entries.get(page_id, {}))
        if names is None:
            ids = [staged.add(page_id, box) for box in selections_list]
        else:
            ids = [staged.add(page_id, box, name=box_name) for box, box_name in zip(selections_list, names)]
        added = [staged.entry(page_id, i) for i in ids]
        self._entries[page_id] = staged._entries[page_id]
        self._active_ids[page_id] = ids[-1]
        self._sequence = staged._sequence + 1
        self._last_addition[page_id] = self._sequence
        try:
            yield ids
            if any(self.entry(page_id, e.selection_id) is not e for e in added):
                raise ValueError("框选在提交过程中已变化。")
        except Exception:
            restore = self.active_id(page_id) == ids[-1] and self.entry(page_id, ids[-1]) is added[-1]
            for entry in added:
                if self.entry(page_id, entry.selection_id) is entry:
                    self.remove(page_id, entry.selection_id)
            if restore and self.entry(page_id, previous) is not None:
                self._active_ids[page_id] = previous
            raise

    def restore_entries(self, page_id, entries, active_id=None) -> None:
        """按原编号重建一页的盒框、名称与活动编号（恢复快照用，不重排编号）。

        `entries` 接受 `(编号, 名称, 选区)` 三元组（或四元组/SelectionBoxEntry）；
        重建会替换该页现有条目，活动编号不在新条目中时清空活动编号。
        """
        if page_id is None:
            return
        rebuilt: Dict[int, SelectionBoxEntry] = {}
        for item in entries or ():
            if isinstance(item, SelectionBoxEntry):
                selection_id = int(item.selection_id)
                name = str(item.name or "").strip()
                selection = item.selection
            else:
                values = tuple(item)
                if len(values) == 4:
                    selection_id, name, selection, _uid = values
                elif len(values) == 3:
                    selection_id, name, selection = values
                else:
                    raise ValueError("恢复盒框条目需要 (编号, 名称, 选区) 或四元组。")
                selection_id = int(selection_id)
                name = str(name or "").strip()
            self._sequence += 1
            rebuilt[selection_id] = SelectionBoxEntry(
                selection_id, name, selection, instance_uid=self._sequence
            )
        # 先解析活动编号再落盘：解析失败时按「无活动编号」处理，不留只换条目没设活动的半更新状态。
        try:
            target_active = int(active_id) if active_id is not None else None
        except (TypeError, ValueError):
            target_active = None
        if not rebuilt:
            self.clear_page(page_id)
            return
        self._entries[page_id] = rebuilt
        if target_active is not None and target_active in rebuilt:
            self._active_ids[page_id] = target_active
        else:
            self._active_ids.pop(page_id, None)
        self._last_addition[page_id] = self._sequence

    def replace_selection(self, page_id, selection_id, selection) -> bool:
        """替换某个盒框的几何；页面或编号不存在时返回 ``False``。"""
        entry = self.entry(page_id, selection_id)
        if entry is None:
            return False
        self._entries[page_id][selection_id] = replace(entry, selection=selection)
        return True

    def rename(self, page_id, selection_id, name) -> bool:
        """改区域名称；空串表示恢复默认的 Z{编号}。

        名称没变或盒框不存在时返回 ``False``（与界面上的"没有变化"一致）。
        """
        entry = self.entry(page_id, selection_id)
        if entry is None:
            return False
        name = str(name).strip()
        if entry.name == name:
            return False
        self._entries[page_id][selection_id] = replace(entry, name=name)
        return True

    def set_active(self, page_id, selection_id) -> bool:
        """把某个盒框设为活动框；``None`` 取消活动编号，编号不存在时返回 ``False``。"""
        if page_id is None:
            return False
        if selection_id is None:
            self._active_ids.pop(page_id, None)
            return True
        if self.entry(page_id, selection_id) is None:
            return False
        self._active_ids[page_id] = selection_id
        return True

    def remove(self, page_id, selection_id) -> bool:
        """删除一个盒框；删掉的若是活动框，就近接替（先后面、没有再前面）。"""
        entries = self._entries.get(page_id, {}) if page_id is not None else {}
        if selection_id not in entries:
            return False
        selection_ids = list(entries)
        removed_index = selection_ids.index(selection_id)
        was_active = selection_id == self.active_id(page_id)
        del entries[selection_id]
        if was_active:
            next_id = None
            if removed_index < len(selection_ids) - 1:
                next_id = selection_ids[removed_index + 1]
            elif removed_index:
                next_id = selection_ids[removed_index - 1]
            if next_id is None:
                self._active_ids.pop(page_id, None)
            else:
                self._active_ids[page_id] = next_id
        if not entries:
            self._entries.pop(page_id, None)
        return True

    def clear_page(self, page_id) -> None:
        """清掉一页的全部盒框与活动编号；其它页原样保留。"""
        if page_id is None:
            return
        self._entries.pop(page_id, None)
        self._active_ids.pop(page_id, None)
        self._last_addition.pop(page_id, None)

    def clear(self) -> None:
        """清掉全部页面的盒框与活动编号。"""
        self._entries.clear()
        self._active_ids.clear()
        self._last_addition.clear()
