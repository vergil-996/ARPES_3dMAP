"""Numerical checks independent of the scenario generators and their reference functions."""
from __future__ import annotations

import json
import math
import unittest
from statistics import fmean

from scripts.validation.agent_stress.scenarios import scenario


class StressScenariosTests(unittest.TestCase):
    def check(self, case, answers):
        self.assertEqual(len(case["expected"]), len(answers))
        for index, (actual, expected) in enumerate(zip(case["expected"], answers)):
            with self.subTest(title=case["title"], frame=index):
                if expected is None:
                    self.assertIsNone(actual)
                else:
                    self.assertAlmostEqual(actual, expected, delta=1e-9)

    def test_public_and_two_unseen_arrays_obey_one_contract(self):
        titles = set()
        for n in range(1, 11):
            versions = [scenario(n, v) for v in range(3)]
            self.assertEqual(versions[0], scenario(n))
            titles.add(versions[0]["title"])
            for field in ("title", "task"):
                self.assertEqual(len({c[field] for c in versions}), 1)
                self.assertTrue(versions[0][field])
            self.assertEqual(len({tuple(c["expected"]) for c in versions}), 3)
            self.assertEqual(len({json.dumps(c["data"]) for c in versions}), 3)
            t, e, k = len(versions[0]["data"]), len(versions[0]["data"][0]), len(versions[0]["data"][0][0])
            for v, c in enumerate(versions):
                with self.subTest(index=n, variant=v):
                    self.assertEqual(set(c), {"title", "task", "data", "expected"})
                    encoded = json.dumps(c, ensure_ascii=False, allow_nan=False)
                    self.assertEqual(c, json.loads(encoded))
                    self.assertLess(len(encoded), 2000)
                    self.assertNotIn(json.dumps(c["expected"]), c["task"])
                    self.assertNotIn(json.dumps(c["data"]), c["task"])
                    self.assertEqual(len(c["data"]), t)
                    self.assertTrue(all(len(frame) == e for frame in c["data"]))
                    for frame in c["data"]:
                        for row in frame:
                            self.assertEqual(len(row), k)
                            self.assertTrue(all(x is None or type(x) is int for x in row))
                    self.assertEqual(len(c["expected"]), t)
                    self.assertIn(None, c["expected"])
                    finite = [x for x in c["expected"] if x is not None]
                    self.assertGreaterEqual(len(finite), 2)
                    self.assertTrue(all(type(x) in (int, float) and math.isfinite(x) for x in finite))
                    c["data"][0][0][0] = -12345
                    self.assertNotEqual(c["data"], scenario(n, v)["data"])
        self.assertEqual(len(titles), 10)
        for n, v in ((0, 0), (11, 0), (True, 0), (1, -1), (1, 3), (1, False), (1.5, 1)):
            with self.assertRaises(ValueError):
                scenario(n, v)

    def test_six_k_median_of_matched_shifts(self):
        # The public second frame has displacements +25, 0, -35, -25, +35, -35.
        # At K6 the tie is resolved in favour of -15 rather than +20 meV.
        for v, reference in enumerate(([0, -12.5, None, -25], [0, 0, None, 60], [0, 0, None, 95])):
            self.check(scenario(1, v), reference)

    def test_valley_centers_from_injected_line_weights(self):
        e = [-70, -45, -15, 0, 20, 55]
        for v in range(3):
            distances = []
            for t in range(6):
                i, j = 1 + (t+v) % 4, 4 - (2*t+v) % 3
                # The central A sample is masked at t=2. At t=3 only one B bin is valid.
                a = fmean(e[i-1:i+2:2]) if t == 2 else (e[i-1] + 3*e[i] + e[i+1])/5
                b = (5*e[j-1] + 17*e[j] + 5*e[j+1])/27
                distances.append(b - a)
            zero = fmean((distances[1], distances[4]))
            self.check(scenario(2, v), [x-zero if t != 3 else None for t, x in enumerate(distances)])

    def test_mdc_crossings_in_physical_axis_units(self):
        # E.g. the first peak has crossings at 106 + 2/3 and -74. A missing
        # neighbour and a maximum at the scan boundary must not be extrapolated.
        for v, reference in enumerate((
            [542/3, 995/6, None, None, 260],
            [607/3, 635/3, None, None, 310],
            [1249/9, 1195/6, None, None, 260],
        )):
            self.check(scenario(3, v), reference)

    def test_dark_interpolation_then_quadrature(self):
        for v in range(3):
            case = scenario(4, v)
            ref = []
            for f, dark_mix in enumerate(((1, 0, 0), (.5, .5, 0), (0, 1, 0), (0, 5/8, 3/8), (0, 0, 1))):
                # The missing central sample at f=3 cuts out both adjacent intervals.
                weights = [35, 35, 0, 45, 45] if f == 3 else [35, 70, 55, 65, 45]
                area = 0
                for row_id, weight in enumerate(weights):
                    if weight:
                        r = case["data"][f][row_id]
                        mean = fmean(x for x in r[:3] if x is not None and x < 90)
                        dark = sum(case["data"][2*j][row_id][3]*q for j, q in enumerate(dark_mix))
                        area += (mean - dark)*weight/2
                ref.append(area)
            self.check(case, ref + [None])

    def test_polarization_equal_pair_weights(self):
        for v in range(3):
            case = scenario(5, v)
            ref = []
            for direction, frame in zip((1, -1, -1, 1, -1), case["data"]):
                fractions = []
                for distance in (1, 2, 3):
                    left = right = count = 0
                    for row in frame[:-1]:
                        l, r, dark = row[3-distance], row[3+distance], row[3]
                        if None in (l, r, dark) or min(l, r) <= dark:
                            continue
                        count += 1
                        left += l - dark
                        right += r - dark
                    if count >= 2:
                        fractions.append(right/(left + right))
                ref.append(100 * direction * (2*fmean(fractions)-1) if len(fractions) >= 2 else None)
            self.check(case, ref)

    def test_dispersion_centered_least_squares_fit(self):
        energies = [.055, .025, .010, -.020, -.065, -.090]
        squares = [x*x for x in (-.18, -.09, 0., .06, .15)]
        for v in range(3):
            ref = []
            for t in range(5):
                if t == 2:  # left half eliminated
                    ref.append(None)
                    continue
                which = [0, 1, 3, 4] if t == 4 else [0, 1, 2, 3, 4]
                centers = [min(5, base + (t + v*(j+1)) % 3) for j, base in enumerate((3, 1, 0, 1, 3))]
                if t == 0:
                    centers[1] += 1  # lower-energy member of an equal-height doublet
                x = [squares[j] for j in which]
                y = [energies[centers[j]] for j in which]
                offsets = [k2 - fmean(x) for k2 in x]
                ref.append(sum(a*b for a, b in zip(offsets, y)) / sum(a*a for a in offsets))
            self.check(scenario(6, v), ref)

    def test_fermi_intersections_and_tied_sample_peak(self):
        for v, reference in enumerate((
            [-50/3, 60/11, None, 40/3, -70/3],
            [-20/3, 25, None, 25/3, -5/3],
            [25/3, -305/11, None, 15, 40/3],
        )):
            self.check(scenario(7, v), reference)

    def test_delay_derivative_with_intersected_mask(self):
        for v in range(3):
            case = scenario(8, v)
            valid = [{(i, j): x-row[3] for i, row in enumerate(frame[:2])
                      for j, x in enumerate(row[:3]) if x is not None and x < 90} for frame in case["data"]]
            order = [1, 4, 2, 5, 0, 3, 6]
            intervals = [60, 60, 20, 35, 75, 80]
            ref = [None] * 7
            for pos in range(1, 6):
                a, b, c = [valid[i] for i in order[pos-1:pos+2]]
                mask = a.keys() & b.keys() & c.keys()
                h, d = intervals[pos-1:pos+1]
                if len(mask) >= 4:
                    ref[order[pos]] = fmean((d*(b[p]-a[p])/h + h*(c[p]-b[p])/d)/(h+d) for p in mask)
            self.check(case, ref)

    def test_reorder_track_and_reset(self):
        # The highest signal is not necessarily on the tracked branch.
        for v, by_time in enumerate((
            [0, -20, -55, None, None, -55],
            [0, 20, 55, 55, None, -20],
            [-55, -20, -55, None, None, -55],
        )):
            self.check(scenario(9, v), [by_time[p] for p in (3, 0, 2, 5, 1, 4)])

    def test_cut_at_precomputed_fractional_rows(self):
        # Location along the energy grid and twice the trapezoidal widths
        # on the common momentum grid. A gap must not get quadrature weight.
        grid = (
            ([.2, .8, 1, 1.4, 1.8], [9, 22, 20, 18, 11]),
            ([.8, 1.4, 1.6, 2, 2+2/7], [9, 22, 20, 18, 11]),
            ([1.2, 1.8, 2, 2+2/7, 2+4/7], [9, 9, 0, 11, 11]),
            ([], []),
            ([2+1/7, 2+4/7, 2+5/7, 3], [9, 22, 20, 7]),
        )
        for v in range(3):
            case = scenario(10, v)
            ref = []
            for (locations, weights), frame in zip(grid, case["data"]):
                total = 0.
                for j, (idx, w) in enumerate(zip(locations, weights)):
                    if not w:
                        continue
                    frac = idx - int(idx)
                    lower, upper = frame[int(idx)], frame[math.ceil(idx)]
                    total += w*((1-frac)*(lower[j]-lower[5]) + frac*(upper[j]-upper[5]))
                ref.append(total/sum(weights) if weights else None)
            self.check(case, ref)
