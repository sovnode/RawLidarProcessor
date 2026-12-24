"""Vulkan subprocess bridge. Poses are prepared once by the existing calibration code."""
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from raven_app.config import get_app_root
from raven_app.subprocess_utils import hidden_window_options, run_hidden_stream

#: points in one colouring job of a long scan (see colorize_scan). The program holds all of them in graphics memory,
#: 52 bytes each: 0.8 GB, which a 4 GB card has to spare. Every Vulkan driver accepts this many in one go
#: (65,535 groups of 256).
SLICE_POINTS = 16_000_000
#: seconds added on both sides of the time window when a scan is cut, for the rounding of the times to float32
SLICE_MARGIN_S = 0.01


def get_vulkan_bin():
    root = get_app_root()
    if sys.platform == 'darwin':
        # Apple Silicon: the Metal port reads the same job files and writes the same output.
        candidates = [root / p for p in ('bin/metal_colorizer', 'build/native/metal_colorizer')]
        return next((p for p in candidates if p.is_file()), candidates[-1])
    # bin/ first: the build script copies the colorizer and its shaders there, and on PCs where
    # Defender blocks programs built locally, bin/ is the one folder excluded for them.
    candidates = [root / p for p in ('bin/vulkan_colorizer.exe',
        'build/vulkan/Release/vulkan_colorizer.exe',
        'build/native/vulkan_colorizer/Release/vulkan_colorizer.exe', 'native/vulkan_colorizer.exe')]
    return next((p for p in candidates if p.is_file()), candidates[0])


def vulkan_status():
    executable = get_vulkan_bin()
    try:
        result = subprocess.run([str(executable), '--probe'], capture_output=True,
                                text=True, timeout=15, **hidden_window_options())
        return {'path': str(executable), 'ready': result.returncode == 0,
                'detail': (result.stdout + result.stderr).strip()}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'path': str(executable), 'ready': False, 'detail': str(exc)}


def _photo_key(value):
    """Canonicalize a camera-relative image name to camN/frame.ext."""
    parts = [part for part in str(value).replace('\\', '/').split('/')
             if part not in ('', '.', '..')]
    camera_index = next((i for i in range(len(parts) - 1, -1, -1)
                         if parts[i].casefold() in ('cam0', 'cam1')), None)
    if camera_index is not None:
        parts = parts[camera_index:]
    elif len(parts) > 2:
        parts = parts[-2:]
    return '/'.join(parts).casefold()


def _view_photometric(path, photometric, images_dir):
    """Return (gain RGB, vignette k1/k2/k3) for one normalized view path."""
    image = Path(path)
    if images_dir is not None:
        try:
            name = image.resolve().relative_to(Path(images_dir).resolve()).as_posix()
        except ValueError:
            name = image.as_posix()
    else:
        name = image.as_posix()
    key = _photo_key(name)
    entry = photometric.get(key)
    if entry is None:
        return np.zeros(6, dtype='<f4')
    if not isinstance(entry, dict):
        raise ValueError(f'Invalid photometric coefficients for {key}')
    gain = np.asarray(entry.get('log_gain', [0, 0, 0]), dtype=np.float64)
    vignette = np.asarray(entry.get('vignette', [0, 0, 0]), dtype=np.float64)
    values = np.concatenate((gain, vignette))
    if (gain.shape != (3,) or vignette.shape != (3,) or
            not np.isfinite(values).all() or np.max(np.abs(values)) > 4):
        raise ValueError(f'Invalid photometric coefficients for {key}')
    return values.astype('<f4')


def _view_advanced(path, photometric, images_dir):
    """Return PPISP H (row-major) and a [D,H,W,RGB] log-gain grid."""
    image = Path(path)
    if images_dir is not None:
        try:
            name = image.resolve().relative_to(Path(images_dir).resolve()).as_posix()
        except ValueError:
            name = image.as_posix()
    else:
        name = image.as_posix()
    key = _photo_key(name)
    entry = photometric.get(key)
    if entry is None:
        return (np.eye(3, dtype='<f4').ravel(),
                np.zeros((4, 3, 3, 3), dtype='<f4').ravel())
    if not isinstance(entry, dict):
        raise ValueError(f'Invalid photometric coefficients for {key}')
    h = np.asarray(entry.get('ppisp_h', np.eye(3).ravel()), dtype=np.float64)
    grid = np.asarray(entry.get('bilateral_grid', np.zeros((4, 3, 3, 3))),
                      dtype=np.float64)
    if (h.shape != (9,) or not np.isfinite(h).all() or np.max(np.abs(h)) > 4 or
            abs(h[8] - 1) > 1e-5 or
            abs(np.linalg.det(h.reshape(3, 3))) < 1e-5):
        raise ValueError(f'Invalid PPISP homography for {key}')
    if (grid.shape != (4, 3, 3, 3) or not np.isfinite(grid).all() or
            np.max(np.abs(grid)) > .350001):
        raise ValueError(f'Invalid bilateral grid for {key}')
    return h.astype('<f4'), grid.astype('<f4').ravel()


def colorize_views(points, views, work_dir, device_id=-1, masks_dir=None, images_dir=None,
                   photometric=None, point_times=None, view_times=None, time_window=0.0,
                   view_ranks=None, time_scale=1.0, view_covered=None, origin=None, time_origin=None):
    """Return RGB8, or None on native failure so callers can run the CPU fallback.

    Protocol RVC1/RVC2: uint32 point/view counts, packed float4 points; each view is
    a UTF-8 path prefixed by uint32 length followed by 24 float32 values
    (row-major Rcw, Cworld, 12 camera parameters). Auxiliary pinhole/OpenCV views
    mark the camera model in the last distortion slot. RVC3 adds six
    photometric values per view; RVC4 combines those values with person masks.
    RVC5/RVC6 append a row-major 3x3 PPISP homography and a [4,3,3,RGB]
    bilateral grid (flattened C-order), with RVC6 also carrying masks.
    RVT1..RVT6 are the time-gated forms of RVC1..RVC6: point w is the scan time and
    each view's 24 values are followed by float32 (view time, window). A view only
    sees points scanned within ±window of its time (window 0 = ungated view).
    RVS1..RVS6 (when view_ranks is given) are RVT jobs for a scanner that moves among people: each
    view's time gate is followed by float32 (rank, time_scale) and 24 uint32 (view_covered). Photos rank
    lower the further they are in time from the point's scan (half at time_scale seconds) and with a low
    view rank (blur); overexposed pixels, and surfaces that only a slope-aware depth test finds visible,
    are used when nothing better exists instead of leaving the point without colour.
    view_covered, shape (views, 24, 32), marks the cells of each photo that show something in front of
    the scene (the person with the scanner): they come last of all.
    origin and time_origin are taken off coordinates and times before they become float32 (default: the first
    point and the earliest scan time). Jobs that share them give the same colours, to the last bit.
    """
    timed = time_window > 0 and point_times is not None and view_times is not None
    moving = view_ranks is not None
    if moving and (not timed or len(view_ranks) != len(views) or not time_scale > 0):
        raise ValueError('view_ranks need one rank per view, scan times and a time window')
    covered = np.zeros((len(views), 24, 32), dtype=bool) if view_covered is None else np.asarray(view_covered, dtype=bool)
    if covered.shape != (len(views), 24, 32) or (covered.any() and not moving):
        raise ValueError('view_covered needs 24 rows of 32 cells per view, and view_ranks')
    covered = np.packbits(covered, axis=2, bitorder='little')
    if timed and (len(point_times) != len(points) or len(view_times) != len(views)):
        raise ValueError('point_times/view_times must match points/views')
    if masks_dir is not None and images_dir is None:
        raise ValueError('images_dir is required for person masks')
    if photometric is not None and not isinstance(photometric, dict):
        raise ValueError('photometric must map normalized camera-relative image names to coefficients')
    if not views or not len(points):
        return None
    try:
        photo_values = ([_view_photometric(view[0], photometric, images_dir)
                         for view in views] if photometric is not None else None)
        advanced = bool(photometric is not None and any(
            isinstance(entry, dict) and ('ppisp_h' in entry or 'bilateral_grid' in entry)
            for entry in photometric.values()))
        advanced_values = ([_view_advanced(view[0], photometric, images_dir)
                            for view in views] if advanced else None)
        with tempfile.TemporaryDirectory(prefix='vulkan-', dir=work_dir) as tmp:
            job, out = Path(tmp) / 'job.bin', Path(tmp) / 'rgb.bin'
            with job.open('wb') as stream:
                magic = (b'RVC6' if advanced and masks_dir is not None else
                         b'RVC5' if advanced else
                         b'RVC4' if photometric is not None and masks_dir is not None else
                         b'RVC3' if photometric is not None else
                         b'RVC2' if masks_dir is not None else b'RVC1')
                if timed:
                    magic = (b'RVS' if moving else b'RVT') + magic[3:]
                    time_origin = float(np.min(point_times)) if time_origin is None else float(time_origin)
                stream.write(struct.pack('<4sII', magic, len(points), len(views)))
                # Shift large survey coordinates before float32 conversion.
                origin = np.asarray(points[0] if origin is None else origin, dtype=np.float64)
                packed = np.zeros((len(points), 4), dtype='<f4')
                packed[:, :3] = points - origin
                if timed:
                    packed[:, 3] = np.asarray(point_times, dtype=np.float64) - time_origin
                packed.tofile(stream)
                del packed
                for view_i, (path, rotation, center, params) in enumerate(views):
                    if len(params) != 12:
                        raise ValueError('Vulkan camera views require 12 intrinsic/distortion parameters')
                    name = str(Path(path).resolve()).encode('utf-8')
                    values = np.concatenate((np.asarray(rotation).ravel(), np.asarray(center)-origin, params))
                    if not np.isfinite(values).all():
                        raise ValueError('Nonfinite camera parameters')
                    stream.write(struct.pack('<I', len(name)) + name)
                    values.astype('<f4').tofile(stream)
                    if timed:
                        view_time = view_times[view_i]
                        gate = (0.0, 0.0) if view_time is None else (view_time - time_origin, time_window)
                        np.asarray(gate, dtype='<f4').tofile(stream)
                        if moving:
                            np.asarray((view_ranks[view_i], time_scale), dtype='<f4').tofile(stream)
                            covered[view_i].tofile(stream)       # a little-endian uint32 per row, bit = column
                    if masks_dir is not None:
                        from raven_app.person_masks import mask_path
                        mask = mask_path(path, images_dir, masks_dir)
                        if not mask.is_file():
                            raise ValueError(f'Missing person mask: {mask}')
                        encoded = str(mask.resolve()).encode('utf-8')
                        stream.write(struct.pack('<I', len(encoded)) + encoded)
                    if photo_values is not None:
                        photo_values[view_i].tofile(stream)
                    if advanced_values is not None:
                        h, grid = advanced_values[view_i]
                        h.tofile(stream)
                        grid.tofile(stream)
            code = run_hidden_stream([str(get_vulkan_bin()), '--job', str(job), '--out', str(out),
                                      '--device', str(device_id)])
            if code != 0 or not out.is_file() or out.stat().st_size != len(points)*4:
                raise RuntimeError(f'Vulkan failed or returned incomplete output ({code})')
            return np.fromfile(out, dtype=np.uint8).reshape(-1, 4)[:, :3].copy()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'[!] Vulkan unavailable: {exc}. Falling back to CPU.')
        return None


def time_slices(point_times, time_window, most=SLICE_POINTS):
    """Cut a cloud that is in scan order into parts to colour one after another.

    Returns [(start, end, first, last)]: points start..end take their colours from a job that holds points
    first..last. Around each part that is twice the time window: the photos that colour it were taken within
    the window of its points, and whatever hides a point from such a photo was scanned within the window of
    the photo. A part covers at least two windows, however many points that is.
    """
    times = np.asarray(point_times, dtype=np.float64)
    count, reach, slices, start = len(times), 2 * (time_window + SLICE_MARGIN_S), [], 0
    while start < count:
        first = int(np.searchsorted(times, times[start] - reach, side='left'))
        end = count
        if count - first > most:
            end = int(max(np.searchsorted(times, times[first + most] - reach, side='left'),
                          np.searchsorted(times, times[start] + 2 * time_window, side='right')))
        last = int(np.searchsorted(times, times[end - 1] + reach, side='right'))
        slices.append((start, end, first, last))
        start = end
    return slices


def colorize_scan(points, views, work_dir, point_times, view_times, time_window, view_ranks, view_covered,
                  most=SLICE_POINTS, log=None, **options):
    """colorize_views for a scan of any length; same colours, to the last bit.

    A photo only colours points scanned within time_window seconds of it, but colorize_views loads the whole cloud
    into graphics memory and goes through all of it for every photo. A ten-minute walk holds 100 million
    points, 5 GB; here such a scan is coloured in parts. The points must be in scan order.
    """
    slices = time_slices(point_times, time_window, most)
    view_times = np.asarray(view_times, dtype=np.float64)
    rgb = np.full((len(points), 3), 180, dtype=np.uint8)               # grey: no photo saw the point
    for number, (start, end, first, last) in enumerate(slices, 1):
        if log and len(slices) > 1:
            log(f'Colouring the points, part {number} of {len(slices)}')
        reach = time_window + SLICE_MARGIN_S
        used = np.flatnonzero((view_times >= point_times[start] - reach) & (view_times <= point_times[end - 1] + reach))
        if not len(used):
            continue
        part = colorize_views(points[first:last], [views[i] for i in used], work_dir, point_times=point_times[first:last],
                              view_times=view_times[used], time_window=time_window, view_ranks=np.asarray(view_ranks)[used],
                              view_covered=np.asarray(view_covered)[used], origin=points[0], time_origin=point_times[0], **options)
        if part is None:
            return None
        rgb[start:end] = part[start - first:end - first]
    return rgb


def run_vulkan_colorizer(pcd_path, colmap_dir, images_dir, output_ply,
                         alignment_json=None, device_id=-1):
    from scripts.pipeline_auto_calibrator_and_colorizer import (
        load_pcd, load_colmap_cameras, load_colmap_images, write_ply, write_pcd)
    cameras = load_colmap_cameras(Path(colmap_dir) / 'cameras.bin')
    images = load_colmap_images(Path(colmap_dir) / 'images.bin')
    alignment = json.loads(Path(alignment_json).read_text()) if alignment_json else {
        'scale': 1, 'R': np.eye(3).tolist(), 't': [0, 0, 0]}
    rotation, translation = np.array(alignment['R']), np.array(alignment['t'])
    points = load_pcd(pcd_path)
    views = [(Path(images_dir)/im['name'], im['R_cw'] @ rotation.T,
              alignment['scale'] * (rotation @ im['C']) + translation,
              cameras[im['cam_id']]['params']) for im in sorted(images, key=lambda im: im['name'])]
    output_ply = Path(output_ply)
    output_ply.parent.mkdir(parents=True, exist_ok=True)
    rgb = colorize_views(points, views, output_ply.parent, device_id)
    if rgb is None:
        return False
    write_ply(output_ply, points, rgb)
    write_pcd(output_ply.with_suffix('.pcd'), points, rgb)
    return True
