"""Camera clock, brightness and covered parts, measured from photos of a made-up room where they are known."""
import json

import cv2
import numpy as np
import pytest
from scipy.spatial.transform import Rotation, Slerp

from raven_app import eagle_photos, vulkan_engine
from raven_app.eagle_cameras import build_views, colorize

SIZE = (1600, 1200)
ROOM = np.array([[-4.0, 4.0], [-3.5, 3.5], [-1.2, 1.8]])
FOCAL = 330.0
#: body to camera: one looks along +x, the other along -x; both a few centimetres from the scanner
CAMERAS = {'front': (np.array([[0, -1, 0], [0, 0, -1], [1, 0, 0]], float), np.array([0.02, 0.05, -0.03])),
           'back': (np.array([[0, 1, 0], [0, 0, -1], [-1, 0, 0]], float), np.array([-0.02, 0.05, -0.03]))}
CALIBRATION = {camera: (np.array([FOCAL, FOCAL, 799.5, 599.5] + [0.0] * 8), R, t) for camera, (R, t) in CAMERAS.items()}


def walk(seconds):
    """Ten poses a second along a loop, turning at up to 0.8 rad/s."""
    t = np.arange(0, seconds, 0.1)
    yaw = 0.35 * t + 0.6 * np.sin(0.8 * t)
    quat = Rotation.from_euler('ZYX', np.column_stack([yaw, 0.1 * np.sin(1.1 * t), 0.08 * np.cos(0.9 * t)])).as_quat()
    return np.column_stack([100 + t, 1.2 * np.cos(0.3 * t), 1.0 * np.sin(0.3 * t), 0.05 * np.sin(2 * t), quat])


def hit(origin, direction):
    """Where rays from inside the room end."""
    with np.errstate(divide='ignore'):
        far = np.where(direction > 0, (ROOM[:, 1] - origin) / direction, (ROOM[:, 0] - origin) / direction).min(axis=1)
    return origin + direction * far[:, None]


def paint(at):
    """Colour of the room at some points, 0..1 (linear light)."""
    rng = np.random.default_rng(5)
    value = np.zeros((len(at), 3))
    for _ in range(14):
        value += np.sin(at @ rng.normal(0, 7, 3) + rng.uniform(0, 6))[:, None] * rng.uniform(0.5, 1, 3)
    return 0.22 * np.exp(0.18 * value)


def srgb(c):
    c = np.clip(c, 0, 1)
    return np.where(c <= 0.0031308, 12.92 * c, 1.055 * c ** (1 / 2.4) - 0.055)


def linear(c):
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


@pytest.fixture(scope='module')
def room(tmp_path_factory):
    """Trajectory, laser points with times, and four photos a second per camera, each with its own brightness."""
    folder, rng = tmp_path_factory.mktemp('photos'), np.random.default_rng(1)
    trajectory = walk(24.0)
    direction = rng.normal(size=(len(trajectory) * 2500, 3))
    direction /= np.linalg.norm(direction, axis=1, keepdims=True)
    points = hit(np.repeat(trajectory[:, 1:4], 2500, axis=0), direction)
    points, point_times = points + 0.004 * rng.normal(size=points.shape), np.repeat(trajectory[:, 0], 2500)
    row, column = np.mgrid[0:SIZE[1] // 8, 0:SIZE[0] // 8] * 8 + 3.5
    x, y = (column.ravel() - 799.5) / FOCAL, (row.ravel() - 599.5) / FOCAL
    angle = np.hypot(x, y)
    ray = np.column_stack([np.sinc(angle / np.pi) * x, np.sinc(angle / np.pi) * y, np.cos(angle)])
    turns = Slerp(trajectory[:, 0], Rotation.from_quat(trajectory[:, 4:8]))
    taken = {camera: np.arange(101.0, 122.0, 0.25) + shift for camera, shift in (('front', 0.0), ('back', 0.11))}
    level = {camera: np.cumsum(rng.normal(0, 0.12, len(taken[camera]))) + (0.5 if camera == 'back' else 0.0) for camera in CAMERAS}
    for camera, (R, t) in CAMERAS.items():
        (folder / camera).mkdir()
        for i, moment in enumerate(taken[camera]):
            to_world = turns(moment).as_matrix() @ R.T
            position = np.array([np.interp(moment, trajectory[:, 0], trajectory[:, k]) for k in (1, 2, 3)])
            colour = paint(hit(position - to_world @ t, ray @ to_world.T)) * np.exp(level[camera][i])
            small = (srgb(colour)[:, ::-1] * 255).round().astype(np.uint8).reshape(SIZE[1] // 8, SIZE[0] // 8, 3)
            cv2.imwrite(str(folder / camera / f'{i:06d}.jpg'), cv2.resize(small, SIZE, interpolation=cv2.INTER_NEAREST))
    return folder, trajectory, points, point_times, taken, level


def stamped(taken, early):
    return {camera: [(f'{camera}/{i:06d}.jpg', moment - early[camera]) for i, moment in enumerate(moments)]
            for camera, moments in taken.items()}


def test_camera_clock_finds_the_delay_of_each_camera(room):
    folder, trajectory, points, point_times, taken, _ = room
    early = {'front': 0.091, 'back': 0.181}
    messages = []
    offsets, how = eagle_photos.camera_clock(stamped(taken, early), CALIBRATION, trajectory, points, point_times, folder,
                                             image_size=SIZE, log=messages.append)
    assert how == {'front': 'measured', 'back': 'measured'} and len(messages) == 2
    for camera in early:
        assert offsets[camera] == pytest.approx(early[camera], abs=0.012)


def test_camera_clock_falls_back_without_evidence(room):
    folder, trajectory, points, point_times, taken, _ = room
    frames = stamped(taken, {'front': 0.0, 'back': 0.0})
    few = {camera: items[:5] for camera, items in frames.items()}
    for frames, n in ((few, len(points)), (frames, 2000)):            # too few photos; too few points
        offsets, how = eagle_photos.camera_clock(frames, CALIBRATION, trajectory, points[:n], point_times[:n], folder, image_size=SIZE)
        assert set(how.values()) == {'usual offset'} and set(offsets.values()) == {eagle_photos.FRAME_S}


def test_camera_clock_looks_where_there_are_photos():
    """Photos of the first 40 seconds only, while the scanner turns faster later on."""
    trajectory = walk(300.0)
    trajectory[400:, 4:8] = Rotation.from_rotvec(np.outer(np.arange(2600) * 0.075, [0, 0, 1])).as_quat()
    parts = eagle_photos._clock_photos({'front': [('', 100 + t) for t in np.arange(0, 40, 0.1)]}, trajectory)
    assert parts and all(100 <= start < end <= 143 for start, end in parts)


def test_photos_are_read_from_any_folder(room, tmp_path, monkeypatch):
    """On Windows cv2.imread gives nothing back for a folder with an umlaut in its name."""
    folder = tmp_path / 'Büro 3'
    folder.mkdir()
    source = room[0] / 'front' / '000003.jpg'
    (folder / 'a.jpg').write_bytes(source.read_bytes())
    (folder / 'empty.jpg').write_bytes(b'')
    expected = cv2.imread(str(source), cv2.IMREAD_REDUCED_COLOR_8)
    monkeypatch.setattr(cv2, 'imread', lambda *_: None)
    assert (eagle_photos._read_photo(folder / 'a.jpg', cv2.IMREAD_REDUCED_COLOR_8) == expected).all()
    assert eagle_photos._fine_pattern(folder / 'a.jpg').shape == expected.shape[:2]
    assert eagle_photos._fine_pattern(folder / 'empty.jpg') is None and eagle_photos._fine_pattern(folder / 'none.jpg') is None


@pytest.mark.skipif(not vulkan_engine.vulkan_status()['ready'], reason='no colour program or no graphics chip for it')
@pytest.mark.parametrize('place', ['cam1', 'Büro 3'])                  # upstream's name for a camera; not ASCII
def test_the_whole_colour_step(room, tmp_path, place):
    """From photos, map and factory calibration to a coloured cloud, with the real program (Metal or Vulkan)."""
    folder, trajectory, points, point_times, taken, _ = room
    slam, work = tmp_path / place / 'slam', tmp_path / place / 'scan.work'
    for part in (slam / 'pcd', slam / 'result', work / 'images' / 'front', work / 'images' / 'back'):
        part.mkdir(parents=True)
    raw = np.column_stack([points, np.ones(len(points))]).astype('<f4')
    (slam / 'pcd' / 'all_raw_points.pcd').write_bytes(
        f'VERSION 0.7\nFIELDS x y z intensity\nSIZE 4 4 4 4\nTYPE F F F F\nCOUNT 1 1 1 1\nWIDTH {len(raw)}\nHEIGHT 1\n'
        f'POINTS {len(raw)}\nDATA binary\n'.encode() + raw.tobytes())
    np.savetxt(slam / 'result' / 'path.txt', trajectory, fmt='%.9f')
    rows = [f'{pose[0]:.3f},{2500 * i},2500\n' for i, pose in enumerate(trajectory)]
    (slam / 'scan_ranges.csv').write_text('timestamp,point_start,point_count\n' + ''.join(rows))
    scale, frames = 2.5, stamped(taken, {'front': 0.091, 'back': 0.181})           # the scanner's photos have 4000 x 3000 pixels
    for items in frames.values():
        for name, _ in items:
            cv2.imencode('.jpg', cv2.resize(cv2.imread(str(folder / name)), None, fx=scale, fy=scale,
                                            interpolation=cv2.INTER_NEAREST))[1].tofile(work / 'images' / name)
    (work / 'images' / 'frames.json').write_text(json.dumps(frames))
    calibration = {'camera_info': {}, 'out_put': {}}
    for camera, (R, t) in CAMERAS.items():
        calibration['camera_info'][camera] = {'K': [scale * FOCAL, 0, 1999.5, 0, scale * FOCAL, 1499.5, 0, 0, 1], 'coeff': [0.0] * 4}
        calibration['out_put'][camera] = {'transform_matrix': np.block([[R, t[:, None]], [np.zeros((1, 3)), 1]]).tolist()}
    (tmp_path / 'calib.json').write_text(json.dumps(calibration))
    report = colorize(slam, [], tmp_path / 'calib.json', work, cameras=('front', 'back'), rotations=None)
    assert report['camera_clock_found'] == {'front': 'measured', 'back': 'measured'}
    assert report['camera_clock_ms'] == pytest.approx({'front': 91, 'back': 181}, abs=12)
    assert report['colored_fraction'] > 0.99
    cloud = np.frombuffer((work / 'colored.ply').read_bytes().split(b'end_header\n', 1)[1], [('at', '<f4', 3), ('rgb', 'u1', 3)])
    level, truth = cloud['rgb'] / 255.0, srgb(paint(points))
    clear = ((level > 0.05) & (level < 0.95) & (truth < 0.95)).all(axis=1)
    off = np.log(linear(level[clear])) - np.log(linear(truth[clear]))
    assert len(cloud) == len(points) and clear.mean() > 0.95
    assert off.std() < 0.25                                            # 0.17; without the brightness correction 0.41
    assert (off - off.mean(axis=1, keepdims=True)).std() < 0.03        # the hue: 0.01


def test_a_long_scan_is_cut_so_that_nothing_is_missing():
    """Each part's job must hold every point its photos see, stay small, and the parts must cover the scan once."""
    rng = np.random.default_rng(3)
    counts = rng.integers(0, 60, 6000)                                 # ten minutes, ten scans a second, uneven
    counts[2000:2300] = 0                                              # half a minute without a single point
    times = np.repeat(100 + np.arange(6000) * 0.1, counts)
    window, most = 6.0, 20_000
    slices = vulkan_engine.time_slices(times, window, most)
    assert len(slices) > 5 and slices[0][0] == 0 and slices[-1][1] == len(times)
    assert all(before[1] == after[0] for before, after in zip(slices, slices[1:]))
    for start, end, first, last in slices:
        assert start < end and last - first <= most
        needed = (times >= times[start] - 2 * window) & (times <= times[end - 1] + 2 * window)
        assert first <= np.flatnonzero(needed)[0] and last > np.flatnonzero(needed)[-1]
    assert vulkan_engine.time_slices(times, window, len(times)) == [(0, len(times), 0, len(times))]    # short: in one go
    dense = vulkan_engine.time_slices(times, window, 10)               # more points a second than fit: still gets on
    assert dense[-1][1] == len(times) and len(dense) <= 600 / (2 * window) + 1


@pytest.mark.skipif(not vulkan_engine.vulkan_status()['ready'], reason='no colour program or no graphics chip for it')
def test_a_long_scan_gets_the_same_colours_in_parts(room, monkeypatch):
    folder, trajectory, points, point_times, taken, _ = room
    views, times = build_views(stamped(taken, {'front': 0.0, 'back': 0.0}), CALIBRATION, trajectory, folder)
    rng = np.random.default_rng(4)
    options = dict(view_ranks=rng.uniform(0.2, 1, len(views)), view_covered=rng.random((len(views), 24, 32)) < 0.3, time_scale=1.0,
                   photometric={vulkan_engine._photo_key(view[0]): {'log_gain': [float(rng.normal(0, 0.3))] * 3} for view in views})
    whole = vulkan_engine.colorize_views(points, views, folder, point_times=point_times, view_times=times, time_window=1.0, **options)
    messages = []
    parts = vulkan_engine.colorize_scan(points, views, folder, point_times, times, 1.0, most=250_000, log=messages.append, **options)
    assert len(messages) >= 3 and messages[0] == f'Colouring the points, part 1 of {len(messages)}'
    assert (whole != 180).any(axis=1).mean() > 0.5
    assert (whole == parts).all()                                      # the same to the last bit, across every cut
    monkeypatch.setattr(vulkan_engine, 'colorize_views', lambda *_, **__: None)
    assert vulkan_engine.colorize_scan(points, views, folder, point_times, times, 1.0, most=250_000, **options) is None


def test_exposure_gains_follow_the_brightness(room):
    folder, trajectory, points, point_times, taken, level = room
    views, times = build_views(stamped(taken, {'front': 0.0, 'back': 0.0}), CALIBRATION, trajectory, folder)
    gains, covered = eagle_photos.compare_photos(views, times, points, point_times, image_size=SIZE)
    truth = np.array([level[path.parent.name][int(path.stem)] for path, *_ in views])
    truth -= np.median(truth)
    assert gains.shape == (len(views), 3)
    left = truth[:, None] - gains
    assert np.std(left) < 0.55 * np.std(truth)                        # each photo keeps part of its own exposure
    # EXPOSURE_KEEP leaves two photos of the same place with 0.3 / 1.3 of their difference, and a bit more in a long row
    near = np.abs(np.diff(truth)) > 0.3
    assert np.abs(np.diff(left, axis=0)[near]).mean() < 0.45 * np.abs(np.diff(truth)[near]).mean()
    assert covered.shape == (len(views), 24, 32) and covered[:, 8:16, 12:20].mean() < 0.02      # nothing in the way


def test_what_stands_in_front_is_found(room, tmp_path):
    """Whoever carries the scanner, a visitor in the way for a second, and one who stands too near for the laser."""
    folder, trajectory, points, point_times, taken, _ = room
    body, visitor = (slice(480, 1000), slice(550, 800)), (slice(450, 700), slice(850, 1000))    # rows, columns
    for camera, moments in taken.items():
        (tmp_path / camera).mkdir()
        for i in range(len(moments)):
            photo = cv2.imread(str(folder / camera / f'{i:06d}.jpg'))
            if camera == 'back':
                photo[body] = (40, 30, 25)
            elif 30 <= i < 34:
                photo[visitor] = (120, 150, 235)
            cv2.imwrite(str(tmp_path / camera / f'{i:06d}.jpg'), photo)
    views, times = build_views(stamped(taken, {'front': 0.0, 'back': 0.0}), CALIBRATION, trajectory, tmp_path)
    back = np.array([path.parent.name == 'back' for path, *_ in views])
    number = np.array([int(path.stem) for path, *_ in views])
    # the laser gets nothing back from the body behind it ...
    pose = np.searchsorted(trajectory[:, 0], point_times)
    ray = points - trajectory[pose, 1:4]
    params, R, t = CALIBRATION['back']
    on_scanner = np.einsum('nji,nj->ni', Rotation.from_quat(trajectory[pose, 4:8]).as_matrix(), ray)
    u, v, _, depth = eagle_photos._project(params, on_scanner @ R.T + t)
    gone = (depth > 0) & (v > body[0].start) & (v < body[0].stop) & (u > body[1].start) & (u < body[1].stop)
    # ... nor from someone 0.7 m in front of one photo; that photo is left as it is, so only the laser can tell
    _, R_cw, centre, _ = views[np.flatnonzero(~back & (number == 62))[0]]
    someone = centre + 0.7 * R_cw[2] - trajectory[pose, 1:4]
    along = np.einsum('ni,ni->n', someone, ray) / np.einsum('ni,ni->n', ray, ray)
    aside = np.linalg.norm(someone - along[:, None] * ray, axis=1)
    gone |= (np.abs(point_times - taken['front'][62]) < 1.5) & (along > 0) & (aside < 0.45)
    _, covered = eagle_photos.compare_photos(views, times, points[~gone], point_times[~gone], image_size=SIZE)
    visited, passed = ~back & (number >= 30) & (number < 34), ~back & (number == 62)
    empty = ~back & (np.abs(number - 32) > 6) & (np.abs(number - 62) > 8)
    assert covered[back][:, 10:19, 11:16].mean() > 0.97               # cells of 50 pixels, those wholly on the body
    assert covered[visited][:, 9:14, 17:20].mean() > 0.9
    assert covered[passed][:, 10:14, 14:18].mean() > 0.9
    assert covered[empty][:, 8:16, 12:20].mean() < 0.02
    assert covered[back][:, 6:18, 18:24].mean() < 0.02


def test_a_nearly_black_photo_does_not_stop_the_colouring(tmp_path):
    views = []
    for name, value in (('bright', 245), ('also bright', 245), ('hand over the lens', 12)):
        cv2.imwrite(str(tmp_path / f'{name}.png'), np.full((SIZE[1], SIZE[0], 3), value, np.uint8))
        views.append((tmp_path / f'{name}.png', np.eye(3), np.zeros(3), CALIBRATION['front'][0]))
    points = np.repeat(np.random.default_rng(0).uniform((-1, -1, 2), (1, 1, 2.01), (300, 3)), 5, axis=0)
    gains, _ = eagle_photos.compare_photos(views, [0.0, 0.1, 0.2], points, np.zeros(1500), image_size=SIZE)
    assert np.abs(gains).max() <= eagle_photos.EXPOSURE_LIMIT         # over 4 the colour program would refuse the job
    assert gains[2, 0] == -eagle_photos.EXPOSURE_LIMIT and gains[0] == pytest.approx(gains[1])


def test_photos_without_anything_to_go_by():
    gains, covered = eagle_photos.compare_photos([], [], np.zeros((0, 3)), np.zeros(0))
    assert gains.shape == (0, 3) and covered.shape == (0, 24, 32)
    view = ('missing.jpg', np.eye(3), np.zeros(3), CALIBRATION['front'][0])
    points = np.repeat(np.random.default_rng(0).uniform(1, 2, (100, 3)), 5, axis=0)
    gains, covered = eagle_photos.compare_photos([view, view], [0.0, 1.0], points, np.zeros(500))
    assert not gains.any() and not covered.any()


def test_steady_photos_rank_higher():
    trajectory = walk(10.0)
    trajectory[50:, 4:8] = trajectory[50, 4:8]                        # stands still after five seconds
    still, turning = eagle_photos.steadiness(trajectory, np.array([108.0, 102.0]))
    assert still == pytest.approx(1.0) and turning < 0.5
