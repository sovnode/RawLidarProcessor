"""Clean-up before export (rawlidarprocessor/refine.py and native/cloud_refine), all off by default."""
import json
import subprocess

import numpy as np
import pytest

from raven_app.eagle_cameras import write_ply
from rawlidarprocessor import pipeline, refine, settings as settings_module

try:
    TOOL = str(pipeline.tool('cloud_refine'))
except pipeline.PipelineError:
    TOOL = None
needs_tool = pytest.mark.skipif(TOOL is None, reason='cloud_refine is not built')


# ---------------------------------------------------------------- settings and command line

def test_off_by_default():
    defaults = settings_module.DEFAULTS
    assert defaults['thin_spacing_cm'] == 0
    assert all(defaults[key] == 'off' for key in ('steam_filter', 'moving_filter', 'noise_filter', 'smooth'))
    assert refine.options(defaults) == []


def test_options_for_every_step():
    chosen = {'steam_filter': 'gentle', 'moving_filter': 'standard', 'noise_filter': 'light', 'smooth': 'strong',
              'thin_spacing_cm': 0.5}
    assert refine.options(chosen) == ['--steam', 'gentle', '--moving', 'standard', '--noise', 'light',
                                      '--smooth', 'strong', '--thin', '0.005']


def test_bad_saved_values_fall_back(tmp_path, monkeypatch):
    target = tmp_path / 'settings.json'
    target.write_text(json.dumps({'thin_spacing_cm': 7.5, 'smooth': True, 'moving_filter': 'everything'}), encoding='utf-8')
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(target))
    loaded = settings_module.load()
    assert loaded['thin_spacing_cm'] == 0 and loaded['moving_filter'] == 'off'
    assert loaded['smooth'] == 'gentle'                               # the tick box of earlier versions


@pytest.mark.parametrize('flags, expected', [
    (['--thin', '2', '--smooth'], {'thin_spacing_cm': 2.0, 'smooth': 'gentle'}),
    (['--smooth'], {'thin_spacing_cm': 0.0, 'smooth': 'gentle', 'noise_filter': 'off'}),       # just before the folders
    (['--noise-filter', 'light', '--smooth', 'strong'], {'noise_filter': 'light', 'smooth': 'strong'}),
    (['--steam-filter', 'gentle'], {'steam_filter': 'gentle', 'moving_filter': 'off'}),
    (['--moving-filter', 'standard'], {'moving_filter': 'standard', 'smooth': 'off'}),
    ([], {'noise_filter': 'off', 'smooth': 'off', 'steam_filter': 'off', 'moving_filter': 'off', 'thin_spacing_cm': 0.0})])
def test_command_line(flags, expected, monkeypatch, tmp_path):
    from rawlidarprocessor import __main__ as cli
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 's.json'))
    seen = {}
    monkeypatch.setattr(cli, '_single', lambda capture, output, settings: seen.update(settings) or 0)
    cli.main([*flags, str(tmp_path / 'missing'), str(tmp_path / 'out')])
    assert {key: seen[key] for key in expected} == expected


# ---------------------------------------------------------------- the program

def read_ply(path):
    data = path.read_bytes()
    header, body = data.split(b'end_header\n', 1)
    vertex = np.frombuffer(body, [('at', '<f4', 3), ('rgb', 'u1', 3)])
    assert int(header.split(b'element vertex ')[1].split(b'\n')[0]) == len(vertex)
    return vertex['at'], vertex['rgb']


def write_map(folder, points, intensity, times, scanner=None):
    """The files the map builder leaves behind. times ascend; scanner is its position, one row per point."""
    (folder / 'pcd').mkdir(parents=True)
    (folder / 'result').mkdir()
    raw = np.column_stack([points, intensity]).astype('<f4')
    raw = np.vstack([raw[:5], np.full((1, 4), np.nan, '<f4'), raw[5:]])         # the colour step drops such rows
    scanner = np.zeros((len(points), 3)) if scanner is None else np.asarray(scanner, float)
    times, scanner = np.insert(times, 5, times[4]), np.insert(scanner, 5, scanner[4], axis=0)
    header = (f'VERSION 0.7\nFIELDS x y z intensity\nSIZE 4 4 4 4\nTYPE F F F F\nCOUNT 1 1 1 1\nWIDTH {len(raw)}\n'
              f'HEIGHT 1\nPOINTS {len(raw)}\nDATA binary\n')
    (folder / 'pcd' / 'all_raw_points.pcd').write_bytes(header.encode() + raw.tobytes())
    stamps, starts, counts = np.unique(times, return_index=True, return_counts=True)
    np.savetxt(folder / 'scan_ranges.csv', np.column_stack([stamps, starts, counts]), delimiter=',',
               header='timestamp,point_start,point_count', comments='', fmt='%.3f')
    np.savetxt(folder / 'result' / 'path.txt', np.column_stack([stamps, scanner[starts], np.tile([0, 0, 0, 1], (len(stamps), 1))]))
    return folder


def clean(tmp_path, points, *options, slam=None):
    """Runs cloud_refine; returns (which points of the input are left, their new positions, summary)."""
    write_ply(tmp_path / 'in.ply', np.asarray(points, np.float32), np.zeros((len(points), 3), np.uint8))
    command = [TOOL, '--in', str(tmp_path / 'in.ply'), '--out', str(tmp_path / 'out.ply'), '--source', str(tmp_path / 'source'), *options]
    if slam:
        command += ['--scans', str(slam / 'scan_ranges.csv'), '--path', str(slam / 'result' / 'path.txt'),
                    '--map', str(slam / 'pcd' / 'all_raw_points.pcd')]
    done = subprocess.run(command, capture_output=True, text=True, encoding='utf-8')
    assert done.returncode == 0, done.stdout[-500:]
    summary = json.loads(done.stdout.split('SUMMARY ')[1])
    source, (moved, _) = np.fromfile(tmp_path / 'source', '<u4').astype(int), read_ply(tmp_path / 'out.ply')
    assert summary['points_before'] == len(points) and summary['points_after'] == len(moved) == len(source)
    order = np.argsort(source)
    return source[order], moved[order], summary


@needs_tool
def test_thinning_keeps_one_measured_point_per_cube(tmp_path):
    points = np.random.default_rng(0).uniform(0, 1, (20000, 3)).astype(np.float32)
    left, kept, _ = clean(tmp_path, points, '--thin', '0.1')
    assert (kept == points[left]).all()                               # real points, where they were measured
    cubes = np.floor((kept.astype(float) - points.min(axis=0)) / 0.1).astype(int)
    assert len(np.unique(cubes, axis=0)) == len(kept) and 900 <= len(kept) <= 1331


@needs_tool
def test_refine_reports_and_keeps_the_colours(tmp_path):
    folder = tmp_path / 'Büro 3'                                      # names outside ASCII
    folder.mkdir()
    rng = np.random.default_rng(2)
    points, rgb = rng.uniform(0, 1, (5000, 3)).astype(np.float32), rng.integers(0, 255, (5000, 3), dtype=np.uint8)
    write_ply(folder / 'in.ply', points, rgb)
    seen = []
    summary = refine.refine(folder / 'in.ply', folder / 'out.ply', {'thin_spacing_cm': 20.0, 'threads': 2},
                            progress=lambda fraction, message: seen.append((fraction, message)))
    out, colours = read_ply(folder / 'out.ply')
    assert summary['points_before'] == 5000 and summary['points_after'] == len(out) <= 125
    known = {tuple(p): tuple(c) for p, c in zip(points.tolist(), rgb.tolist())}
    assert all(known[tuple(p)] == tuple(c) for p, c in zip(out.tolist(), colours.tolist()))
    assert seen[0] == (0.0, 'Reading the cloud') and seen[-1][1] == 'Thinning to one point per 20 cm'
    assert all(0 <= fraction <= 1 for fraction, _ in seen)


@needs_tool
def test_removing_every_point_is_an_error(tmp_path):
    write_ply(tmp_path / 'in.ply', np.arange(30, dtype=np.float32).reshape(10, 3), np.zeros((10, 3), np.uint8))
    with pytest.raises(pipeline.PipelineError, match='lighter'):
        refine.refine(tmp_path / 'in.ply', tmp_path / 'out.ply', {'noise_filter': 'light'})


@needs_tool
def test_noise_filter_drops_strays_and_clumps_but_not_the_wall(tmp_path):
    rng = np.random.default_rng(4)
    wall = np.column_stack([np.zeros(40000), rng.uniform(0, 2, 40000), rng.uniform(0, 2, 40000)])
    strays = np.column_stack([np.linspace(1, 9, 9), np.zeros(9), np.zeros(9)])
    clump = np.array([5.0, 5, 5]) + rng.uniform(0, 0.04, (30, 3))
    points = np.vstack([wall, strays, clump])
    left, _, _ = clean(tmp_path, points, '--noise', 'light')
    assert (left == np.r_[0:40000, 40009:40039]).all()
    left, _, summary = clean(tmp_path, points, '--noise', 'standard')
    assert (left == np.arange(40000)).all()
    assert (summary['noise_filter']['stray_points'], summary['noise_filter']['clump_points']) == (9, 30)


# ---------------------------------------------------------------- smoothing

LEVELS = settings_module.SMOOTH_CHOICES[1:]


@needs_tool
@pytest.mark.parametrize('level', LEVELS)
def test_smoothing_flattens_surfaces_and_keeps_the_corner(level, tmp_path):
    """A wall (x = 0) meeting a floor (z = 0) along y, 1.5 points per square centimetre, 8 mm of noise."""
    rng, count = np.random.default_rng(1), 60000
    wall = np.column_stack([np.zeros(count), rng.uniform(0, 2, count), rng.uniform(0, 2, count)])
    floor = np.column_stack([rng.uniform(0, 2, count), rng.uniform(0, 2, count), np.zeros(count)])
    clean_points = np.vstack([wall, floor])
    normal = np.repeat([[1, 0, 0], [0, 0, 1]], count, axis=0)
    noisy = (clean_points + normal * rng.normal(0, 0.008, (2 * count, 1))).astype(np.float32)
    _, moved, summary = clean(tmp_path, noisy, '--smooth', level)
    error = np.abs(np.einsum('ij,ij->i', moved - clean_points, normal))
    along = np.where(normal[:, 0] == 1, clean_points[:, 2], clean_points[:, 0])                  # distance from the corner
    assert np.sqrt((error[along > 0.2] ** 2).mean()) < (0.004 if level == 'gentle' else 0.002)
    assert np.percentile(error[along < 0.05], 90) < 0.012              # as measured: 0.013
    assert np.linalg.norm(moved - noisy, axis=1).max() < 0.0301
    assert summary['smooth']['points_moved_over_1mm'] > 0


@needs_tool
@pytest.mark.parametrize('level', ['standard', 'strong'])
@pytest.mark.parametrize('radius', [0.1, 0.055])
def test_smoothing_keeps_a_pipe_its_size(level, radius, tmp_path):
    rng, count = np.random.default_rng(3), int(2 * np.pi * radius * 1.0 * 1e5)
    angle, along, distance = rng.uniform(0, 2 * np.pi, count), rng.uniform(0, 1, count), radius + rng.normal(0, 0.006, count)
    _, moved, _ = clean(tmp_path, np.column_stack([distance * np.cos(angle), along, distance * np.sin(angle)]), '--smooth', level)
    middle = (along > 0.15) & (along < 0.85)
    error = np.hypot(moved[middle, 0], moved[middle, 2]) - radius
    assert abs(error.mean()) < 0.0015 and error.std() < 0.0025


@needs_tool
def test_smoothing_keeps_the_two_faces_of_a_panel_apart(tmp_path):
    """A panel 2.5 cm thick, scanned from both sides one after the other."""
    rng, count = np.random.default_rng(5), 40000
    parts = []
    for side in (-1, 1):
        face = np.column_stack([np.full(count, side * 0.0125), rng.uniform(-1, 1, count), rng.uniform(-1, 1, count)])
        parts.append(face + [1, 0, 0] * rng.normal(0, 0.005, (count, 1)))
    points, side = np.vstack(parts), np.repeat([-1, 1], count)
    times = np.sort(np.tile(np.repeat(np.arange(20) * 0.1, count // 20), 2) + np.repeat([0.0, 2.0], count))
    slam = write_map(tmp_path / 'slam', points, np.ones(2 * count), times, np.column_stack([2.0 * side, 0 * side, 0 * side]))
    _, moved, _ = clean(tmp_path, points, '--smooth', 'standard', slam=slam)
    middle = (np.abs(points[:, 1:]) < 0.85).all(axis=1)
    error = moved[middle, 0] - 0.0125 * side[middle]
    assert np.sqrt((error ** 2).mean()) < 0.0015


@needs_tool
def test_loose_points_beside_a_wall_go_and_cables_stay(tmp_path):
    """A wall with 4 points per square centimetre, one with 1, 5 mm cables in front of both, loose points beside the first."""
    rng = np.random.default_rng(7)

    def wall(x, size):
        return np.column_stack([rng.normal(x, 0.005, 90000), rng.uniform(0, size, (90000, 2))])

    def cable(x, y, length, count):
        angle = rng.uniform(np.pi / 2, 3 * np.pi / 2, count)            # the side that the scanner sees
        points = np.column_stack([x + 0.0025 * np.cos(angle), y + 0.0025 * np.sin(angle), rng.uniform(0.1, length, count)])
        return points + rng.normal(0, 0.003, (count, 3))

    loose = np.column_stack([-rng.uniform(0.035, 0.08, 900), rng.uniform(0.1, 1.4, (900, 2))])
    parts = [wall(0, 1.5), loose, cable(-0.05, 0.75, 1.4, 400), wall(10, 3), *(cable(9.97, y, 2.9, 220) for y in (0.5, 1, 1.5, 2, 2.5))]
    points, kind = np.vstack(parts), np.repeat([0, 1, 2, 0, 2, 2, 2, 2, 2], [len(part) for part in parts])
    left, _, summary = clean(tmp_path, points, '--noise', 'light', '--smooth', 'standard')
    gone = 1 - np.bincount(kind[left], minlength=3) / np.bincount(kind)
    assert gone[0] < 0.0005 and gone[1] > 0.4 and gone[2] < 0.03
    assert summary['noise_filter']['stray_points'] + summary['smooth']['loose_points_dropped'] == len(points) - len(left)
    for options in (['--smooth', 'standard'], ['--noise', 'light', '--smooth', 'gentle']):        # not with these
        assert (np.bincount(kind[clean(tmp_path, points, *options)[0]], minlength=3) > np.bincount(kind) - 5).all()


@needs_tool
@pytest.mark.parametrize('spacing, share', [('0.01', 0.92), ('0.02', 0.86)])
def test_thinning_after_smoothing_leaves_few_gaps(spacing, share, tmp_path):
    """Only the points that can stay are smoothed. That should leave nearly as many as smoothing all of them: 0.95, 0.90."""
    rng = np.random.default_rng(6)
    wall = np.column_stack([rng.normal(0, 0.003, 120000), rng.uniform(0, 2, (120000, 2))]).astype(np.float32)
    turn = np.array([[0.8, -0.6, 0], [0.6, 0.8, 0], [0, 0, 1]])
    points = np.vstack([wall @ turn.T, wall[:, [1, 0, 2]] + [3, 0, 0]]).astype(np.float32)       # one slanted, one straight
    _, short, _ = clean(tmp_path, points, '--smooth', 'standard', '--thin', spacing)
    _, smooth, _ = clean(tmp_path, points, '--smooth', 'standard')
    _, long, _ = clean(tmp_path, smooth, '--thin', spacing)
    assert len(short) > share * len(long)                             # with cubes of another grid: 0.87, 0.80


# ---------------------------------------------------------------- steam

def _yard():
    """A dim wall seen all the time, a bright sign seen briefly, and drifting dim steam; 20 s."""
    rng = np.random.default_rng(6)
    parts = []
    for second in range(20):
        wall = np.column_stack([np.zeros(2000), rng.uniform(0, 2, 2000), rng.uniform(0, 2, 2000)])
        steam = rng.uniform(0, 1, (60, 3)) * [0.5, 2, 1] + [3 + 0.5 * second, 0, 3]
        sign = np.column_stack([np.full(300, 5.0), rng.uniform(5, 6, 300), rng.uniform(0, 1, 300)]) if second == 4 \
            else np.zeros((0, 3))
        for kind, xyz, light in ((0, wall, 2.0), (1, steam, 1.0), (2, sign, 80.0)):
            parts.append(np.column_stack([xyz, np.full(len(xyz), light), np.full(len(xyz), second + 0.5),
                                          np.full(len(xyz), kind)]))
    scene = np.vstack(parts)
    return scene[:, :3].astype(np.float32), scene[:, 3], scene[:, 4], scene[:, 5].astype(int)


@needs_tool
@pytest.mark.parametrize('level', settings_module.STEAM_CHOICES[1:])
def test_steam_filter_drops_only_what_is_dim_and_brief(level, tmp_path):
    points, intensity, times, kind = _yard()
    slam = write_map(tmp_path / 'slam', points, intensity, times)
    left, _, summary = clean(tmp_path, points, '--steam', level, slam=slam)
    assert (left == np.flatnonzero(kind != 1)).all()
    assert summary['steam_filter']['steam_points'] == (kind == 1).sum()


@needs_tool
def test_a_cloud_from_another_map_is_an_error(tmp_path):
    points, intensity, times, _ = _yard()
    slam = write_map(tmp_path / 'slam', points, intensity, times)
    write_ply(tmp_path / 'other.ply', points[::-1], np.zeros((len(points), 3), np.uint8))
    with pytest.raises(pipeline.PipelineError, match='match'):
        refine.refine(tmp_path / 'other.ply', tmp_path / 'out.ply', {'steam_filter': 'standard'}, slam_dir=slam)
    with pytest.raises(pipeline.PipelineError, match='scan table'):   # no map at all
        refine.refine(tmp_path / 'other.ply', tmp_path / 'out.ply', {'moving_filter': 'standard'})


# ---------------------------------------------------------------- moving things

def _room(seconds, person, size=(0.25, -1, 0.6)):
    """What a scanner at the origin measures in a 6 x 6 x 3 m room with a post, 20 000 beams a second.

    person(second) is the x, y of someone 1.6 m tall and 0.5 m across, or None; size is the radius,
    bottom and top of something else.
    Returns points, times, and what each beam hit: 0 room, 1 post, 2 person.
    """
    rng, points, times, kinds = np.random.default_rng(7), [], [], []
    for second in range(seconds):
        beam = rng.normal(size=(20000, 3))
        beam /= np.linalg.norm(beam, axis=1, keepdims=True)
        walls = np.array([[-3, 3], [-3, 3], [-1, 2]], float)
        with np.errstate(divide='ignore'):
            far = np.where(beam > 0, walls[:, 1] / beam, walls[:, 0] / beam).min(axis=1)
        kind = np.zeros(len(beam), int)
        for number, centre, radius in ((1, (2.0, 0.5), 0.05), (2, person(second), size[0])):
            if centre is None:
                continue
            flat = np.linalg.norm(beam[:, :2], axis=1)
            along = (beam[:, :2] @ centre) / flat ** 2                # where the beam passes the upright's axis
            miss = np.linalg.norm(beam[:, :2] * along[:, None] - centre, axis=1)
            reach = along - np.sqrt(np.maximum(radius ** 2 - miss ** 2, 0)) / flat
            low, high = (-1, 2) if number == 1 else size[1:]
            hit = (along > 0) & (miss < radius) & (reach < far) & (reach * beam[:, 2] > low) & (reach * beam[:, 2] < high)
            far[hit], kind[hit] = reach[hit], number
        points.append(beam * (far + rng.normal(0, 0.005, len(far)))[:, None])
        times.append(np.sort(np.floor(rng.uniform(0, 10, len(far))) / 10) + second)
        kinds.append(kind)
    return np.vstack(points), np.concatenate(times), np.concatenate(kinds)


@needs_tool
@pytest.mark.parametrize('person', [
    lambda second: (1.5, -1.5) if second < 5 else None,               # stands there, then leaves
    lambda second: (-2.0 + 0.4 * second, 1.5) if second < 10 else None])                  # walks through
def test_moving_filter_takes_the_person_and_nothing_else(person, tmp_path):
    points, times, kind = _room(20, person)
    slam = write_map(tmp_path / 'slam', points, np.ones(len(points)), times)
    left, _, summary = clean(tmp_path, points, '--moving', 'standard', slam=slam)
    gone = np.ones(len(points), bool)
    gone[left] = False
    assert gone[kind == 2].mean() > 0.95
    assert gone[kind == 1].sum() == 0 and gone[kind == 0].mean() < 0.001
    assert summary['moving_filter']['moving_points'] == gone.sum()


@needs_tool
@pytest.mark.parametrize('thing, size', [
    (lambda second: (1.5, -1.5) if second in (20, 21, 26) else None, (0.25, -1, 0.6)),    # someone hidden in between
    (lambda second: (0.5, -0.3) if second in (20, 21) else None, (0.08, 0.1, 0.4))])      # a hand near the scanner
def test_moving_filter_takes_what_was_there_for_a_moment(thing, size, tmp_path):
    points, times, kind = _room(60, thing, size)
    slam = write_map(tmp_path / 'slam', points, np.ones(len(points)), times)
    left, _, _ = clean(tmp_path, points, '--moving', 'standard', slam=slam)
    gone = np.ones(len(points), bool)
    gone[left] = False
    assert gone[kind == 2].mean() > 0.95
    assert gone[kind == 1].sum() == 0 and gone[kind == 0].mean() < 0.001


@needs_tool
def test_moving_filter_keeps_small_things_without_enough_proof(tmp_path):
    points, times, kind = _room(60, lambda second: (1.7, -1.0) if second in (20, 21) else None, (0.08, 0.1, 0.4))
    slam = write_map(tmp_path / 'slam', points, np.ones(len(points)), times)
    left, _, _ = clean(tmp_path, points, '--moving', 'standard', slam=slam)
    assert (kind == 2).sum() > 20 and len(left) == len(points)


@needs_tool
def test_moving_filter_leaves_a_quiet_room_alone(tmp_path):
    points, times, _ = _room(20, lambda second: None)
    slam = write_map(tmp_path / 'slam', points, np.ones(len(points)), times)
    left, _, _ = clean(tmp_path, points, '--moving', 'standard', slam=slam)
    assert len(left) == len(points)
