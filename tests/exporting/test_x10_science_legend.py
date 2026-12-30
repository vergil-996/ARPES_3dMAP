"""Scientific series retain their x grids and an unobstructed plot area."""
import unittest

from matplotlib.backends.backend_agg import FigureCanvasAgg
import numpy as np

from bandscope.exporting.plugin_result_figures import render_curve_group_figure
from bandscope.exporting.publication_models import OutputOptions
from scripts.validation.agent_stress.science_live import hexagon


class LegendTests(unittest.TestCase):
    def test_plot_step_summary_preserves_gaps_and_sample_counts(self):
        from bandscope.builtin.agent.plot import _adjacent_steps

        grid = np.array([[0., np.nan, 4.], [1., 8., 10.]])
        values = _adjacent_steps(grid, ("X", "Y"))
        self.assertEqual(values["X"]["valid_pairs"], 2)
        self.assertEqual(values["X"]["max_abs_step"], 6.)
        self.assertEqual(values["Y"]["valid_pairs"], 2)
        self.assertEqual(values["Y"]["max_abs_step"], 7.)
        bounded = _adjacent_steps(np.arange(8192., dtype=float).reshape(1, -1), ("X", "Y"))
        self.assertIsNone(bounded["X"]["max_step"])
        self.assertEqual(bounded["Y"]["sampled_pairs"], 2048)
        self.assertEqual(bounded["Y"]["total_pairs"], 8191)

    def test_preview_fallback_is_local_to_the_figure(self):
        import matplotlib as mpl
        from matplotlib.figure import Figure
        from bandscope.builtin.agent.plot import render_figure_png
        from bandscope.exporting.plugin_result_figures import FONT_FAMILY

        previous = list(mpl.rcParams["font.family"])
        figure = Figure(figsize=(3., 2.))
        ax = figure.subplots()
        ax.plot([0, 1], [1, 2], label="全范围")
        ax.set_xlabel("时间 (fs)")
        legend = ax.legend()
        try:
            data = render_figure_png(figure)
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertEqual(ax.xaxis.label.get_fontfamily(), FONT_FAMILY)
            self.assertEqual(legend.get_texts()[0].get_fontfamily(), FONT_FAMILY)
            self.assertEqual(mpl.rcParams["font.family"], previous)
        finally:
            figure.clear()

    def test_auto_legend_avoids_peaks_at_each_export_resolution(self):
        centers, data, times = hexagon()
        for dpi in (130, 600):
            for suffix in ("", " · integrated energy window"):
                with self.subTest(dpi=dpi, suffix=suffix):
                    curves = []
                    for i, (x, y) in enumerate(reversed(centers)):
                        counts = data[x-2:x+3, y-2:y+3, 11:14].sum(axis=(0, 1, 2))
                        label = f"K{i+1} (Kx={(x-19)/10}, Ky={(y-17)/10})" + suffix
                        curves.append(dict(label=label, y=counts))
                    figure = render_curve_group_figure(dict(x=times, curves=curves, title="Delay traces",
                                                            xlabel="Delay (fs)", ylabel="Intensity"), OutputOptions(), dpi=dpi)
                    try:
                        canvas = FigureCanvasAgg(figure)
                        canvas.draw()
                        ax = figure.axes[0]
                        legend = ax.get_legend()
                        self.assertEqual(len(legend.get_texts()), len(curves))
                        bounds = legend.get_window_extent(canvas.get_renderer())
                        self.assertTrue(figure.bbox.contains(*bounds.min))
                        self.assertTrue(figure.bbox.contains(*bounds.max))
                        for line in ax.get_lines():
                            xy = line.get_xydata()
                            peak = xy[np.argmax(xy[:, 1])]
                            self.assertFalse(bounds.contains(*line.get_transform().transform(peak)))
                    finally:
                        figure.clear()

    def test_unequal_grids_do_not_share_the_first_x_axis(self):
        first, second = [-100., 0., 100.], [-.1, -.04, .1, .25]
        payload = dict(x=first, curves=[dict(label="A", y=[1, 2, 3]),
                                       dict(label="B", x=second, y=[5, 4, None, 3])])
        figure = render_curve_group_figure(payload, OutputOptions(), dpi=110)
        try:
            left, right = figure.axes[0].get_lines()
            np.testing.assert_array_equal(left.get_xdata(), first)
            np.testing.assert_array_equal(right.get_xdata(), second)
            np.testing.assert_array_equal(right.get_ydata(), [5, 4, np.nan, 3])
        finally:
            figure.clear()
