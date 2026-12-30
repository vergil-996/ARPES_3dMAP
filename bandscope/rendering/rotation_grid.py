"""Display an XY lattice without replacing the fixed-grid analysis snapshot."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy.special import cosdg, sindg

from bandscope.contracts.data import as_readonly
from bandscope.core.display_style import is_independent
from bandscope.core.rotation_geometry import creation_xy_coordinates
from bandscope.processing.display_transfer import channels, display_level_info, rebase_opacity


@dataclass(frozen=True, eq=False)
class RotationGrid:
    """Native XY[E] samples and the output window in the same index space.

    The numeric snapshot stays in rotated coordinates. Only its picture is
    transformed. The origin is the low XY corner of the output crop relative
    to the pre-rotation array, not the center of that crop.
    """

    samples: np.ndarray = field(repr=False)
    angle: float
    origin: tuple[int, int]
    size: tuple[int, int]

    def __post_init__(self):
        object.__setattr__(self, "samples", as_readonly(self.samples))

    def __deepcopy__(self, memo):
        # Page metadata is copied on style changes. Do not copy a volume per tick.
        return self

    def _indices(self):
        x, y = creation_xy_coordinates(self.samples.shape[:2], self.angle, 0.0)
        return tuple(np.floor(v + 0.5).astype(np.intp) - start
                     for v, start in zip((x, y), self.origin))

    def project_labels(self, labels):
        """Pull discrete masks/region IDs back to samples, never mix intensities."""
        x, y = self._indices()
        inside = (x >= 0) & (x < self.size[0]) & (y >= 0) & (y < self.size[1])
        out = np.zeros(self.samples.shape[:2] + labels.shape[2:], dtype=labels.dtype)
        out[inside] = labels[x[inside], y[inside]]
        return out

    def masked(self, valid=None):
        if valid is None and self.samples.shape[:2] == self.size:
            return self
        # A rectangular crop can have no explicit mask. Exclude invisible
        # samples from automatic contrast as well as from the drawing.
        labels = np.ones(self.size, dtype=bool) if valid is None else np.asarray(valid, dtype=bool)
        mask = self.project_labels(labels)
        if self.samples.ndim == 3 and mask.ndim == 2:
            mask = mask[:, :, None]
        samples = np.where(mask, self.samples, np.nan)
        return RotationGrid(samples, self.angle, self.origin, self.size)

    def display_fields(self, fields):
        """Map original intensities through the page's resolved styles and locks."""
        if not fields or not fields.get("background_level_info"):
            return None
        image = self.samples.ndim == 2
        distance = fields.get("opacity_unit_distance")

        def mapped(values, info, style, source_distance=None):
            color, alpha = channels(
                values, info, style["opacity_mode"], view="2d" if image else "3d",
                style=style, unit_distance=distance,
            )
            if (not image and source_distance and distance and not is_independent(style)
                    and not np.isclose(source_distance, distance)):
                alpha = rebase_opacity(alpha, source_distance, distance).astype(np.float32)
            return color, alpha

        # The automatic maximum must follow the same samples as the texture.
        # For regional enhancement keep the page's per-region and shared locks.
        style = fields["background_style"]
        info = fields["background_level_info"]
        if not fields.get("active"):
            context = fields.get("geometry_context", {})
            info = display_level_info(self.samples, style,
                                      locked_range=context.get("background_locked_range"),
                                      include_zero=bool(context.get("include_zero")))
        color, alpha = mapped(self.samples, info, style)
        if fields.get("active"):
            owners = fields["owners"]
            native = self.project_labels(owners.T if image else owners)
            for i, region in enumerate(fields["regions"], 1):
                selected = native == i
                if selected.any():
                    color[selected], alpha[selected] = mapped(
                        self.samples[selected], region["level_info"], region["style"],
                        region.get("opacity_unit_distance"),
                    )
        if image:
            color, alpha = color.T, alpha.T
        return dict(fields, color=color, alpha=alpha, background_level_info=info,
                    background_range=(info["data_min"], info["data_max"]))

    def transform_image(self, artist, *, flipped=False, cmap=None, fields=None, fill=None):
        """Rotate the image and fill only the part of the viewport outside it."""
        from matplotlib.patches import PathPatch
        from matplotlib.path import Path
        from matplotlib.transforms import Affine2D
        from bandscope.rendering.color_mapping import get_colormap

        x0, x1, y0, y1 = artist.get_extent()
        nx, ny = self.samples.shape
        width, height = self.size
        dx, dy = self.origin
        # imshow uses cell edges, while the coordinate mapper places the
        # first and last sample centers on the axis endpoints.
        if flipped:
            dy = ny - dy - height
        transform = (Affine2D().translate(-x0, -y0)
                     .scale(nx / (x1 - x0), ny / (y1 - y0))
                     .rotate_deg_around(nx / 2, ny / 2, -self.angle if flipped else self.angle)
                     .translate(-dx - (0.5 if width > 1 else 0), -dy - (0.5 if height > 1 else 0))
                     .scale((x1 - x0) / max(width - 1, 1), (y1 - y0) / max(height - 1, 1))
                     .translate(x0, y0))
        artist.set_transform(transform + artist.axes.transData)

        # Opposite winding cuts the rotated footprint out of the frame. A
        # solid axes background would also paint NaNs and erased selections.
        frame = Path.unit_rectangle().transformed(
            Affine2D().scale(x1 - x0, y1 - y0).translate(x0, y0)
        )
        footprint = Path(frame.vertices[::-1], frame.codes).transformed(transform)
        path = Path.make_compound_path(frame, footprint)
        if fill is None:
            fill = PathPatch(path, edgecolor="none", antialiased=False,
                             zorder=artist.get_zorder() - 1, transform=artist.axes.transData)
            artist.axes.add_artist(fill)
        else:
            fill.set_path(path)
        # Pre-mapped RGBA images no longer carry their original palette.
        palette = artist.get_cmap() if cmap is None else get_colormap(cmap)
        levels = (fields or {}).get("background_level_info") or {}
        low = float(levels.get("colormap_start", 0.0))
        fill.set_facecolor(np.asarray(palette(low, bytes=True)[:3]) / 255.0)
        return fill

    def source_bounds(self, bounds):
        x, y = bounds[0] - self.origin[0], bounds[2] - self.origin[1]
        nx, ny = self.samples.shape[:2]
        return x, x + nx - 1, y, y + ny - 1, bounds[4], bounds[5]


def rotation_grid(metadata):
    """A post-sampling filter owns its output. Never obscure it with raw data."""
    grid = metadata.get("rotation_grid") if metadata else None
    if isinstance(grid, RotationGrid) and not metadata.get("page_denoise_applied_id"):
        return grid
    return None


def volume_matrix(angle, bounds, spacing):
    """Conjugate the index rotation by VTK spacing, about the source center."""
    sx, sy = spacing[:2]
    center = np.array([(bounds[0] + bounds[1]) * sx, (bounds[2] + bounds[3]) * sy]) / 2
    c, s = cosdg(angle), sindg(angle)
    matrix = np.eye(4)
    matrix[:2, :2] = ((c, -s * sx / sy), (s * sy / sx, c))
    matrix[:2, 3] = center - matrix[:2, :2] @ center
    return matrix


def volume_clip(bounds, spacing):
    return tuple(value * spacing[i // 2] for i, value in enumerate(bounds))
