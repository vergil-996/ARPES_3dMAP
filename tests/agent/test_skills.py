import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bandscope.agent.skills import (
    BODY_MAX, BUILTIN_NAMES, NAME_MAX, SUMMARY_MAX, Skill, SkillError, SkillStore,
    default_root,
)
from bandscope.app_metadata import APP_NAME


class SkillStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "skills"
        self.store = SkillStore(self.root)

    def test_save_get_list_and_file_format(self):
        saved = self.store.save(" EDC   背景扣除与积分 ", " 对选区提取 EDC ",
                                "1. 检查能量轴\n2. 提取 EDC")
        self.assertIsInstance(saved, Skill)
        self.assertEqual(saved.name, "EDC 背景扣除与积分")
        self.assertEqual(saved.summary, "对选区提取 EDC")
        self.assertEqual(saved.body, "1. 检查能量轴\n2. 提取 EDC")
        self.assertEqual(Path(saved.path), self.root / saved.id / "SKILL.md")
        text = Path(saved.path).read_text(encoding="utf-8")
        for needle in ("EDC 背景扣除与积分", "对选区提取 EDC", "## 适用条件", "## 参数说明",
                       "## 执行步骤", "1. 检查能量轴", "2. 提取 EDC"):
            self.assertIn(needle, text)
        loaded = self.store.get(saved.id)
        self.assertEqual((loaded.id, loaded.name, loaded.summary, loaded.body),
                         (saved.id, saved.name, saved.summary, saved.body))
        second = self.store.save("Alpha", "第二个", "只做测试")
        self.assertEqual([item.id for item in self.store.list()], [second.id, saved.id])
        self.assertIsNone(self.store.get("bad-id"))
        self.assertIsNone(self.store.get("f" * 32))

    def test_sectioned_body_round_trips(self):
        body = "## 适用条件\n适用于二维选区\n\n## 参数说明\nenergy_unit: eV\n\n## 执行步骤\n1. 检查\n2. 执行"
        saved = self.store.save("带章节", "简介", body)
        self.assertEqual(self.store.get(saved.id).body, body)
        text = Path(saved.path).read_text(encoding="utf-8")
        self.assertIn("适用于二维选区", text)
        self.assertIn("energy_unit: eV", text)

    def test_content_validation(self):
        bad_calls = [
            ("", "简介", "正文"), ("名称", "", "正文"), ("名称", "简介", "   "),
            ("x" * (NAME_MAX + 1), "简介", "正文"),
            ("名称", "y" * (SUMMARY_MAX + 1), "正文"),
            ("名称", "简介", "z" * (BODY_MAX + 1)),
            (3, "简介", "正文"),
        ]
        for args in bad_calls:
            with self.subTest(args=str(args)[:30]):
                with self.assertRaises(SkillError):
                    self.store.save(*args)
        with self.assertRaises(SkillError) as missing_sections:
            self.store.save("只有适用", "简介", "## 适用条件\n某某")
        self.assertEqual(missing_sections.exception.code, "invalid_body")
        self.assertEqual(self.store.list(), [])

    def test_reserved_builtin_names(self):
        self.assertEqual(set(BUILTIN_NAMES), {"计划模式", "目标模式"})
        for name in ("计划模式", "目标模式", "  计划模式  "):
            with self.subTest(name=name):
                with self.assertRaises(SkillError) as caught:
                    self.store.save(name, "简介", "正文")
                self.assertEqual(caught.exception.code, "reserved_name")
        self.assertEqual(self.store.list(), [])

    def test_forbidden_content_is_not_saved(self):
        samples = [
            ("body", "见 C:\\Users\\tester\\data\\a.py"),
            ("body", "见 \\\\server\\share\\a.txt"),
            ("body", "保存到 /home/tester/data"),
            ("body", "密钥 sk-abcdefghijklmnopqrstuvwx"),
            ("body", "Bearer abcdefghijklmnopqrstuvwxyz"),
            ("body", "api_key=ABCDEFGHIJKLMNOP"),
            ("body", "https://user:pass@example.com/x"),
            ("body", "source_id: src_123456"),
            ("body", "page_id = p-abcdef"),
            ("body", "旧标识 " + "a" * 32),
            ("body", "data:image/png;base64,AAAA"),
            ("body", "A" * 600),
            ("body", ",".join(str(i) for i in range(40))),
            ("name", "C:\\work\\skill.py"),
            ("summary", "token: abcdefgh"),
        ]
        for field, value in samples:
            with self.subTest(field=field, value=value[:24]):
                if field == "body":
                    args = ("安全", "简介", value)
                elif field == "name":
                    args = (value, "简介", "正文")
                else:
                    args = ("安全", value, "正文")
                with self.assertRaises(SkillError) as caught:
                    self.store.save(*args)
                self.assertEqual(caught.exception.code, "invalid_content")
        self.assertEqual(self.store.list(), [])
        # Normal prose with slashes and units is accepted.
        ok = self.store.save("单位示例", "eV/Å 与 k/k0", "1. 使用 eV/Å 和 1/2 比例，无路径。")
        self.assertEqual(self.store.get(ok.id).name, "单位示例")

    def test_same_name_requires_replace_and_keeps_id(self):
        first = self.store.save("同名", "旧简介", "旧正文")
        with self.assertRaises(SkillError) as conflict:
            self.store.save("同名", "新简介", "新正文")
        self.assertEqual(conflict.exception.code, "name_conflict")
        self.assertEqual(self.store.get(first.id).summary, "旧简介")
        replaced = self.store.save("同名", "新简介", "新正文", replace=True)
        self.assertEqual(replaced.id, first.id)
        self.assertEqual((replaced.summary, replaced.body), ("新简介", "新正文"))
        self.assertEqual(len(self.store.list()), 1)
        updated = self.store.save("另一名字", "直接更新", "更新的正文", skill_id=first.id)
        self.assertEqual((updated.id, updated.name), (first.id, "另一名字"))

    def test_rename_keeps_id_and_checks_conflicts(self):
        first = self.store.save("原名", "简介一", "正文一")
        second = self.store.save("别家", "简介二", "正文二")
        renamed = self.store.rename(first.id, "新名")
        self.assertEqual(renamed.id, first.id)
        self.assertEqual(renamed.name, "新名")
        self.assertEqual(self.store.get(first.id).body, "正文一")
        self.assertEqual(Path(renamed.path), Path(first.path))
        self.assertEqual(self.store.rename(first.id, "新名").name, "新名")
        with self.assertRaises(SkillError) as conflict:
            self.store.rename(first.id, "别家")
        self.assertEqual(conflict.exception.code, "name_conflict")
        with self.assertRaises(SkillError) as reserved:
            self.store.rename(first.id, "目标模式")
        self.assertEqual(reserved.exception.code, "reserved_name")
        with self.assertRaises(SkillError) as missing:
            self.store.rename("f" * 32, "不存在")
        self.assertEqual(missing.exception.code, "not_found")
        self.assertEqual(self.store.get(second.id).name, "别家")

    def test_delete(self):
        saved = self.store.save("删我", "简介", "正文")
        self.assertTrue(self.store.delete(saved.id))
        self.assertFalse(self.store.delete(saved.id))
        self.assertIsNone(self.store.get(saved.id))
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(SkillError):
            self.store.delete("../../outside")

    def test_damaged_entries_are_reported_and_preserved(self):
        good = self.store.save("好的", "简介", "正文")
        corrupt = self.root / ("a" * 32)
        corrupt.mkdir()
        corrupt_file = corrupt / "SKILL.md"
        corrupt_file.write_text("# 坏文件\n\n没有简介", encoding="utf-8")
        before = corrupt_file.read_bytes()
        empty = self.root / ("b" * 32)
        empty.mkdir()
        odd = self.root / "not-an-id"
        odd.mkdir()
        (odd / "SKILL.md").write_text("# 名字\n\n简介：x\n\n## 执行步骤\n正文\n", encoding="utf-8")
        (self.root / "unrelated").mkdir()
        self.assertEqual([item.id for item in self.store.list()], [good.id])
        self.assertIsNone(self.store.get(corrupt.name))
        damaged = {item["id"]: item for item in self.store.damaged()}
        self.assertEqual(set(damaged), {corrupt.name, empty.name, odd.name})
        self.assertEqual(damaged[corrupt.name]["path"], str(corrupt_file))
        self.assertEqual(damaged[corrupt.name]["error"], "missing_summary")
        self.assertEqual(damaged[empty.name]["error"], "missing_file")
        self.assertEqual(damaged[odd.name]["error"], "invalid_id")
        self.assertEqual(corrupt_file.read_bytes(), before)
        self.assertTrue(corrupt_file.exists())

    def test_failed_atomic_replace_keeps_original_file(self):
        saved = self.store.save("稳定", "原简介", "原正文")
        path = Path(saved.path)
        before = path.read_text(encoding="utf-8")
        with patch("bandscope.agent.skills.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(SkillError) as caught:
                self.store.save("改名", "新简介", "新正文", skill_id=saved.id)
        self.assertEqual(caught.exception.code, "write_failed")
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.store.get(saved.id).name, "稳定")
        leftovers = [item.name for item in (self.root / saved.id).iterdir() if item.name != "SKILL.md"]
        self.assertEqual(leftovers, [])

    def test_failed_new_save_leaves_no_entry(self):
        with patch("bandscope.agent.skills.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(SkillError):
                self.store.save("新条目", "简介", "正文")
        self.assertEqual(self.store.list(), [])
        self.assertEqual(list(self.root.iterdir()) if self.root.is_dir() else [], [])

    def test_default_root_follows_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"BANDSCOPE_AGENT_HOME": tmp}):
                self.assertEqual(default_root(), Path(tmp) / "skills")
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}, clear=False):
                os.environ.pop("BANDSCOPE_AGENT_HOME", None)
                self.assertEqual(default_root(), Path(tmp) / APP_NAME / "agent" / "skills")


if __name__ == "__main__":
    unittest.main()
