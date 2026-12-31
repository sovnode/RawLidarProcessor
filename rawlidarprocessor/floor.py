"""Find the floor that was walked on, so the export can level the cloud on it and put Z = 0 there.

The export engine looks for the fullest thin horizontal slice in the lower half of a cloud. When the map leans by a
degree or two no slice holds the floor, and a table top or a piece of the ceiling can win. The path says where to
look: the scanner is carried at about the same height, so heights measured from the path show the floor as one clear
layer, however much the map leans.

Some floors do slope: a ramp, a dock, a yard. So the walls, ceilings and other flat surfaces first say which way is up,
and only a floor that agrees with them within a degree levels the cloud.
"""
from pathlib import Path

import numpy as np

SAMPLE = 2_500_000  # points looked at, spread evenly over the cloud
REACH_M = 4.0  # floor this close to the path, sideways
BELOW_M = (0.3, 3.0)  # how far under the scanner the floor can be
MAX_TILT_DEG = 15.0
CELL_M = 0.2  # floor is counted in squares of this size, so a spot scanned for a long time weighs no more
NEAR_M = 0.03  # a square belongs to a floor plane when it is this close to it
FLAT_M = 0.045  # a wall fills the 12 cm looked at evenly, so its middle half is 6 cm
MIN_AREA_M2, MIN_SHARE = 4.0, 0.1  # and this share of all the squares seen near the path
PATCH_M, MIN_PATCHES = 0.4, 60  # flat pieces of wall, floor and ceiling that show which way is up
SLOPE_DEG = 1.0  # a floor further than this from level is a ramp


def read_ply(path, sample=SAMPLE):
    """Evenly spread points (float64) of a cloud written by the colour step or cloud_refine."""
    with open(path, 'rb') as stream:
        head = stream.read(4096)
    end = head.find(b'end_header\n')
    lines = head[:max(end, 0)].decode('ascii', 'replace').split('\n')
    names = [line.split()[1:] for line in lines if line.startswith('property ')]
    if end < 0 or 'format binary_little_endian 1.0' not in lines or names != [
            ['float', 'x'], ['float', 'y'], ['float', 'z'], ['uchar', 'red'], ['uchar', 'green'], ['uchar', 'blue']]:
        raise ValueError(f'{path} is not a cloud written by the colour step')
    count = next(int(line.split()[2]) for line in lines if line.startswith('element vertex '))
    vertex = np.dtype([('at', '<f4', 3), ('rgb', 'u1', 3)])
    if not count:
        return np.empty((0, 3))
    points = np.memmap(path, vertex, 'r', offset=end + len(b'end_header\n'), shape=(count,))
    points = np.asarray(points[::max(1, count // sample)]['at'], float)
    return points[np.isfinite(points).all(axis=1)]


def read_path(slam_dir):
    """Scanner positions of a map folder, or None. The path and the map are in the same coordinates."""
    paths = sorted((Path(slam_dir) / 'result').glob('*.txt'))
    if len(paths) != 1:
        return None
    path = np.loadtxt(paths[0], ndmin=2)
    return path[:, 1:4] if path.shape[0] and path.shape[1] >= 4 else None


def _squares(points, height):
    """One point per CELL_M square that is flat: the one of median height. The foot of a wall is not flat."""
    key = np.floor(points[:, :2] / CELL_M).astype(np.int64)
    key -= key.min(axis=0)
    key = key[:, 0] * (key[:, 1].max() + 1) + key[:, 1]
    order = np.lexsort((height, key))
    starts = np.flatnonzero(np.r_[True, np.diff(key[order]) != 0])
    counts = np.diff(np.r_[starts, len(key)])
    sorted_height = height[order]
    half = sorted_height[starts + 3 * counts // 4] - sorted_height[starts + counts // 4]  # the middle half lies in this
    keep = (counts >= 4) & (half < FLAT_M)
    return points[order[starts + counts // 2]][keep]


def _plane(points, weight=None):
    weight = np.ones(len(points)) if weight is None else weight
    root = np.sqrt(weight)[:, None]
    middle = points[:, :2].mean(axis=0)  # far from the origin the fit would lose digits
    a, b, c = np.linalg.lstsq(np.c_[points[:, :2] - middle, np.ones(len(points))] * root,
                              points[:, 2] * root[:, 0], rcond=None)[0]
    return np.array([a, b, c - a * middle[0] - b * middle[1]])


def _off(plane, points):
    return points[:, 2] - points[:, :2] @ plane[:2] - plane[2]


def up_direction(points):
    """Up in the cloud's coordinates, as upright walls and level ceilings, floors and tops show it; None if unclear."""
    if len(points) < 1000:
        return None
    key = np.floor(points / PATCH_M).astype(np.int64)
    key -= key.min(axis=0)
    size = key.max(axis=0) + 1
    key = (key[:, 0] * size[1] + key[:, 1]) * size[2] + key[:, 2]
    order = np.argsort(key, kind='stable')
    points, starts = points[order], np.flatnonzero(np.r_[True, np.diff(key[order]) != 0])
    counts = np.diff(np.r_[starts, len(points)])
    off = points - np.repeat(np.add.reduceat(points, starts) / counts[:, None], counts, axis=0)
    spread = np.stack([np.add.reduceat(off[:, i] * off[:, j], starts) / counts for i in range(3) for j in range(3)],
                      axis=1).reshape(-1, 3, 3)[counts >= 40]
    if not len(spread):
        return None
    sizes, axes = np.linalg.eigh(spread)
    flat = (sizes[:, 0] < 0.012 ** 2) & (sizes[:, 1] > 0.07 ** 2)  # thin, and wide both ways: no pipes, no edges
    normals = axes[flat][:, :, 0]
    up = np.array([0.0, 0.0, 1.0])
    for scale in np.r_[np.geomspace(0.1, 0.01, 12), np.full(12, 0.01)]:
        along = normals @ up
        wall, level = np.abs(along) < 0.26, np.abs(along) > 0.966  # within 15 degrees
        if np.count_nonzero(wall | level) < MIN_PATCHES:
            return None
        walls, levels = normals[wall], normals[level]
        by_wall = 1 / (1 + (along[wall] / scale) ** 2) ** 2
        by_level = 1 / (1 + np.maximum(0, 1 - along[level] ** 2) / scale ** 2) ** 2
        lean = ((walls * by_wall[:, None]).T @ walls + by_level.sum() * np.eye(3)
                - (levels * by_level[:, None]).T @ levels)
        up = np.linalg.eigh(lean)[1][:, 0]
        up = up if up[2] > 0 else -up
    return up if up[2] > np.cos(np.radians(MAX_TILT_DEG)) else None


def _lean(plane, up):
    """Degrees between a plane's upright and up; plane may be one or many rows."""
    a, b = plane[..., 0], plane[..., 1]
    return np.degrees(np.arccos(np.clip((up[2] - a * up[0] - b * up[1]) / np.sqrt(a * a + b * b + 1), -1, 1)))


def find(points, path, seed=0):
    """The floor as z = a x + b y + c in the cloud's own coordinates, with figures about it; None if not clear."""
    if path is None or len(points) < 1000:
        return None
    from scipy.spatial import cKDTree
    up = up_direction(points)
    known, allowed = up is not None, SLOPE_DEG if up is not None else MAX_TILT_DEG
    up = up if known else np.array([0.0, 0.0, 1.0])
    steps = path[np.r_[True, np.diff(np.floor(path[:, :2] / 0.1), axis=0).any(axis=1)]]
    away, nearest = cKDTree(steps[:, :2]).query(points[:, :2], distance_upper_bound=REACH_M, workers=-1)
    near = np.isfinite(away)
    points, under = points[near], steps[nearest[near], 2] - points[near, 2]
    seen = len(np.unique(np.floor(points[:, :2] / CELL_M), axis=0)) * CELL_M ** 2
    band = (under > BELOW_M[0]) & (under < BELOW_M[1])
    points, under = points[band], under[band]
    if len(points) < 1000:
        return None

    # The layer under the path that covers the most squares. It is 30 cm thick: a hand does not hold still.
    layers = np.arange(BELOW_M[0], BELOW_M[1] - 0.25, 0.05)
    area = [len(np.unique(np.floor(points[(under >= top) & (under < top + 0.3), :2] / CELL_M), axis=0)) for top in layers]
    top = layers[int(np.argmax(area))]
    layer = (under > top - 0.15) & (under < top + 0.45)
    squares = _squares(points[layer], points[layer, 2])
    if len(squares) * CELL_M ** 2 < MIN_AREA_M2:
        return None

    # Planes through three squares, and level ones through one square: keep the one most squares lie on.
    random, best, most = np.random.default_rng(seed), None, 0
    three = squares[random.integers(0, len(squares), (4000, 3))]
    across = np.cross(three[:, 1] - three[:, 0], three[:, 2] - three[:, 0])
    three, across = three[np.abs(across[:, 2]) > 0.5], across[np.abs(across[:, 2]) > 0.5]  # not close together or in a line
    slopes = -across[:, :2] / across[:, 2:]
    one = squares[random.integers(0, len(squares), 400)]
    slopes = np.r_[slopes, np.tile(-up[:2] / up[2], (len(one), 1))]
    through = np.r_[three[:, 0], one]
    planes = np.c_[slopes, through[:, 2] - (slopes * through[:, :2]).sum(axis=1)]
    for plane in planes[_lean(planes, up) <= allowed]:
        on = np.count_nonzero(np.abs(_off(plane, squares)) < NEAR_M)
        if on > most:
            best, most = plane, on
    if best is None:
        return None

    # Settle it on every point near that plane, not only those of the first layer; far-off squares lose their say.
    first = best
    for reach in (0.10, 0.08, 0.06, 0.06):
        close = np.abs(_off(best, points)) < reach
        floor = _squares(points[close], points[close, 2])
        for _ in range(5):
            best = _plane(floor, 1 / (1 + (_off(best, floor) / 0.015) ** 2) ** 2)
    if _lean(best, up) > allowed * 1.25:  # it slid onto a slope: keep the level it started from
        best = first
        close = np.abs(_off(best, points)) < 0.06
        floor = _squares(points[close], points[close, 2])
    off = _off(best, floor)
    on = np.abs(off) < NEAR_M
    square_m = float(np.count_nonzero(on) * CELL_M ** 2)
    tilt = float(np.degrees(np.arctan(np.hypot(best[0], best[1]))))
    if square_m < max(MIN_AREA_M2, MIN_SHARE * seen) or tilt > MAX_TILT_DEG:
        return None
    height = steps[:, 2] - steps[:, :2] @ best[:2] - best[2]
    return {'plane': [float(v) for v in best], 'tilt_deg': round(tilt, 3), 'area_m2': round(square_m, 1),
            'share_seen': round(square_m / seen, 2),
            'spread_mm': round(float(1000 * np.sqrt(np.mean(off[on] ** 2))), 1),
            'scanner_height_m': round(float(np.median(height)), 2),
            'off_walls_deg': round(float(_lean(best, up)), 2) if known else None}
