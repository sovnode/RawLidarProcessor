"""Colorize an Eagle or Raven SLAM cloud from the scanner's own cameras: four on the Eagle Max, one on the Raven.

The Eagle Max records its cameras in IMAGE_*.bag as JPEG frames on the LiDAR clock and
ships a factory calibration (calibration/calib.json) with fisheye intrinsics and a
LiDAR-to-camera transform for each of front, back, left and right.  The Raven does the same
with a front camera only.  Every frame becomes
one colorizer view posed from the LIO trajectory.  What the calibration leaves out (when
exactly each photo was taken, how bright it is) is measured from the photos: eagle_photos.py.
"""
import json
import time
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

CAMERAS = ('front', 'right', 'back', 'left')
#: Eagle Max (model JMK1): the front and right sensors are mounted upside down, and the
#: bag keeps their frames as read while calib.json describes them upright.  Found by
#: overlaying LiDAR points on the frames (tools/overlay_check.py).
EAGLE_MAX_ROTATIONS = {'front': 180, 'right': 180}
#: Raven (model JMK7): one camera, mounted on its side.  The bag keeps its photos lying down (4000 x 3000), turned a
#: quarter clockwise from the upright picture (3000 x 4000) calib.json describes.  Found the same way.
RAVEN_ROTATIONS = {'front': 90}
#: a photo taken this long before or after the laser hit a spot counts half for that spot
PHOTO_TIME_SCALE_S = 1.0
LOAD_BLOCK = 1 << 20        # points read at a time


def extract_frames(image_bags, output_dir, cameras=CAMERAS):
    """Write every camera frame as the JPEG stored in the bag (no re-encode).

    image_bags is one bag, or the list of consecutive bags the scanner splits a long scan into.

    Returns {camera: [(relative path, header time in seconds), ...]} and caches it in
    frames.json so a second call does not read the bag again.
    """
    from rosbags.highlevel import AnyReader
    output_dir = Path(output_dir)
    index = output_dir / 'frames.json'
    if index.is_file():
        cached = json.loads(index.read_text(encoding="utf-8"))
        if all(camera in cached for camera in cameras) and all(
                (output_dir / name).is_file() for frames in cached.values() for name, _ in frames[:1]):
            return {camera: [tuple(f) for f in cached[camera]] for camera in cameras}
    topics = {f'/camera_{camera}/image_raw': camera for camera in cameras}
    frames = {camera: [] for camera in cameras}
    for camera in cameras:
        (output_dir / camera).mkdir(parents=True, exist_ok=True)
    for bag in [image_bags] if isinstance(image_bags, (str, Path)) else image_bags:
        with AnyReader([Path(bag)]) as reader:
            connections = [c for c in reader.connections if c.topic in topics]
            for connection, _, raw in reader.messages(connections=connections):
                message = reader.deserialize(raw, connection.msgtype)
                camera = topics[connection.topic]
                stamp = message.header.stamp.sec + message.header.stamp.nanosec * 1e-9
                name = f'{camera}/{len(frames[camera]):06d}.jpg'
                (output_dir / name).write_bytes(bytes(message.data))
                frames[camera].append((name, stamp))
    index.write_text(json.dumps(frames))
    return frames


def scanner_cameras(calib_json):
    """(cameras, image rotations) of the scanner that wrote this calib.json."""
    data = json.loads(Path(calib_json).read_text(encoding="utf-8"))
    info, placed = data.get('camera_info') or {}, data.get('out_put') or {}
    cameras = tuple(camera for camera in CAMERAS if camera in info and camera in placed)
    if cameras == CAMERAS:
        return CAMERAS, EAGLE_MAX_ROTATIONS
    if cameras == ('front',) and 0 < info['front'].get('image_width', 0) < info['front'].get('image_height', 0):
        return cameras, RAVEN_ROTATIONS
    model = (data.get('device') or {}).get('model') or 'unknown model'
    raise ValueError(f'This scanner ({model}, cameras: {", ".join(cameras) or "none"}) is not supported yet: '
                     'only the Eagle Max with four cameras and the Raven with one')


def load_calibration(calib_json, cameras=CAMERAS, rotations=None, image_size=(4000, 3000)):
    """Return {camera: (12 colorizer parameters, R_cam_lidar, t_cam_lidar)}.

    ``rotations`` maps a camera to 180 when its bag frames are stored upside down
    relative to the image the factory calibration describes, and to 90 when they are
    stored turned a quarter clockwise.  A half turn about the optical axis negates
    camera x and y and mirrors the principal point; a quarter turn swaps the axes.
    ``image_size`` is that of the stored frames.
    """
    rotations = rotations or {}
    data = json.loads(Path(calib_json).read_text(encoding="utf-8"))
    result = {}
    for camera in cameras:
        K = data['camera_info'][camera]['K']
        k = (list(data['camera_info'][camera].get('coeff') or []) + [0.0] * 4)[:4]
        T = np.asarray(data['out_put'][camera]['transform_matrix'], dtype=np.float64)
        R = T[:3, :3]
        if T.shape != (4, 4) or abs(np.linalg.det(R) - 1) > 1e-3 or not np.allclose(R @ R.T, np.eye(3), atol=1e-3):
            raise ValueError(f'{camera}: factory LiDAR-to-camera transform is not rigid')
        # fx fy cx cy k1 k2 p1 p2 k3 k4 sx1 sy1 (equidistant fisheye: no tangential or prism terms)
        params = [K[0], K[4], K[2], K[5], k[0], k[1], 0.0, 0.0, k[2], k[3], 0.0, 0.0]
        t = T[:3, 3].copy()
        turn = int(rotations.get(camera, 0)) % 360
        if turn == 180:
            flip = np.diag([-1.0, -1.0, 1.0])
            R, t = flip @ R, flip @ t
            params[2], params[3] = image_size[0] - 1 - params[2], image_size[1] - 1 - params[3]
        elif turn == 90:
            quarter = np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]])
            R, t = quarter @ R, quarter @ t
            params[0], params[1] = params[1], params[0]
            params[2], params[3] = image_size[0] - 1 - params[3], params[2]
        elif turn != 0:
            raise ValueError(f'{camera}: only 0, 90 and 180 degree image rotations are supported')
        result[camera] = (np.asarray(params, dtype=np.float64), R, t)
    return result


def load_trajectory(path):
    """Rows of time, x, y, z, qx, qy, qz, qw: the LiDAR/IMU body in the map frame."""
    rows = np.loadtxt(path, ndmin=2)
    keep = np.concatenate(([True], np.diff(rows[:, 0]) > 0))
    return rows[keep]


def build_views(frames, calibration, trajectory, images_dir, time_offset=0.0, stride=1):
    """One (path, R_cw, C_world, params) view per frame inside the trajectory, in time order.

    time_offset (seconds, one number or {camera: seconds}) is added to the frames' time stamps.
    """
    times = trajectory[:, 0]
    slerp = Slerp(times, Rotation.from_quat(trajectory[:, 4:8]))
    views, view_times = [], []
    for camera, items in frames.items():
        params, R_cl, t_cl = calibration[camera]
        selected = items[::stride]
        offset = time_offset.get(camera, 0.0) if isinstance(time_offset, dict) else time_offset
        stamps = np.asarray([stamp for _, stamp in selected], dtype=np.float64) + offset
        inside = (stamps >= times[0]) & (stamps <= times[-1])
        if not inside.any():
            continue
        R_wb = slerp(stamps[inside]).as_matrix()
        t_wb = np.stack([np.interp(stamps[inside], times, trajectory[:, 1 + axis]) for axis in range(3)], axis=1)
        centre_body = -R_cl.T @ t_cl
        for (name, _), stamp, R, t in zip([s for s, ok in zip(selected, inside) if ok], stamps[inside], R_wb, t_wb):
            views.append((Path(images_dir) / name, R_cl @ R.T, t + R @ centre_body, params))
            view_times.append(float(stamp))
    order = np.argsort(view_times, kind='stable')
    return [views[i] for i in order], [view_times[i] for i in order]


def load_cloud(pcd_path):
    """Return float64 xyz of every finite point and the finite mask over the raw file."""
    with open(pcd_path, 'rb') as stream:
        header = {}
        while True:
            line = stream.readline().decode('ascii', 'replace').strip()
            if not line:
                raise ValueError('Truncated PCD header')
            key, _, value = line.partition(' ')
            header[key] = value
            if key == 'DATA':
                break
        if header['DATA'] != 'binary' or set(header['SIZE'].split()) != {'4'} or set(header['TYPE'].split()) != {'F'}:
            raise ValueError('Expected a binary float32 PCD')
        fields, count = header['FIELDS'].split(), int(header['POINTS'])
        columns, xyz = [fields.index(axis) for axis in 'xyz'], np.empty((count, 3))
        for start in range(0, count, LOAD_BLOCK):     # a long scan's file is larger than what is needed from it
            part = xyz[start:start + LOAD_BLOCK]
            raw = np.fromfile(stream, dtype='<f4', count=len(part) * len(fields))
            if len(raw) != len(part) * len(fields):
                raise ValueError('Truncated PCD')
            part[:] = raw.reshape(-1, len(fields))[:, columns]
    finite = np.isfinite(xyz).all(axis=1)
    return xyz if finite.all() else xyz[finite], finite


def write_ply(path, points, rgb):
    vertex = np.empty(len(points), dtype=[('x', '<f4'), ('y', '<f4'), ('z', '<f4'),
                                          ('red', 'u1'), ('green', 'u1'), ('blue', 'u1')])
    vertex['x'], vertex['y'], vertex['z'] = points[:, 0], points[:, 1], points[:, 2]
    vertex['red'], vertex['green'], vertex['blue'] = rgb[:, 0], rgb[:, 1], rgb[:, 2]
    with open(path, 'wb') as stream:
        stream.write((f'ply\nformat binary_little_endian 1.0\nelement vertex {len(points)}\n'
                      'property float x\nproperty float y\nproperty float z\n'
                      'property uchar red\nproperty uchar green\nproperty uchar blue\nend_header\n').encode('ascii'))
        vertex.tofile(stream)


def colorize(slam_dir, image_bags, calib_json, output_dir, cameras=None, time_window=None,
             time_offset=None, stride=1, trajectory_name=None, rotations=None, log=None):
    """Colorize slam_dir/pcd/all_raw_points.pcd; returns a report dict.

    cameras, rotations: None takes both from calib.json, see scanner_cameras.
    time_offset: seconds from a frame's time stamp to the photo; None measures it per camera.
    """
    from raven_app import eagle_photos
    from raven_app.time_gating import DEFAULT_TIME_WINDOW_S, point_scan_times
    from raven_app.vulkan_engine import _photo_key, colorize_scan, colorize_views
    log = log or (lambda message: None)
    if cameras is None:
        cameras, rotations = scanner_cameras(calib_json)
    slam_dir, output_dir = Path(slam_dir), Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    report, clock = {}, time.perf_counter()

    def lap(name):
        nonlocal clock
        now = time.perf_counter()
        report[name + '_seconds'] = round(now - clock, 2)
        clock = now

    frames = extract_frames(image_bags, output_dir / 'images', cameras)
    lap('extract')
    trajectories = sorted((slam_dir / 'result').glob('*.txt'))
    trajectory_path = slam_dir / 'result' / trajectory_name if trajectory_name else trajectories[0]
    calibration, trajectory = load_calibration(calib_json, cameras, rotations), load_trajectory(trajectory_path)
    points, finite = load_cloud(slam_dir / 'pcd' / 'all_raw_points.pcd')
    window = DEFAULT_TIME_WINDOW_S if time_window is None else float(time_window)
    point_times = point_scan_times(slam_dir, finite) if window > 0 else None
    lap('load')
    if time_offset is None:
        log('Checking the camera clocks')
        usual = 0.0 if rotations == RAVEN_ROTATIONS else eagle_photos.FRAME_S
        time_offset, found = {camera: usual for camera in cameras}, {}
        if point_times is not None:
            time_offset, found = eagle_photos.camera_clock(frames, calibration, trajectory, points, point_times,
                                                           output_dir / 'images', log=log, usual=usual)
        report['camera_clock_ms'] = {camera: round(1000 * offset) for camera, offset in time_offset.items()}
        report['camera_clock_found'] = found
        lap('clock')
    views, view_times = build_views(frames, calibration, trajectory, output_dir / 'images', time_offset, stride)
    timed = None
    if point_times is not None and views:
        log('Comparing the photos')
        gains, covered = eagle_photos.compare_photos(views, view_times, points, point_times)
        timed = dict(view_ranks=eagle_photos.steadiness(trajectory, view_times), time_scale=PHOTO_TIME_SCALE_S, view_covered=covered,
                     photometric={_photo_key(view[0]): {'log_gain': gain.tolist()} for view, gain in zip(views, gains)})
        in_use = ~covered.all(axis=0)
        report['photo_area_covered'] = round(float(covered[:, in_use].mean()), 3) if in_use.any() else 1.0
        lap('compare')
    log('Colouring the points')
    if timed:
        rgb = colorize_scan(points, views, output_dir, point_times, view_times, window, log=log, **timed)
    else:
        rgb = colorize_views(points, views, output_dir)
    if rgb is None:
        raise RuntimeError('GPU colorizer failed')
    lap('colorize')
    write_ply(output_dir / 'colored.ply', points, rgb)
    lap('write')
    seen = np.any(rgb != 180, axis=1)
    report.update(points=int(len(points)), views=len(views), time_gated=point_times is not None,
                  time_window_s=window if point_times is not None else 0.0,
                  colored_fraction=round(float(seen.mean()), 4), output=str(output_dir / 'colored.ply'))
    (output_dir / 'report.json').write_text(json.dumps(report, indent=2))
    return report
