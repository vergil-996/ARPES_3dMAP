"""The real chat catalog should explain how to create bounded slices and curves."""
import json
import re
import unittest

import numpy as np

from bandscope.builtin.agent.prompts import compose
from bandscope.builtin.agent.tools import chat_toolset
from bandscope.builtin.spectral_analysis.common import normalize_curve_snapshot, normalize_curves
from scripts.validation.agent_stress.views import blind, grade_pixels, question_choice
from scripts.validation.agent_stress.views_replay import order_swaps


class ViewInstructionTests(unittest.TestCase):
    def test_reopened_layer_is_reordered_without_moving_unrelated_panes(self):
        pages={i:"page-"+str(i) for i in range(6)}
        views=[dict(page_id=page,view_id=f"view-{i}")
               for i,page in enumerate(("home",pages[2],pages[3],None,pages[5],pages[1]))]
        order=[v["view_id"] for v in views]
        for _,name,args in order_swaps(views,pages):
            self.assertEqual((name,args["action"]),("manage_view","swap"))
            a=order.index(args["view_id"])
            b=order.index(args["other_view_id"])
            order[a],order[b]=order[b],order[a]
        self.assertEqual(order,["view-0","view-5","view-1","view-3","view-2","view-4"])

    def test_analysis_only_suggests_enabled_page_creation(self):
        normal = chat_toolset("analysis")
        self.assertIn("create_result",normal)
        self.assertIn("builtin:axis_integral",compose("analysis",tool_names=normal))
        self.assertIn("view_limit",compose("analysis",tool_names=normal))
        for mode,builtin in (("analysis","plan"),("authoring",None)):
            names=chat_toolset(mode,builtin)
            self.assertNotIn("create_result",names)
            self.assertNotIn("builtin:axis_integral",compose(mode,builtin=builtin,tool_names=names))
        self.assertNotIn("builtin:axis_integral",compose("analysis",tool_names=["get_workspace"]))

    def test_tied_layers_use_an_offered_spread_and_never_an_unrequested_skip(self):
        question=dict(prompt="各层完全并列，想选哪四层放大？",options=[
            dict(id="skip",label="暂不放大，全部保持原状"),
            dict(id="spread",label="按能量轴等间隔选取四个层"),
            dict(id="pick",label="指定层号"),
        ])
        self.assertEqual(question_choice(question),["spread"])
        question["options"]=question["options"][:1]
        self.assertIsNone(question_choice(question))

    def test_layout_keeps_home_when_offered_a_choice(self):
        question=dict(prompt="并排视图怎么摆？",selection="single",allow_text=True,options=[
            dict(id="free",label="关闭主页，放入更多层"),
            dict(id="keep",label="保留主页原视图并排显示前几层"),
        ])
        self.assertEqual(question_choice(question),["keep"])

    def test_model_examples_decode_and_keep_the_missing_sample(self):
        spec=chat_toolset("analysis")["create_result"]
        examples=[json.JSONDecoder().raw_decode(spec.description[m.end():])[0]
                  for m in re.finditer("params 示例 ",spec.description)]
        self.assertEqual(len(examples),3)
        self.assertEqual(examples[0],dict(axis_index=2,low=0,up=0))
        single=normalize_curve_snapshot(examples[1]["base_curve"])
        np.testing.assert_array_equal(single["x_data"],[0,1,2])
        np.testing.assert_array_equal(single["y_data"],[2,np.nan,4])
        group=normalize_curves(examples[2])
        self.assertEqual([c["label"] for c in group["series"]],["A","B"])
        examples[2]["curves"]["series"][0]["y_data"][1]=None
        self.assertTrue(np.isnan(normalize_curves(examples[2])["series"][0]["y_data"][1]))

    def test_pixel_oracle_rejects_mirroring_transposition_and_wrong_layer(self):
        data=blind(7)
        self.assertEqual(data.shape,(31,47,7))
        xy=data[:,:,3].T
        self.assertTrue(grade_pixels(xy,3)["valid"])
        for wrong in (xy.T, xy[:,::-1], xy[::-1], data[:,:,4].T, xy[:-1]):
            self.assertFalse(grade_pixels(wrong,3)["valid"])
