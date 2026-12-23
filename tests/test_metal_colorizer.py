"""The Metal colorizer must reproduce the consensus colorizer's arithmetic.

An independent float32 NumPy implementation of the three kernels (depth buffer,
top-3 consensus, resolve) is run on a synthetic scene and compared with the GPU
output.  Hardware bilinear filtering uses fixed-point weights, so a colour channel
may differ by one level.
"""
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

from raven_app.vulkan_engine import colorize_views, get_vulkan_bin

F = np.float32
GRID = 960


def project(points, R, C, params, size, view_time, window):
    w, h = size
    fx, fy, cx, cy, k1, k2, p1, p2, k3, k4, sx1, sy1 = [F(v) for v in params]
    P = (points[:, :3] - C.astype(F)) @ R.astype(F).T
    ok = P[:, 2] > F(0.15)
    if window > 0:
        ok &= np.abs(points[:, 3] - F(view_time)) <= F(window)
    z = np.where(ok, P[:, 2], F(1))
    d = np.sqrt((P * P).sum(axis=1, dtype=F))
    x, y = P[:, 0] / z, P[:, 1] / z
    r = np.maximum(np.sqrt(x * x + y * y), F(1e-8))
    if sy1 < -997:
        rd2 = x * x + y * y
        radial = 1 + rd2 * (k1 + rd2 * (k2 + rd2 * (k3 + rd2 * k4)))
        xp = x * radial + 2 * p1 * x * y + p2 * (rd2 + 2 * x * x)
        yp = y * radial + p1 * (rd2 + 2 * y * y) + 2 * p2 * x * y
        max_radius = F(np.hypot(w * .5, h * .5))
    else:
        th = np.arctan(r)
        th2 = th * th
        thd = th * (1 + k1 * th2 + k2 * th2 * th2 + k3 * th2 * th2 * th2 + k4 * th2 * th2 * th2 * th2)
        xd, yd = x * (th / r), y * (th / r)
        rd2 = xd * xd + yd * yd
        ratio = np.where(th > 1e-8, thd / th, F(1))
        xp = xd * ratio + 2 * p1 * xd * yd + p2 * (rd2 + 2 * xd * xd) + sx1 * rd2
        yp = yd * ratio + p1 * (rd2 + 2 * yd * yd) + 2 * p2 * xd * yd + sy1 * rd2
        max_radius = F(1620 * min(w, h) / 3840)
    u, v = (fx * xp + cx).astype(F), (fy * yp + cy).astype(F)
    r_px = np.sqrt((u - cx) ** 2 + (v - cy) ** 2).astype(F)
    ok &= (r_px < max_radius) & (u >= 0) & (u < w - 1) & (v >= 0) & (v < h - 1)
    return ok, u, v, d.astype(F), r_px, max_radius


def linear(c):
    return np.where(c <= 0.04045, c / 12.92, ((np.maximum(c, 0) + 0.055) / 1.055) ** 2.4)


def srgb(c):
    c = np.maximum(c, 0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


def reference(points, views, images, view_times=None, window=0.0, ranks=None, time_scale=1.0, gains=None, covered=None):
    """ranks: the rules for a moving scanner (RVS jobs); gains: natural log of each photo's brightness;
    covered: the cells of each photo with something in front of the scene."""
    n = len(points)
    scores, colors, count = np.zeros((n, 3), F), np.zeros((n, 3), np.uint32), np.zeros(n, F)
    for index, (_, R, C, params) in enumerate(views):
        image = images[index].astype(F) / F(255)
        h, w = image.shape[:2]
        gate = (view_times[index], window) if view_times is not None else (0.0, 0.0)
        ok, u, v, d, r_px, max_radius = project(points, R, C, params, (w, h), *gate)
        sx, sy = F(w / GRID), F(h / GRID)
        ug = np.clip(np.floor(u / sx), 0, GRID - 1).astype(np.int64)
        vg = np.clip(np.floor(v / sy), 0, GRID - 1).astype(np.int64)
        depth = np.full(GRID * GRID, 0xffffffff, np.uint32)
        fixed = np.clip(d * F(1000), 0, 4294967000).astype(np.uint32)
        np.minimum.at(depth, (vg * GRID + ug)[ok], fixed[ok])
        padded = np.full((GRID + 2, GRID + 2), 0xffffffff, np.uint32)
        padded[1:-1, 1:-1] = depth.reshape(GRID, GRID)
        cells = np.stack([padded[vg + dy, ug + dx] for dy in range(3) for dx in range(3)], axis=1)
        nearest = cells.min(axis=1)
        nearest_d = nearest.astype(F) / F(1000)
        visible = ok & (nearest != 0xffffffff) & (d <= nearest_d + np.maximum(F(0.03), F(0.01) * nearest_d))
        norm_r = r_px / max_radius
        score = ((1 - F(0.5) * norm_r * norm_r) / np.power(np.maximum(d, F(0.5)), F(1.5))).astype(F)
        if ranks is not None:
            # hidden by the plain test, but the depth of the neighbouring cells says the surface slopes
            depths = np.where(cells == 0xffffffff, F(1e9), cells.astype(F) / F(1000))
            centre = depths[:, 4]
            across = np.minimum(abs(centre - depths[:, 3]), abs(depths[:, 5] - centre))
            down = np.minimum(abs(centre - depths[:, 1]), abs(depths[:, 7] - centre))
            slope = np.where(across < 1e8, across, 0) + np.where(down < 1e8, down, 0)
            allowed = np.maximum(F(0.03), F(0.01) * np.minimum(centre, d)) + slope
            second = ok & ~visible & (nearest != 0xffffffff) & (d <= centre + allowed) & (nearest_d >= centre - allowed - slope)
            late = (points[:, 3] - F(view_times[index])) / F(time_scale)
            chance = np.where(second, 1e-12, 1)
            if covered is not None:
                row, column = np.clip(v * 24 / h, 0, 23).astype(int), np.clip(u * 32 / w, 0, 31).astype(int)
                chance[covered[index][row, column]] = 1e-17
            score = (score * chance * F(ranks[index]) / (1 + late * late)).astype(F)
            visible = visible | second
        take = visible & (score > scores.min(axis=1))
        idx = np.flatnonzero(take)
        x0, y0 = np.floor(u[idx]).astype(np.int64), np.floor(v[idx]).astype(np.int64)
        fx_, fy_ = (u[idx] - x0)[:, None], (v[idx] - y0)[:, None]
        rgb = (image[y0, x0] * (1 - fx_) * (1 - fy_) + image[y0, x0 + 1] * fx_ * (1 - fy_) +
               image[y0 + 1, x0] * (1 - fx_) * fy_ + image[y0 + 1, x0 + 1] * fx_ * fy_)
        if ranks is not None:
            brightest, darkest = rgb.max(axis=1), rgb.min(axis=1)             # overexposed, or glare
            score[idx] *= np.where((brightest >= 0.98) | ((brightest >= 0.9) & (darkest <= 0.012)), F(1e-5), F(1))
            still = score[idx] > scores[idx].min(axis=1)
            idx, rgb = idx[still], rgb[still]
        if gains is not None:
            limit = 1.6 if ranks is not None else np.log(2)
            rgb = srgb(linear(rgb) * np.exp(-np.clip(gains[index], -limit, limit))) + 0.002 / 255
        rgb8 = np.clip(rgb * 255, 0, 255).astype(np.uint32)
        packed = rgb8[:, 0] | (rgb8[:, 1] << 8) | (rgb8[:, 2] << 16)
        s = scores[idx]
        slot = np.where((s[:, 0] <= s[:, 1]) & (s[:, 0] <= s[:, 2]), 0,
                        np.where((s[:, 1] <= s[:, 0]) & (s[:, 1] <= s[:, 2]), 1, 2))
        scores[idx, slot], colors[idx, slot] = score[idx], packed
        count[idx] += 1

    unpacked = np.stack([colors & 0xff, (colors >> 8) & 0xff, (colors >> 16) & 0xff], axis=2).astype(F)
    valid = (scores > 0) & (scores >= F(1e-4) * scores.max(axis=1, keepdims=True))
    out = np.full((n, 3), 180, F)
    for i in range(n):
        live = np.flatnonzero(valid[i])
        if len(live) == 1:
            out[i] = unpacked[i, live[0]]
        elif len(live) == 2:
            c1, c2, w1, w2 = unpacked[i, live[0]], unpacked[i, live[1]], scores[i, live[0]], scores[i, live[1]]
            out[i] = (c1 if w1 >= w2 else c2) if np.linalg.norm(c1 - c2) >= 45 else (w1 * c1 + w2 * c2) / (w1 + w2)
        elif len(live) == 3:
            c, s = unpacked[i], scores[i]
            keep = np.linalg.norm(c - np.median(c, axis=0), axis=1) < 45
            out[i] = (s[keep, None] * c[keep]).sum(axis=0) / s[keep].sum() if s[keep].sum() > 0 else c[
                1 if (s[1] > s[0] and s[1] >= s[2]) else 2 if (s[2] > s[0] and s[2] > s[1]) else 0]
    return np.rint(np.clip(out, 0, 255)).astype(np.uint8)


def scene(seed=7, n=60000, floor=False):
    rng = np.random.default_rng(seed)
    wall = np.column_stack([rng.uniform(-4, 4, n // 2), rng.uniform(-3, 3, n // 2), np.full(n // 2, 6.0)])
    box = np.column_stack([rng.uniform(-1, 1, n // 2), rng.uniform(-1, 1, n // 2), rng.uniform(2.5, 3.0, n // 2)])
    points = np.vstack([wall, box])
    if floor:  # seen at a grazing angle, as the floor beside a scanner is
        points = np.vstack([points, np.column_stack([rng.uniform(-3, 3, n), np.full(n, 0.35), rng.uniform(0.5, 6, n)])])
    times = np.sort(rng.uniform(0, 20, len(points)))
    yy, xx = np.mgrid[0:480, 0:640]
    views, images, view_times = [], [], []
    for i, (cx_, yaw) in enumerate([(-1.0, 0.10), (-0.3, 0.03), (0.4, -0.04), (1.1, -0.10), (0.0, 0.0)]):
        R = np.array([[np.cos(yaw), 0, -np.sin(yaw)], [0, 1, 0], [np.sin(yaw), 0, np.cos(yaw)]])
        fisheye = [300, 300, 320, 240, -0.03, 0.004, 0, 0, 0.002, -0.0005, 0, 0]
        pinhole = [520, 520, 320, 240, 0.05, -0.01, 0, 0, 0, 0, 0, -999]
        image = np.stack([(xx * 0.3 + 20 * i) % 256, (yy * 0.4 + 30) % 256, ((xx + yy) * 0.2 + 15 * i) % 256], axis=2)
        views.append([None, R, np.array([cx_, 0.0, 0.0]), pinhole if i == 4 else fisheye])
        images.append(np.clip(image, 0, 255).astype(np.uint8))
        view_times.append(2.0 + 4.0 * i)
    return points, times, views, images, view_times


@unittest.skipUnless(sys.platform == 'darwin' and get_vulkan_bin().is_file(), 'Metal colorizer not built')
class MetalColorizerTest(unittest.TestCase):
    def run_case(self, timed, moving=False):
        from PIL import Image
        points, times, views, images, view_times = scene(floor=moving)
        rules = {}
        if moving:
            images[1][200:300, 250:400] = 255                       # a burnt-out window
            images[2][240:340, 200:330] = 240, 190, 0               # the glow of a lamp
            ranks, gains = [1.0, 0.8, 0.3, 1.0, 0.6], np.array([[0.2, 0.1, 0], [-0.3] * 3, [1.2] * 3, [2.5] * 3, [0] * 3])
            covered = np.random.default_rng(3).random((5, 24, 32)) < 0.3
            rules = dict(ranks=ranks, time_scale=1.5, gains=gains, covered=covered)
        with tempfile.TemporaryDirectory() as tmp:
            for i, image in enumerate(images):
                views[i][0] = Path(tmp) / f'view{i}.png'
                Image.fromarray(image).save(views[i][0])
            kwargs = dict(point_times=times, view_times=view_times, time_window=5.0) if timed else {}
            if moving:
                kwargs.update(view_ranks=ranks, time_scale=1.5, view_covered=covered, images_dir=tmp,
                              photometric={f'view{i}.png': {'log_gain': gain.tolist()} for i, gain in enumerate(gains)})
            gpu = colorize_views(points, [tuple(v) for v in views], tmp, **kwargs)
        self.assertIsNotNone(gpu)
        packed = np.zeros((len(points), 4), F)
        packed[:, :3] = points - points[0]
        centred = [(p, R, C - points[0], params) for p, R, C, params in views]
        if timed:
            packed[:, 3] = times - times.min()
            cpu = reference(packed, centred, images, [t - times.min() for t in view_times], 5.0, **rules)
        else:
            cpu = reference(packed, centred, images)
        coloured_gpu, coloured_cpu = np.any(gpu != 180, axis=1), np.any(cpu != 180, axis=1)
        self.assertGreater(coloured_cpu.mean(), 0.2)
        self.assertGreater((coloured_gpu == coloured_cpu).mean(), 0.999)
        difference = np.abs(gpu.astype(int) - cpu.astype(int)).max(axis=1)
        self.assertGreater((difference <= 1).mean(), 0.995)
        self.assertLess(difference.mean(), 0.6)
        self.assertFalse(np.any(~gpu.any(axis=1) & (cpu.max(axis=1) > 1)))     # no point turns black by itself
        return gpu, points

    def test_matches_reference(self):
        self.run_case(timed=False)

    def test_time_gated_matches_reference(self):
        self.run_case(timed=True)

    def test_moving_scanner_matches_reference(self):
        """Second chance for sloping surfaces, time and steadiness ranks, burnt-out pixels, glare, covered parts, brightness."""
        moving, points = self.run_case(timed=True, moving=True)
        self.assertGreater(np.any(moving != 180, axis=1).mean(), 0.5)

    def test_view_ranks_need_times(self):
        with self.assertRaisesRegex(ValueError, 'view_ranks'):
            colorize_views(np.zeros((3, 3)), [], '.', view_ranks=[])

    def test_covered_cells_need_the_right_shape(self):
        view = ('photo.jpg', np.eye(3), np.zeros(3), np.zeros(12))
        with self.assertRaisesRegex(ValueError, 'view_covered'):
            colorize_views(np.zeros((3, 3)), [view], '.', view_covered=np.ones((1, 24, 32)))      # no view_ranks
        with self.assertRaisesRegex(ValueError, 'view_covered'):
            colorize_views(np.zeros((3, 3)), [view], '.', point_times=np.zeros(3), view_times=[0], time_window=1.0,
                           view_ranks=[1], view_covered=np.ones((1, 32, 24)))


if __name__ == '__main__':
    unittest.main()
