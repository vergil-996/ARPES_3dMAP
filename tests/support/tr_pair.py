"""C-task v1. The generator and grading values stay on the test side of the tool boundary."""
from pathlib import Path

import numpy as np

from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE


def write_tr_pair(path: Path) -> Path:
    """Write only intensities and measured axes. No expected values or generator metadata."""
    path = Path(path)
    x = np.arange(-4, 5, dtype=float) / 10
    y = np.arange(-2, 3, dtype=float) / 20
    u = np.arange(80, -241, -2, dtype=float)
    t = np.array([-240, -80, 0, 70, 150, 310, 650], dtype=float)
    drift = np.array([-4, 6, 0, 10, -6, 4, 2])
    shift = np.array([-2, 2, 8, 24, 0, 12, -6])

    def peak(center):
        return np.exp(-np.square(u[:, None] - center) / 72)

    a = ((x[:, None] >= -0.31) & (x[:, None] <= -0.19) & (abs(y[None, :]) <= 0.06))
    b = ((x[:, None] >= 0.19) & (x[:, None] <= 0.31) & (abs(y[None, :]) <= 0.06))
    sample = np.broadcast_to(3 + 30 * peak(-60), (x.size, y.size, u.size, t.size)).copy()
    sample[a] = 3 + 10 * peak(-100 + drift + shift) * (t != 150)
    sample[b] = 3 + 8 * peak(-150 + drift)
    np.savez(path, sample=sample, kx=x, ky=y, E=u / 1000, time=t,
             axis_mapping_version=1, axis_order=["X", "Y", "E", "T"],
             kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["eV"], time_unit=["fs"])
    return path


def load_tr_pair(kernel, root):
    """Create the single, unprocessed home page in an isolated booted kernel."""
    path = write_tr_pair(Path(root) / "TR-pair.npz")
    data = kernel.services.lookup(CORE_DATA)
    ws = kernel.services.lookup(CORE_WORKSPACE)
    loaded = data.load_source(str(path), display_name="TR-pair", activate=True, auto_open=False)
    if not loaded.ok:
        raise AssertionError(loaded)
    home = ws.create_page("builtin:home", source_id=loaded.source_id, params={"frame_index": 0},
                          open_view=True, activate=True)
    if not home.ok:
        raise AssertionError(home)
    snap = data.capture_view_data(page_id=home.page_id, scope="source_raw", include_source_transforms=False)
    np.testing.assert_equal(snap.array.shape, (9, 5, 161, 7))
    np.testing.assert_equal([a.unit for a in snap.axes], ["Å⁻¹", "Å⁻¹", "eV"])
    np.testing.assert_equal(snap.scan.unit, "fs")
    np.testing.assert_array_equal(snap.scan.values, [-240, -80, 0, 70, 150, 310, 650])
    np.testing.assert_allclose(snap.axes[2].values, np.arange(80, -241, -2) / 1000)
    return loaded.source_id, home.page_id


def assert_tr_pair_result(testcase, kernel, result_page_id):
    """Read the committed curve via the page service, independent of tool receipts."""
    workspace = kernel.services.lookup(CORE_WORKSPACE)
    page = workspace.get_page(result_page_id)
    testcase.assertIsNotNone(page)
    data = kernel.services.lookup(CORE_DATA)
    snapshot = data.capture_view_data(page_id=result_page_id, scope="page_raw")
    testcase.assertEqual(snapshot.page_id, result_page_id)
    testcase.assertEqual([a.unit for a in snapshot.axes], ["fs", "meV"])
    np.testing.assert_array_equal(snapshot.axes[0].values, [-240, -80, 0, 70, 150, 310, 650])
    np.testing.assert_allclose(snapshot.array, [-2, 2, 8, 24, np.nan, 12, -6], atol=1, rtol=0, equal_nan=True)
    return snapshot
