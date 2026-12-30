"""Manual source-wide recipes and single-target Agent authority stay distinct."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication, QFileDialog

from bandscope.builtin.agent.credentials import Provider
from bandscope.contracts.services import CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.ui.file_dialogs import RememberingFileDialog
from scripts.validation.agent_stress.soak_host import choose_source, focus, fresh, load, reply, request_source
from scripts.validation.agent_stress.views import blind


class SourceRecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=self.root/"runtime", load_external_plugins=False)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy)
        self.data_ui = self.kernel.active_instance("builtin.data").plugin.ui_controller
        self.shell = self.kernel.services.lookup(CORE_SHELL)
        self.ws = self.kernel.services.lookup(CORE_WORKSPACE)
        self.persistence = self.kernel.services.lookup(CORE_PERSISTENCE)
        self.a = load(self, "first", blind(7))
        self.b = load(self, "second", blind(7)+3)
        self.path = self.root/"layout.bsview.json"
        self.assertTrue(self.ws.switch_source(self.a["source"]).ok)

    def add_page(self, layer, *, show=False):
        made = self.ws.create_page(
            "builtin:axis_integral", title=f"map {layer}", source_id=self.a["source"],
            parent_page_id=self.a["page"], params={"axis_index":2, "low":layer, "up":layer},
            open_view=show, activate=show,
        )
        self.assertTrue(made.ok, made)
        return made

    def menu_action(self):
        menu = self.shell.build_context_menu("page_tree.context_menu")
        self.addCleanup(menu.deleteLater)
        action, = [item for item in menu.actions()
                   if item.objectName()=="builtin.persistence:menu_save_source_recipe"]
        return action

    def test_manual_source_includes_background_and_real_empty_slots(self):
        self.add_page(1,show=True)
        self.add_page(2)
        focused=self.add_page(3,show=True)
        self.assertTrue(self.ws.open_empty_view(activate=False).ok)
        self.assertTrue(self.ws.set_view_zoomed(focused.view_id,True).ok)
        action = self.menu_action()
        self.assertIn("4 页",action.text())
        with patch.object(RememberingFileDialog,"getSaveFileName",return_value=(str(self.path),"")):
            action.trigger()
        saved=json.loads(self.path.read_text(encoding="utf8"))
        self.assertEqual(len(saved["pages"]),4)
        self.assertEqual(len(saved["sources"]),1)
        self.assertNotIn(self.b["source"],str(saved))
        self.assertNotIn("second.npz",str(saved))
        self.assertEqual(len(saved["extra"]["empty_view_slots"]),1)
        self.assertEqual(sum(v["is_zoomed"] for v in saved["views"]),1)
        self.assertEqual(sum(v["is_focused"] for v in saved["views"]),1)
        self.assertEqual(sum(bool(p["parent_page_id"]) for p in saved["pages"]),3)

    def test_chooser_never_saves_a_different_source_or_expands_its_scope(self):
        for change in ("cancel","append","switch"):
            with self.subTest(change=change):
                action = self.menu_action()
                def choose(*args,**kwargs):
                    if change=="cancel":
                        return "",""
                    if change=="switch":
                        self.ws.switch_source(self.b["source"])
                    else:
                        self.add_page(0)
                    return str(self.path),""
                with patch.object(RememberingFileDialog,"getSaveFileName",side_effect=choose):
                    action.trigger()
                self.assertFalse(self.path.exists())

    def test_manual_single_page_command_keeps_the_original_scope(self):
        self.add_page(1)
        target = self.add_page(2)
        rec = self.shell.execute_command("builtin.persistence:save_recipe",
            target_path=str(self.path),page_id=target.page_id)
        self.assertTrue(rec.ok and rec.result.ok,rec)
        saved = json.loads(self.path.read_text(encoding="utf8"))
        self.assertEqual(len(saved["pages"]),2)
        self.assertNotIn("map 1",str(saved))

    def open_dialog(self):
        self.rt=self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_provider_store(SimpleNamespace(list=lambda: ([],None),get=lambda key:None))
        self.rt.config.model_fetcher=lambda *_:[]
        self.rt.config.set_unsaved(Provider("0"*16,"testing","http://localhost","deepseek-flash",""))
        self.panel=self.rt.open_panel(animate=False)

    def test_untrusted_replies_cannot_pick_another_source_or_write_outside_the_folder(self):
        self.open_dialog()
        folder=self.root/"approved"
        folder.mkdir()
        target=self.add_page(2)
        self.add_page(4)
        # The other source is active and visible when the Agent tries to
        # export a background page. Only the first source is user-selected.
        self.assertTrue(self.ws.switch_source(self.b["source"]).ok)
        for n,(page,filename,ok) in enumerate((
            (self.b["page"],"other.bsview.json",False),
            (target.page_id,"../layout.bsview.json",False),
            (None,"implicit.bsview.json",False),
            (target.page_id,"valid.bsview.json",True),
        )):
            with self.subTest(filename=filename):
                ctrl=fresh(self)
                args={"target_path":filename}
                if page is not None:
                    args["page_id"]=page
                packets=iter((request_source(),reply(("save","run_plugin_action",{
                    "tool_id":"builtin.persistence:save_recipe","params":args,"request_id":f"case-{n}"}))))
                ctrl.transport=lambda *a,**k:next(packets,reply())
                self.assertTrue(self.panel.send_message("把选中的页面保存成配方。").get("ok"))
                until=time.monotonic()+12
                while ctrl.state not in ("idle","error") and time.monotonic()<until:
                    self.app.processEvents()
                    ctrl.tick()
                    held=ctrl._held_call or {}
                    cid=held.get("card_id")
                    if ctrl.state=="waiting_permission":
                        self.panel._dispatch("approve",cid)
                    elif ctrl.state=="waiting_question":
                        card=ctrl.cards.get(cid,{})
                        if card.get("kind")=="question":
                            self.assertTrue(choose_source(self,ctrl,self.a["source"]))
                            self.panel._dispatch("answer",cid,{"source":["ready"]})
                        else:
                            with patch.object(QFileDialog,"getExistingDirectory",return_value=str(folder)):
                                self.panel._dispatch("precondition_select",cid)
                    time.sleep(.005)
                calls=[e["result"] for e in ctrl.session.entries if e["kind"]=="tool"
                       and e.get("name")=="run_plugin_action"]
                self.assertTrue(calls)
                self.assertEqual(bool(calls[-1].get("ok")),ok,calls[-1])
                self.assertEqual((folder/filename).is_file(),ok)
        self.assertEqual([p.name for p in folder.iterdir()],["valid.bsview.json"])
        saved=json.loads((folder/"valid.bsview.json").read_text(encoding="utf8"))
        self.assertEqual(len(saved["pages"]),2)
        self.assertNotIn(self.b["source"],str(saved))
        self.assertNotIn("map 4",str(saved))
        self.assertIn("map 2",str(saved))

    def concurrent_export(self, same_folder, *, late_permission=False, approve_again=True, policy="ask"):
        self.open_dialog()
        self.panel.mode.setCurrentIndex(self.panel.mode.findData(policy))
        output = self.root/"accepted"
        other = self.root/"other"
        for path in (output,other):
            path.mkdir()
        pages = [self.add_page(k) for k in (1,4)]
        sessions=[]
        for index,page in enumerate(pages):
            ctrl=fresh(self)
            sessions.append(ctrl)
            calls=iter((request_source(),reply(("save","export_map",dict(
                page_id=page.page_id,kind="data",fmt="csv",filename=f"map{index}.csv",
                request_id=f"export-{index}")))))
            ctrl.transport=lambda *a,packets=calls,**k:next(packets,reply())
            self.assertTrue(self.panel.send_message("把这张图的原始数据表存下来。").get("ok"))
        until=time.monotonic()+10
        def ready(ctrl):
            if late_permission and ctrl is sessions[1]:
                return (ctrl.state=="waiting_permission" and
                        (ctrl._held_call or {}).get("name")=="export_map")
            return bool(ctrl._precondition_hold)

        while time.monotonic()<until and not all(ready(s) for s in sessions):
            self.app.processEvents()
            self.rt.tick_controllers()
            for ctrl in sessions:
                if ready(ctrl):
                    continue
                focus(self,ctrl)
                cid=(ctrl._held_call or {}).get("card_id")
                if ctrl.state=="waiting_question":
                    self.assertTrue(choose_source(self,ctrl,self.a["source"]))
                    self.panel._dispatch("answer",cid,{"source":["ready"]})
                elif ctrl.state=="waiting_permission":
                    self.panel._dispatch("approve",cid)
            time.sleep(.005)
        self.assertTrue(all(ready(s) for s in sessions))
        self.assertIsNone(self.rt.export_dir)
        stale_id=sessions[1]._held_call["card_id"] if late_permission else None
        for ctrl,path in zip(sessions,(output,output if same_folder else other)):
            focus(self,ctrl)
            if late_permission and ctrl is sessions[1]:
                # The first chat has selected its directory while the other
                # chat still displays approval for an unspecified destination.
                self.assertTrue((output/"map0.csv").exists())
                self.panel._dispatch("approve",stale_id)
                self.assertFalse((output/"map1.csv").exists())
                self.assertEqual(ctrl.state,"waiting_question")
                current=ctrl._precondition_hold["card_id"]
                self.assertNotEqual(current,stale_id)
                self.assertNotEqual(ctrl.cards[stale_id]["status"],"open")
                self.assertEqual(ctrl.cards[current]["tool"],"export_map")
                self.assertEqual(ctrl.cards[current]["precondition"],"export_directory")
                if approve_again:
                    with patch.object(QFileDialog,"getExistingDirectory",return_value=str(path)):
                        self.panel._dispatch("precondition_select",current)
                else:
                    self.panel._dispatch("precondition_skip",current)
                continue
            cid=ctrl._precondition_hold["card_id"]
            with patch.object(QFileDialog,"getExistingDirectory",return_value=str(path)):
                result=self.panel._dispatch("precondition_select",cid)
            if path==other:
                self.assertEqual(result.get("error_code"),"revoked",result)
        until=time.monotonic()+10
        while time.monotonic()<until and any(s.state not in ("idle","error") for s in sessions):
            self.app.processEvents()
            self.rt.tick_controllers()
            time.sleep(.005)
        self.assertEqual(self.rt.export_dir,output.resolve())
        self.assertFalse(list(other.iterdir()))
        expected={"map0.csv":1,"map1.csv":4} if same_folder and approve_again else {"map0.csv":1}
        self.assertEqual({p.name for p in output.iterdir()},set(expected))
        for filename,layer in expected.items():
            with (output/filename).open(encoding="utf-8-sig",newline="") as src:
                grid=list(csv.reader(src))
            row_name,col_name=(key.lower().strip() for key in grid[0][0].split("/"))
            self.assertIn((row_name,col_name),{("kx","ky"),("ky","kx"),("x","y"),("y","x")})
            matrix=np.array([row[1:] for row in grid[1:]],dtype=float)
            rows=np.array([row[0] for row in grid[1:]],dtype=float)
            cols=np.array(grid[0][1:],dtype=float)
            if row_name in ("ky","y"):
                matrix=matrix.T
                rows,cols=cols,rows
            np.testing.assert_array_equal(rows,np.arange(31))
            np.testing.assert_array_equal(cols,np.arange(47))
            np.testing.assert_array_equal(matrix,10000*layer + 100*rows[:,None] + cols[None,:])

    def test_matching_explicit_directory_grants_allow_both_exports(self):
        self.concurrent_export(True)

    def test_waiting_card_cannot_change_another_sessions_directory(self):
        self.concurrent_export(False)

    def test_late_approval_requires_a_new_decision_before_writing(self):
        self.concurrent_export(True,late_permission=True)

    def test_declining_the_new_destination_does_not_replay_old_approval(self):
        self.concurrent_export(True,late_permission=True,approve_again=False)

    def test_auto_still_reconfirms_a_late_destination(self):
        self.concurrent_export(True,late_permission=True,policy="auto")
