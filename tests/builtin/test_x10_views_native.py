"""Check compact grid overlays, VTK projection and volume display state."""
from types import SimpleNamespace
import unittest

import numpy as np
from pyvista import Camera
from vtkmodules.vtkCommonTransforms import vtkTransform

from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.rendering.render_core import VisualEngine, VolumeRenderSession
from tests.support.environment import requires_opengl


class CompactOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_manual_override_and_new_page_after_transient_layout(self):
        from PyQt5.QtCore import QPointF
        from PyQt5.QtWidgets import QWidget
        from bandscope.builtin.canvas.slice_locator import SliceLocatorWidget
        from bandscope.ui.curve_zoom_view import CurveThumbnailWidget

        for kind in (SliceLocatorWidget, CurveThumbnailWidget):
            with self.subTest(kind=kind.__name__):
                parent = QWidget()
                self.addCleanup(parent.deleteLater)
                parent.resize(80, 60)
                parent.show()
                widget = kind(parent)
                if kind is SliceLocatorWidget:
                    widget.bind_page("first")
                    widget.set_scene(axis=2, space=None, interval=None, frame=None, projection=None)
                    widget.reposition()
                else:
                    points = np.arange(4.)
                    widget.set_scene([(points, points)], (0.,3.,0.,3.), (0.,3.,0.,3.))
                self.app.processEvents()
                self.assertTrue(widget.isHidden())
                parent.resize(600,400)
                self.app.processEvents()
                self.assertFalse(widget.collapsed)
                self.assertTrue(widget.isVisible())
                parent.resize(310,230)
                self.app.processEvents()
                self.assertTrue(widget.collapsed)
                self.assertEqual(widget.width(),widget.EXPAND_BUTTON_SIZE)
                self.assertTrue(widget.toggle_collapsed_at(QPointF(3,3)))
                parent.resize(320,240)
                self.app.processEvents()
                self.assertFalse(widget.collapsed)
                if kind is SliceLocatorWidget:
                    widget.bind_page("second")
                else:
                    widget.reset_size_preference()
                widget.reposition()
                self.assertTrue(widget.collapsed)
                parent.resize(600,400)
                self.app.processEvents()
                self.assertFalse(widget.collapsed)
                widget.set_collapsed(True)
                parent.resize(840,600)
                self.app.processEvents()
                self.assertTrue(widget.collapsed)
                parent.close()


class AdaptiveVolumeFrameTests(unittest.TestCase):
    def test_layout_reserves_space_without_reducing_font_size(self):
        self.assertEqual(VisualEngine.volume_viewport_layout(1200,800),(1,5,False))
        small, ticks, below = VisualEngine.volume_viewport_layout(270,270)
        self.assertTrue(.5<small<.8)
        self.assertEqual(ticks,3)
        self.assertTrue(below)
        self.assertEqual(VisualEngine.volume_viewport_layout(200,180)[1],2)

    def make_surface(self, camera):
        plotter = SimpleNamespace(camera=camera, ren_win=SimpleNamespace(GetSize=lambda:(270,270)))
        return SimpleNamespace(
            native_backend=True, _viewport_transform=None, _viewport_scale=1.,
            volume_session=VolumeRenderSession(plotter), plotter=plotter,
            geometry=SimpleNamespace(set_viewport_size=lambda *args:None),
            _widget=SimpleNamespace(width=lambda:270,height=lambda:270),
        )

    def test_pick_rays_match_vtk_and_large_view_restores_the_original_lens(self):
        for parallel in (False,True):
            with self.subTest(parallel=parallel):
                camera=Camera()
                camera.position=(6.,-7.,5.)
                camera.focal_point=(0.,0.,0.)
                camera.up=(0.,0.,1.)
                camera.SetViewAngle(38.)
                camera.SetParallelProjection(parallel)
                camera.SetParallelScale(4.)
                camera.SetClippingRange(.1,40.)
                def pose():
                    return (camera.position,camera.focal_point,camera.up,camera.GetViewAngle(),
                            camera.GetParallelScale(),camera.GetClippingRange())
                initial=pose()
                surface=self.make_surface(camera)
                surface.volume_session._axes_state=(True,{},("Kx (1/Angstrom)","Ky (1/Angstrom)","E (meV)"))
                for w,h in ((270,270),(240,460),(418,399),(480,300),(1200,800),(270,270),(1200,800)):
                    surface.plotter.ren_win.GetSize=lambda:(w,h)
                    BuiltinSurface3D._layout_native_viewport(surface)
                    BuiltinSurface3D._sync_projection_camera(surface)
                    actual=surface.geometry.render_camera
                    matrix=camera.GetCompositeProjectionTransformMatrix(w/h,0.,1.)
                    for point in ((0.,0.,0.), (1.2,-.4,.6),(-1.1,.6,-1.2)):
                        px,py,_,denom=matrix.MultiplyPoint((*point,1.))
                        screen=((1+px/denom)*w/2,(1-py/denom)*h/2)
                        np.testing.assert_allclose(actual.project(point,w,h),screen,atol=1e-8,rtol=1e-8)
                        origin,direction=actual.unproject_ray(screen,w,h)
                        np.testing.assert_allclose(np.cross(np.subtract(point,origin),direction),0,atol=1e-8)
                    self.assertEqual(initial,pose())
                    if w==1200:
                        self.assertIsNone(camera.GetUserTransform())

    def test_existing_camera_transform_is_kept(self):
        camera=Camera()
        external=vtkTransform()
        external.Translate(.1,0.,0.)
        camera.SetUserTransform(external)
        surface=self.make_surface(camera)
        BuiltinSurface3D._layout_native_viewport(surface)
        self.assertIs(camera.GetUserTransform(),external)
        self.assertEqual(surface._viewport_scale,1.)


@requires_opengl
class RestoredVolumeTests(unittest.TestCase):
    def test_units_on_thin_volume_clear_the_bottom_edge_and_legend(self):
        from pyvista import Plotter
        from bandscope.core.drawing_ratio import default_lengths, world_spacing

        width, height = 418, 399
        plotter = Plotter(off_screen=True, window_size=(width, height))
        self.addCleanup(plotter.close)
        plotter.set_background("white")
        session = VolumeRenderSession(plotter)
        coords = {"X": np.arange(24.), "Y": np.arange(2.), "E": np.array([20., 0., -10.])}
        lengths = default_lengths(coords, dict.fromkeys(coords, "file"),
                                  {"X": "Å⁻¹", "Y": "Å⁻¹", "E": "meV"})
        data = np.arange(24*2*3, dtype=np.float32).reshape(24, 2, 3) % 20
        session.render(data, (0, 50, 100), "linear", core_coords=coords,
                       spacing=world_spacing(data.shape, lengths),
                       axis_titles=("Kx (1/Angstrom)", "Ky (1/Angstrom)", "E (meV)"))
        surface = SimpleNamespace(
            native_backend=True, _viewport_transform=None, _viewport_scale=1.,
            volume_session=session, plotter=plotter,
            _reset_camera_clipping_range=plotter.renderer.ResetCameraClippingRange,
        )
        plotter.reset_camera()
        self.assertTrue(BuiltinSurface3D._apply_default_3d_camera_orientation(surface))
        BuiltinSurface3D._layout_native_viewport(surface)
        plotter.render()
        full = plotter.screenshot()
        bar = plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
        bar.SetVisibility(False)
        plotter.render()
        axes = plotter.screenshot()
        self.assertEqual(axes.shape[:2], (height, width))
        # Test the rendered pixels instead of assuming a fixed glyph raster.
        ink = np.any(axes[:, :, :3] < 225, axis=2)
        changed = np.any(full != axes, axis=2)
        self.assertTrue(ink.any())
        self.assertTrue(changed.any())
        y, x = np.nonzero(changed)
        self.assertFalse(ink[-4:].any())
        self.assertFalse(ink[max(0, y.min()-3):, max(0, x.min()-3):x.max()+4].any())

    def test_same_display_tokens_after_a_data_refresh_keep_the_scalar_bar(self):
        from pyvista import Plotter
        from bandscope.core.display_style import new_display_style
        from bandscope.processing.local_enhancement import resolve_display

        plotter=Plotter(off_screen=True,window_size=(270,189))
        self.addCleanup(plotter.close)
        session=VolumeRenderSession(plotter)
        data=np.arange(4*5*6,dtype=np.float32).reshape(4,5,6)
        style=new_display_style()
        state={"background":style,"regions":[],"common":False,"revision":1}
        fields=resolve_display(
            {"view":"3d","data":data,"full_shape":data.shape,
             "coords":{key:np.arange(size) for key,size in zip(("X","Y","E"),data.shape)}},state)
        for mode in ("start","forced","plain","enhanced","gamma","enhanced"):
            with self.subTest(mode=mode):
                enhanced=mode not in ("plain","gamma")
                session.render(data,style["levels"] if enhanced else (0,40 if mode=="gamma" else 50,100),
                               "linear",show_axes=False,display_fields=fields if enhanced else None,
                               display_token=1 if enhanced else None,force_data=mode=="forced")
                self.assertIsNotNone(session.level_info)
                bar=plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
                if enhanced:
                    self.assertIsNotNone(session.display_channel)
                    self.assertEqual(session.level_info["white_value"],
                                     fields["background_level_info"]["white_value"])
                    self.assertTrue(bar.GetDrawAnnotations())
                for width,height,expected in ((270,189,2),(1200,800,3)):
                    session.update_viewport_layout(width,height)
                    if bar.GetDrawAnnotations():
                        self.assertEqual(bar.GetLookupTable().GetNumberOfAnnotatedValues(),expected)
                    else:
                        self.assertEqual(bar.GetCustomLabels().GetNumberOfValues(),expected)
