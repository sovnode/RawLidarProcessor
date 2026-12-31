"""A cloud comes out of the export level, with Z = 0 on the floor that was walked on, however much its map leans."""
import json
import subprocess

import numpy as np
import pytest

from raven_app.eagle_cameras import write_ply
from rawlidarprocessor import pipeline, settings as settings_module

SETTINGS = {**settings_module.DEFAULTS, 'formats': {ext: ext == 'ply' for ext in settings_module.FORMATS}}


def room(lean):
    """A 12 x 8 m room, 2.4 m high, with a dense table top; the scanner starts 1.5 m above the floor. lean: degrees."""
    random = np.random.default_rng(1)

    def sheet(count, x, y, z):
        return np.c_[random.uniform(*x, count), random.uniform(*y, count), random.uniform(*z, count)]
    points = np.vstack([sheet(150_000, (0, 12), (0, 8), (0, 0)), sheet(400_000, (0, 12), (0, 8), (2.4, 2.4)),
                        sheet(200_000, (2, 4), (2, 3), (0.9, 0.9)),
                        *(sheet(60_000, (x, x), (0, 8), (0, 2.4)) for x in (0, 12)),
                        *(sheet(90_000, (0, 12), (y, y), (0, 2.4)) for y in (0, 8))])
    points += random.normal(0, 0.006, points.shape)
    step = np.linspace(0, 1, 400)
    path = np.c_[1 + 10 * step, 4 + 1.5 * np.sin(6 * step), 1.5 + 0.05 * np.sin(40 * step)]
    a, b = np.radians(lean)
    turn = np.array([[1, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]]) @ np.array(
        [[np.cos(b), 0, np.sin(b)], [0, 1, 0], [-np.sin(b), 0, np.cos(b)]])
    start = path[0].copy()  # a map starts at the scanner
    return (points - start) @ turn.T, (path - start) @ turn.T, turn, -turn @ start


@pytest.fixture
def exporter():
    try:
        subprocess.run([str(pipeline.tool('rcs_export')), '--version'], capture_output=True, check=True)
    except (pipeline.PipelineError, OSError, subprocess.CalledProcessError) as error:
        pytest.skip(f'rcs_export does not run here: {error}')


@pytest.mark.parametrize('with_path', [True, False])
@pytest.mark.parametrize('lean', [(0, 0), (2.5, 0), (-1.5, 3), (6, -4)])
def test_a_leaning_room_comes_out_level(tmp_path, exporter, lean, with_path):
    points, path, turn, floor = room(lean)
    write_ply(tmp_path / 'colored.ply', points, np.full(points.shape, 128, 'u1'))
    if with_path:
        (tmp_path / 'map' / 'result').mkdir(parents=True)
        np.savetxt(tmp_path / 'map' / 'result' / 'scan.txt', np.c_[np.arange(len(path)), path, np.eye(4)[[3] * len(path)]])
        pipeline.walked_path(tmp_path / 'map', tmp_path)
    output, = pipeline.export(tmp_path / 'colored.ply', tmp_path, 'scan', SETTINGS)
    assert output['floor_note'] == '' and output['floor_tilt_removed_deg'] == pytest.approx(np.degrees(
        np.arccos(turn[2, 2])), abs=0.05)
    done = json.loads((tmp_path / 'scan.ply.transform.json').read_text(encoding='utf-8'))
    rotation, shift = np.array(done['rotation3x3']), np.array(done['translation_output_units'])
    assert np.degrees(np.arccos(min(1, rotation[2] @ turn[:, 2]))) < 0.05
    assert abs((rotation @ floor + shift)[2]) < 0.005  # a corner of the true floor


def test_the_path_goes_beside_the_cloud(tmp_path):
    (tmp_path / 'map' / 'result').mkdir(parents=True)
    (tmp_path / 'map' / 'result' / 'scan.txt').write_text('1.5 1 2 3 0 0 0 1\n')
    pipeline.walked_path(tmp_path / 'map', tmp_path)
    assert (tmp_path / 'trj.txt').read_text() == '1.5 1 2 3 0 0 0 1\n'
    pipeline.walked_path(tmp_path / 'no map', tmp_path)
    assert not (tmp_path / 'trj.txt').exists()


@pytest.mark.parametrize('level, said, note', [
    (True, {'floor_note': ''}, ''),
    (True, {'floor_note': 'too few flat walls'}, 'too few flat walls'),
    (True, {}, pipeline.OLD_EXPORTER),  # built before the engine said anything about the floor
    (False, {'floor_note': ''}, ''),
    (False, {}, ''),
])
def test_an_unclear_floor_is_noted(tmp_path, monkeypatch, level, said, note):
    result = {'output_format': 'ply', 'output_rcs': 'scan.ply', 'output_bytes': 1, 'exported_points': 1, 'elapsed_sec': 1}

    def exports(command, log_path, cancel, on_line):
        on_line('RESULT ' + json.dumps({**result, **said}))
        return 0
    monkeypatch.setattr(pipeline, 'tool', lambda name: tmp_path / name)
    monkeypatch.setattr(pipeline, '_run', exports)
    outputs = pipeline.export(tmp_path / 'colored.ply', tmp_path, 'scan', {**SETTINGS, 'level_floor': level})
    assert outputs[0]['floor_note'] == note
    assert pipeline.floor_warning(outputs) == (f'Check the floor: {note}' if note else '')
