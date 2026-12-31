"""The floor that levels a cloud: found under the walked path, not in the fullest slice of the cloud."""
import numpy as np
import pytest

from rawlidarprocessor import floor, pipeline, settings as settings_module
from raven_app.eagle_cameras import write_ply


def room(lean=(0.0, 0.0), ramp=0.0, noise=0.006, seed=1):
    """A 12 x 8 m room, 2.4 m high, with a dense table top; the scanner 1.5 m above the floor. lean: degrees."""
    random = np.random.default_rng(seed)

    def sheet(count, x, y, z):
        return np.c_[[random.uniform(*side, count) if side[0] != side[1] else np.full(count, side[0]) for side in (x, y, z)]].T
    ground = sheet(150_000, (0, 12), (0, 8), (0, 0))
    ground[:, 2] += ramp * np.maximum(0, ground[:, 0] - 6)
    points = np.vstack([ground, sheet(400_000, (0, 12), (0, 8), (2.4, 2.4)), sheet(200_000, (2, 4), (2, 3), (0.9, 0.9)),
                        *(sheet(60_000, (x, x), (0, 8), (0, 2.4)) for x in (0, 12)),
                        *(sheet(90_000, (0, 12), (y, y), (0, 2.4)) for y in (0, 8))])
    points += random.normal(0, noise, points.shape)
    step = np.linspace(0, 1, 400)
    path = np.c_[1 + 10 * step, 4 + 1.5 * np.sin(6 * step), 1.5 + 0.05 * np.sin(40 * step)]
    path[:, 2] += ramp * np.maximum(0, path[:, 0] - 6)
    a, b = np.radians(lean)
    turn = np.array([[1, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]]) @ np.array(
        [[np.cos(b), 0, np.sin(b)], [0, 1, 0], [-np.sin(b), 0, np.cos(b)]])
    start = path[0].copy()  # a map starts at the scanner
    return (points - start) @ turn.T, (path - start) @ turn.T, turn


def degrees_off(found, turn):
    a, b, _ = found['plane']
    up = np.array([-a, -b, 1]) / np.linalg.norm([a, b, 1])
    return np.degrees(np.arccos(min(1, up @ turn[:, 2])))


@pytest.mark.parametrize('lean', [(0, 0), (2.5, 0), (-1.5, 3), (6, -4)])
def test_the_floor_is_found_however_the_map_leans(lean):
    points, path, turn = room(lean)
    found = floor.find(points, path)
    assert degrees_off(found, turn) < 0.05
    assert found['scanner_height_m'] == pytest.approx(1.5, abs=0.03)
    assert found['off_walls_deg'] < 0.2


def test_a_ramp_does_not_tilt_the_map():
    points, path, turn = room((2, 1), ramp=0.05)  # half of the floor climbs at 2.9 degrees
    assert degrees_off(floor.find(points, path), turn) < 0.2


def test_no_floor_no_answer():
    points, path, _ = room()
    assert floor.find(points[points[:, 2] > -0.4], path) is None  # table and ceiling only: not enough under the path
    assert floor.find(points, None) is None
    assert floor.find(points[:10], path) is None


def test_ply_and_path_files(tmp_path):
    points = np.random.default_rng(0).normal(size=(5000, 3)).astype('f4')
    write_ply(tmp_path / 'cloud.ply', points, np.zeros((5000, 3), 'u1'))
    np.testing.assert_allclose(floor.read_ply(tmp_path / 'cloud.ply'), points)
    assert len(floor.read_ply(tmp_path / 'cloud.ply', 1000)) == 1000
    (tmp_path / 'other.ply').write_bytes(b'ply\nformat ascii 1.0\nend_header\n')
    with pytest.raises(ValueError):
        floor.read_ply(tmp_path / 'other.ply')
    assert floor.read_path(tmp_path) is None
    (tmp_path / 'result').mkdir()
    (tmp_path / 'result' / 'scan.txt').write_text('1.5 1 2 3 0 0 0 1\n2.5 4 5 6 0 0 0 1\n')
    np.testing.assert_array_equal(floor.read_path(tmp_path), [[1, 2, 3], [4, 5, 6]])


@pytest.mark.parametrize('level', [True, False])
def test_the_export_is_told_where_the_floor_is(tmp_path, monkeypatch, level):
    seen = []
    monkeypatch.setattr(pipeline, 'tool', lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, '_run', lambda command, *rest: seen.append(command) or 1)
    settings = {**settings_module.DEFAULTS, 'level_floor': level}
    with pytest.raises(pipeline.PipelineError):
        pipeline.export(tmp_path / 'cloud.ply', tmp_path, 'scan', settings, floor=[0.01, -0.02, -1.5])
    if level:
        at = seen[0].index('--floor')
        assert seen[0][at + 1:at + 4] == ['0.01', '-0.02', '-1.5']
    else:
        assert '--floor' not in seen[0] and '--no-level' in seen[0]
