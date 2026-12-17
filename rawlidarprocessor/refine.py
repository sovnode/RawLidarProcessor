"""Optional clean-up of the coloured cloud before export: thinning and smoothing.

Both are off by default. RayStudio does both on every scan (its final cloud of a 49 M point
capture holds about 18 M points, and it writes a smoothed copy); here they are choices.

    thin(points, rgb, spacing_m)      keep one measured point per cube of spacing_m
    smooth(points, cancel=None)       move points on flat surfaces onto their local plane
    refine(ply_in, ply_out, settings, progress=None, cancel=None) -> summary dict

Thinning keeps real measured points (the one nearest each cube's centre), it does not
average them, so colours stay as the cameras saw them. Smoothing fits planes over about 10 cm
and moves each point onto them only where the surface is flat, by at most SMOOTH_MAX_MOVE_M,
so edges, corners, pipes and cables keep their shape.
"""
import time
from pathlib import Path

import numpy as np

from .settings import THIN_CHOICES_CM  # noqa: F401  (offered in the window, centimetres, 0 = off)

#: planes are fitted on a support cloud thinned to this spacing (metres) ...
SMOOTH_SUPPORT_M = 0.025
#: ... from this many support neighbours, which spans about 10 cm
SMOOTH_NEIGHBOURS = 24
#: each point is moved by the planes of this many nearby support points, blended
SMOOTH_PLANES_PER_POINT = 4
#: a patch counts as flat when its smallest spread is under FLAT_FULL of the total (full move),
#: and as an edge or corner above FLAT_NONE (no move); in between the move fades out
SMOOTH_FLAT_FULL = 0.12
SMOOTH_FLAT_NONE = 0.25
#: never move a point further than this (metres)
SMOOTH_MAX_MOVE_M = 0.02
CHUNK = 400_000


class Cancelled(Exception):
    pass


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


def _planes(support, tree):
    """Centre, normal and strength (1 flat .. 0 edge) of the plane around every support point."""
    centres = np.empty_like(support)
    normals = np.empty_like(support)
    strength = np.empty(len(support))
    for start in range(0, len(support), CHUNK):
        chunk = support[start:start + CHUNK]
        _, index = tree.query(chunk, k=min(SMOOTH_NEIGHBOURS, len(support)), workers=-1)
        near = support[index]
        centre = near.mean(axis=1)
        spread = near - centre[:, None, :]
        values, vectors = np.linalg.eigh(np.einsum('nki,nkj->nij', spread, spread))
        flatness = values[:, 0] / np.maximum(values.sum(axis=1), 1e-12)
        centres[start:start + CHUNK] = centre
        normals[start:start + CHUNK] = vectors[:, :, 0]
        strength[start:start + CHUNK] = np.clip(
            (SMOOTH_FLAT_NONE - flatness) / (SMOOTH_FLAT_NONE - SMOOTH_FLAT_FULL), 0.0, 1.0)
    return centres, normals, strength


def smooth(points, cancel=None, progress=None):
    """Move points on flat surfaces towards their local plane; returns (points, summary).

    Planes are fitted on a thinned support cloud over about 10 cm, wide enough to see a wall
    as flat through the scanner's ~8 mm noise. Each point then moves onto the blend of its
    nearest support planes, scaled by how flat they are, by at most SMOOTH_MAX_MOVE_M.
    """
    from scipy.spatial import cKDTree
    xyz = points.astype(np.float64)
    support, _ = thin(xyz, np.zeros((len(xyz), 3), np.uint8), SMOOTH_SUPPORT_M)
    tree = cKDTree(support)
    centres, normals, strength = _planes(support, tree)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    out = xyz.copy()
    moved, total_move = 0, 0.0
    k = min(SMOOTH_PLANES_PER_POINT, len(support))
    for start in range(0, len(xyz), CHUNK):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        chunk = xyz[start:start + CHUNK]
        distance, index = tree.query(chunk, k=k, workers=-1)
        distance, index = distance.reshape(len(chunk), k), index.reshape(len(chunk), k)
        n = normals[index]                                           # (m, k, 3)
        # planes facing opposite ways describe the same surface: line them up with the first
        flip = np.sign(np.einsum('mki,mi->mk', n, n[:, 0, :]))
        n = n * np.where(flip == 0, 1, flip)[..., None]
        height = np.einsum('mki,mki->mk', chunk[:, None, :] - centres[index], n)
        weight = strength[index] / (distance + SMOOTH_SUPPORT_M)
        total = weight.sum(axis=1)
        safe = np.maximum(total, 1e-12)
        move_along = (n * (height * weight)[..., None]).sum(axis=1) / safe[:, None]
        scale = strength[index].mean(axis=1)                         # 1 on flat patches, 0 at edges
        move = move_along * scale[:, None]
        length = np.linalg.norm(move, axis=1)
        too_far = length > SMOOTH_MAX_MOVE_M
        move[too_far] *= (SMOOTH_MAX_MOVE_M / length[too_far])[:, None]
        move[total <= 1e-12] = 0
        out[start:start + CHUNK] = chunk - move
        length = np.minimum(length, SMOOTH_MAX_MOVE_M) * (total > 1e-12)
        moved += int((length > 1e-3).sum())
        total_move += float(length.sum())
        if progress:
            progress(min(1.0, (start + len(chunk)) / len(xyz)))
    summary = {'points_moved_over_1mm': moved,
               'mean_move_mm': round(1000 * total_move / max(1, len(xyz)), 2)}
    return out.astype(np.float32), summary


def refine(ply_in, ply_out, settings, progress=None, cancel=None):
    """Thin and/or smooth ply_in into ply_out as the settings say; returns a summary."""
    from raven_app.eagle_cameras import write_ply
    started = time.perf_counter()
    spacing_m = float(settings.get('thin_spacing_cm') or 0) / 100
    do_smooth = bool(settings.get('smooth'))
    points, rgb = read_ply(ply_in)
    summary = {'points_before': int(len(points))}
    if spacing_m > 0:
        if progress:
            progress(None, f'Thinning to one point per {spacing_m * 100:g} cm')
        points, rgb = thin(points, rgb, spacing_m)
        summary['thin_spacing_cm'] = round(spacing_m * 100, 2)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if do_smooth:
        if progress:
            progress(0.0, f'Smoothing {len(points):,} points')
        points, summary['smooth'] = smooth(
            points, cancel, (lambda f: progress(f, f'Smoothing {len(points):,} points')) if progress else None)
    summary['points_after'] = int(len(points))
    write_ply(Path(ply_out), points, rgb)
    summary['seconds'] = round(time.perf_counter() - started, 1)
    return summary
