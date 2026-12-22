"""Optional clean-up of the coloured cloud before export: steam filter, noise filter, thinning, smoothing.

All are off by default. RayStudio does the last three on every scan; here they are choices.

    drop_steam(points, intensity, times, level)   mask of the points to keep
    drop_noise(points, level)         mask of the points to keep
    thin(points, rgb, spacing_m)      keep one measured point per cube of spacing_m
    smooth(points, cancel=None)       move points on flat surfaces onto their local plane
    refine(ply_in, ply_out, settings, progress=None, cancel=None) -> summary dict

They run in that order, so both filters always judge the full-density cloud.

The steam filter removes steam, smoke and dust: it returns almost no light, and it drifts, so each
spot in the air is hit during a few seconds only. A point goes only when both hold around it.

The filter only removes points: stray ones with (almost) nothing around them, and at the higher
levels small clumps floating free of everything else. Thinning keeps real measured points (the
one nearest each cube's centre), it does not average them, so colours stay as the cameras saw
them. Smoothing fits planes and moves each point onto them only where the surface is flat, by
a limited distance, so edges, corners, pipes and cables keep their shape.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import time
from pathlib import Path

import numpy as np

from .settings import THIN_CHOICES_CM  # noqa: F401  (offered in the window, centimetres, 0 = off)


@dataclass(frozen=True)
class NoiseLevel:
    neighbours: int      # drop points with fewer other points than this in the 15 cm block around them
    clump: int           # drop free-floating clumps with fewer points than this (0 = keep all)


#: 'light' follows RayStudio, which dropped every point that had no neighbour within 10 cm in its
#: cloud of half this density (measured on its before and after clouds of the same scan)
NOISE_LEVELS = {
    'light': NoiseLevel(2, 0),
    'standard': NoiseLevel(5, 50),
    'strong': NoiseLevel(15, 500),
}
NOISE_CELL_M = 0.05


@dataclass(frozen=True)
class SteamLevel:
    intensity: float     # mean laser return (0..255) around the point is below this ...
    seconds: int         # ... and no cube there was hit in more than this many separate seconds


#: tuned on one plume over a yard: gentle took 93% of it, standard 99%
STEAM_LEVELS = {'gentle': SteamLevel(6.0, 3), 'standard': SteamLevel(6.0, 5)}
STEAM_CELL_M = 0.10       # judged over the 30 cm block around each point
CLUMP_CELL_M = 0.10


@dataclass(frozen=True)
class SmoothLevel:
    support_m: float     # planes are fitted on a support cloud thinned to this spacing ...
    neighbours: int      # ... from this many support neighbours
    flat_full: float     # smallest spread / total below this: flat, full move
    flat_none: float     # above this: edge or corner, no move; in between the move fades out
    max_move_m: float    # never move a point further than this from where it was measured
    passes: int
    curved: bool         # fit gently curved surfaces to averaged support points instead of planes to
                         # measured ones: cleaner, and pipes and tanks keep their radius


SMOOTH_LEVELS = {
    'gentle': SmoothLevel(0.025, 24, 0.12, 0.25, 0.02, 1, False),
    'standard': SmoothLevel(0.025, 32, 0.12, 0.25, 0.02, 1, True),
    'strong': SmoothLevel(0.025, 40, 0.16, 0.30, 0.03, 2, True),
}
#: each point is moved by the planes of this many nearby support points, blended
SMOOTH_PLANES_PER_POINT = 4
CHUNK = 100_000           # points per task; small, so all cores together stay within a few hundred MB
SURFACE_CHUNK = 25_000


class Cancelled(Exception):
    pass


def _in_parallel(work, count, size, threads, cancel=None, progress=None):
    """Call work(slice) for every size-long part of range(count) on several threads.

    NumPy and the KD-tree release Python's lock, so this uses all cores; each part writes only
    its own rows, so the result does not depend on the number of threads.
    """
    pool = ThreadPoolExecutor(max_workers=threads or min(os.cpu_count() or 4, 16))
    try:
        parts = [slice(start, min(start + size, count)) for start in range(0, count, size)]
        for part, _ in zip(parts, pool.map(work, parts)):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if progress:
                progress(part.stop / count)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def read_ply(path):
    """The xyz float32 + rgb uint8 PLY that the colour step writes."""
    with open(path, 'rb') as stream:
        header = b''
        while not header.endswith(b'end_header\n'):
            line = stream.readline()
            if not line:
                raise ValueError(f'{path} has no PLY header')
            header += line
        count = int(header.split(b'element vertex ')[1].split(b'\n')[0])
        dtype = [('x', '<f4'), ('y', '<f4'), ('z', '<f4'), ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')]
        vertex = np.fromfile(stream, dtype=dtype, count=count)
    points = np.stack([vertex['x'], vertex['y'], vertex['z']], axis=1)
    rgb = np.stack([vertex['red'], vertex['green'], vertex['blue']], axis=1)
    return points, rgb


def thin(points, rgb, spacing_m):
    """Keep the measured point nearest the centre of each spacing_m cube."""
    if spacing_m <= 0 or len(points) == 0:
        return points, rgb
    lowest = points.min(axis=0)
    cell = np.floor((points - lowest) / spacing_m).astype(np.int64)
    size = cell.max(axis=0) + 1
    key = (cell[:, 0] * size[1] + cell[:, 1]) * size[2] + cell[:, 2]
    offset = points - lowest - (cell + 0.5) * spacing_m
    distance = np.einsum('ij,ij->i', offset, offset)
    order = np.lexsort((distance, key))
    first = np.ones(len(order), dtype=bool)
    first[1:] = key[order][1:] != key[order][:-1]
    keep = np.sort(order[first])
    return points[keep], rgb[keep]


def _cells(points, size_m):
    """Occupied cubes as sorted keys; returns (keys, strides, cube of each point, points per cube)."""
    lowest = points.min(axis=0).astype(np.float64)
    span = np.floor((points.max(axis=0) - lowest) / size_m).astype(np.int64) + 3  # one empty cube all round
    strides = np.array([span[1] * span[2], span[2], 1], dtype=np.int64)
    key = np.empty(len(points), dtype=np.int64)
    for start in range(0, len(points), CHUNK):
        cube = np.floor((points[start:start + CHUNK] - lowest) / size_m).astype(np.int64) + 1
        key[start:start + CHUNK] = cube @ strides
    keys, cube_of_point, count = np.unique(key, return_inverse=True, return_counts=True)
    return keys, strides, cube_of_point.astype(np.int32), count


def _neighbour_cubes(keys, strides, both_ways):
    """Yield (from, to) index pairs of occupied cubes that touch; each pair once unless both_ways."""
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                offset = int(np.dot((dx, dy, dz), strides))
                if offset == 0 or (offset < 0 and not both_ways):
                    continue
                at = np.minimum(np.searchsorted(keys, keys + offset), len(keys) - 1)
                hit = np.flatnonzero(keys[at] == keys + offset)
                yield hit, at[hit]


def drop_steam(points, intensity, times, level, cancel=None):
    """Mask of the points to keep: False where the surroundings are both very dim and briefly seen.

    times are the scan times in seconds, in ascending order, one per point.
    """
    rule = STEAM_LEVELS[level]
    if len(points) == 0:
        return np.ones(0, dtype=bool), {'steam_points': 0}
    keys, strides, cube, count = _cells(points, STEAM_CELL_M)
    light = np.bincount(cube, weights=np.nan_to_num(intensity), minlength=len(keys))
    second = np.floor(times - times[0]).astype(np.int64)
    edges = np.concatenate([[0], np.flatnonzero(np.diff(second)) + 1, [len(points)]])
    seconds = np.zeros(len(keys), dtype=np.int64)
    for start, end in zip(edges[:-1], edges[1:]):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        seconds[np.unique(cube[start:end])] += 1
    around, light_around, longest = count.astype(np.int64), light.copy(), seconds.copy()
    for source, target in _neighbour_cubes(keys, strides, both_ways=True):
        around[source] += count[target]
        light_around[source] += light[target]
        longest[source] = np.maximum(longest[source], seconds[target])
    steam = (light_around < rule.intensity * around) & (longest <= rule.seconds)
    keep = ~steam[cube]
    return keep, {'steam_points': int(len(keep) - keep.sum())}


def _laser_returns(slam_dir, points):
    """Intensity and scan time of every point of the coloured cloud, from the map it was made from."""
    from raven_app.time_gating import point_scan_times
    path = Path(slam_dir) / 'pcd' / 'all_raw_points.pcd'
    header = {}
    with open(path, 'rb') as stream:
        while 'DATA' not in header:
            line = stream.readline()
            if not line:
                raise ValueError(f'{path.name} has no PCD header')
            name, _, value = line.decode('ascii', 'replace').strip().partition(' ')
            header[name] = value
        offset = stream.tell()
    fields = header['FIELDS'].split()
    if 'intensity' not in fields:
        raise ValueError('The steam filter needs the laser intensity, which this map does not hold')
    raw = np.memmap(path, dtype='<f4', mode='r', offset=offset, shape=(int(header['POINTS']), len(fields)))
    axes, column = [fields.index(axis) for axis in 'xyz'], fields.index('intensity')
    finite, intensity, same, at = np.empty(len(raw), bool), [], True, 0
    for start in range(0, len(raw), 4_000_000):
        block = np.array(raw[start:start + 4_000_000])
        good = np.isfinite(block[:, axes]).all(axis=1)
        finite[start:start + len(block)] = good
        intensity.append(block[good, column])
        some = block[good][::1000][:, axes]
        mine = points[at:at + int(good.sum())][::1000]
        same = same and some.shape == mine.shape and np.allclose(some, mine, atol=1e-3)
        at += int(good.sum())
    times = point_scan_times(slam_dir, finite) if same and at == len(points) else None
    if times is None:
        raise ValueError('The steam filter cannot match this cloud to its scan times; process the capture again')
    return np.concatenate(intensity), times


def drop_noise(points, level, cancel=None):
    """Mask of the points to keep: True unless a point is a stray or part of a tiny floating clump."""
    rule = NOISE_LEVELS[level]
    if len(points) == 0:
        return np.ones(0, dtype=bool), {'stray_points': 0, 'clump_points': 0}
    keys, strides, cube, count = _cells(points, NOISE_CELL_M)
    around = count.astype(np.int64)
    for source, target in _neighbour_cubes(keys, strides, both_ways=True):
        around[source] += count[target]
    keep = (around - 1 >= rule.neighbours)[cube]
    summary = {'stray_points': int(len(keep) - keep.sum()), 'clump_points': 0}
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if rule.clump and keep.any():
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components
        keys, strides, cube, count = _cells(points[keep], CLUMP_CELL_M)
        pairs = list(_neighbour_cubes(keys, strides, both_ways=False))
        source = np.concatenate([p[0] for p in pairs])
        target = np.concatenate([p[1] for p in pairs])
        graph = coo_matrix((np.ones(len(source), np.int8), (source, target)), shape=(len(keys), len(keys)))
        _, label = connected_components(graph, directed=False)
        size = np.bincount(label, weights=count)
        big = (size >= rule.clump)[label][cube]
        summary['clump_points'] = int(len(big) - big.sum())
        keep[np.flatnonzero(keep)[~big]] = False
    return keep, summary


def _average(points, size_m):
    """The mean of the points in every cube of size_m."""
    keys, _, cube, count = _cells(points, size_m)
    origin = points.min(axis=0).astype(np.float64)
    return np.stack([np.bincount(cube, weights=points[:, axis] - origin[axis], minlength=len(keys)) / count
                     for axis in range(3)], axis=1) + origin


def _bend(x, y):
    """Terms of a second-order surface height over the patch coordinates."""
    return np.stack([np.ones_like(x), x, y, x * x, x * y, y * y], axis=-1)


def _surfaces(support, tree, level, threads=0, cancel=None):
    """Local surface around every support point.

    Returns centre, axes (rows: normal, u, v), strength (1 flat .. 0 edge) and, for curved
    levels, the patch radius and the six coefficients of its height along the normal.
    """
    count, k = len(support), min(level.neighbours, len(support))
    centres, axes, strength = np.empty((count, 3)), np.empty((count, 3, 3)), np.empty(count)
    radius, bend = (np.empty(count), np.zeros((count, 6))) if level.curved else (None, None)
    def fit(part):
        _, index = tree.query(support[part], k=k)
        near = support[index.reshape(-1, k)]
        centre = near.mean(axis=1)
        spread = near - centre[:, None, :]
        values, vectors = np.linalg.eigh(np.einsum('nki,nkj->nij', spread, spread))
        flatness = values[:, 0] / np.maximum(values.sum(axis=1), 1e-12)
        centres[part], axes[part] = centre, vectors.transpose(0, 2, 1)
        strength[part] = np.clip((level.flat_none - flatness) / (level.flat_none - level.flat_full), 0.0, 1.0)
        if level.curved:
            local = np.einsum('nij,nkj->nki', axes[part], spread)        # height, u, v
            size = np.maximum(np.sqrt((local[..., 1:] ** 2).sum(axis=2)).max(axis=1), 1e-6)
            terms = _bend(local[..., 1] / size[:, None], local[..., 2] / size[:, None])
            normal = np.einsum('nki,nkj->nij', terms, terms) + 1e-3 * k * np.diag([0.0, 1, 1, 1, 1, 1]) \
                + 1e-9 * np.eye(6)
            right = np.einsum('nki,nk->ni', terms, local[..., 0])
            bend[part] = np.linalg.solve(normal, right[..., None])[..., 0]
            radius[part] = size
    _in_parallel(fit, count, SURFACE_CHUNK, threads, cancel)
    return centres, axes, strength, radius, bend


def smooth(points, cancel=None, progress=None, level='gentle', threads=0):
    """Move points on flat surfaces towards their local plane; returns (points, summary).

    Surfaces are fitted on a thinned support cloud, wide enough to see a wall as flat through the
    scanner's ~8 mm noise. Each point then moves onto the blend of its nearest surfaces,
    scaled by how flat they are. Higher levels repeat this on the result, so patches that looked
    rough in the first pass can be recognised as flat in the next. max_move_m limits the total.
    """
    from scipy.spatial import cKDTree
    rule = SMOOTH_LEVELS[level]
    out = np.array(points, dtype=np.float32)
    for number in range(rule.passes if len(points) else 0):
        support = _average(out, rule.support_m) if rule.curved else \
            thin(out, np.zeros((len(out), 0), np.uint8), rule.support_m)[0].astype(np.float64)
        tree = cKDTree(support)
        centres, axes, strength, radius, bend = _surfaces(support, tree, rule, threads, cancel)
        k = min(SMOOTH_PLANES_PER_POINT, len(support))

        def move_points(part):
            chunk = out[part].astype(np.float64)
            distance, index = tree.query(chunk, k=k)
            distance, index = distance.reshape(len(chunk), k), index.reshape(len(chunk), k)
            n = axes[index, 0]                                           # (m, k, 3)
            # planes facing opposite ways describe the same surface: line them up with the first
            flip = np.sign(np.einsum('mki,mi->mk', n, n[:, 0, :]))
            n = n * np.where(flip == 0, 1, flip)[..., None]
            offset = chunk[:, None, :] - centres[index]
            height = np.einsum('mki,mki->mk', offset, n)
            if rule.curved:
                size = radius[index]
                x = np.clip(np.einsum('mki,mki->mk', offset, axes[index, 1]) / size, -1, 1)
                y = np.clip(np.einsum('mki,mki->mk', offset, axes[index, 2]) / size, -1, 1)
                surface = np.einsum('mki,mki->mk', _bend(x, y), bend[index])
                height = height - surface * np.where(flip == 0, 1, flip)
            weight = strength[index] / (distance + rule.support_m)
            total = weight.sum(axis=1)
            move = (n * (height * weight)[..., None]).sum(axis=1) / np.maximum(total, 1e-12)[:, None]
            move *= strength[index].mean(axis=1)[:, None]                # 1 on flat patches, 0 at edges
            move[total <= 1e-12] = 0
            measured = points[part].astype(np.float64)
            shift = chunk - move - measured
            length = np.linalg.norm(shift, axis=1)
            shift *= np.minimum(1.0, rule.max_move_m / np.maximum(length, 1e-12))[:, None]
            out[part] = measured + shift

        _in_parallel(move_points, len(out), CHUNK, threads, cancel,
                     (lambda f: progress((number + f) / rule.passes)) if progress else None)
    moved, total_move = 0, 0.0
    for start in range(0, len(out), CHUNK):
        length = np.linalg.norm(out[start:start + CHUNK].astype(np.float64) - points[start:start + CHUNK], axis=1)
        moved += int((length > 1e-3).sum())
        total_move += float(length.sum())
    return out, {'level': level, 'points_moved_over_1mm': moved,
                 'mean_move_mm': round(1000 * total_move / max(1, len(out)), 2)}


def refine(ply_in, ply_out, settings, progress=None, cancel=None, slam_dir=None):
    """Filter, thin and/or smooth ply_in into ply_out as the settings say; returns a summary.

    The steam filter also needs slam_dir, the map ply_in was coloured from.
    """
    from raven_app.eagle_cameras import write_ply
    started = time.perf_counter()
    steam = settings.get('steam_filter') or 'off'
    noise = settings.get('noise_filter') or 'off'
    spacing_m = float(settings.get('thin_spacing_cm') or 0) / 100
    level = settings.get('smooth') or 'off'
    points, rgb = read_ply(ply_in)
    summary = {'points_before': int(len(points))}

    def step(message, fraction=None):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if progress:
            progress(fraction, message)

    if steam != 'off':
        step('Removing steam')
        keep, removed = drop_steam(points, *_laser_returns(slam_dir, points), steam, cancel)
        points, rgb = points[keep], rgb[keep]
        summary['steam_filter'] = {'level': steam, **removed}
    if noise != 'off':
        step('Removing stray points')
        keep, removed = drop_noise(points, noise, cancel)
        points, rgb = points[keep], rgb[keep]
        summary['noise_filter'] = {'level': noise, **removed}
    if spacing_m > 0:
        step(f'Thinning to one point per {spacing_m * 100:g} cm')
        points, rgb = thin(points, rgb, spacing_m)
        summary['thin_spacing_cm'] = round(spacing_m * 100, 2)
    if level != 'off':
        label = f'Smoothing {len(points):,} points'
        step(label, 0.0)
        points, summary['smooth'] = smooth(points, cancel, lambda f: step(label, f), level,
                                             int(settings.get('threads') or 0))
    if len(points) == 0:
        raise ValueError('The filters removed every point; choose a lighter level')
    summary['points_after'] = int(len(points))
    write_ply(Path(ply_out), points, rgb)
    summary['seconds'] = round(time.perf_counter() - started, 1)
    return summary
