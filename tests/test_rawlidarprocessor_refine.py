"""Thinning and smoothing (rawlidarprocessor/refine.py), and the noise filter, all off by default."""
import json

import numpy as np
import pytest

from rawlidarprocessor import refine, settings as settings_module


def test_off_by_default():
    assert settings_module.DEFAULTS['thin_spacing_cm'] == 0
    assert settings_module.DEFAULTS['smooth'] == 'off'
    assert settings_module.DEFAULTS['noise_filter'] == 'off'


def test_bad_saved_thinning_falls_back(tmp_path, monkeypatch):
    target = tmp_path / 'settings.json'
    target.write_text(json.dumps({'thin_spacing_cm': 7.5, 'smooth': True}), encoding='utf-8')
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(target))
    loaded = settings_module.load()
    assert loaded['thin_spacing_cm'] == 0 and loaded['smooth'] == 'gentle'  # the old tick


def test_thin_keeps_one_measured_point_per_cube():
    rng = np.random.default_rng(0)
    points = rng.uniform(0, 1, (20000, 3)).astype(np.float32)
    rgb = rng.integers(0, 255, (20000, 3), dtype=np.uint8)
    kept, kept_rgb = refine.thin(points, rgb, 0.1)
    cells = np.floor((kept - points.min(axis=0)) / 0.1).astype(int)
    assert len(np.unique(cells, axis=0)) == len(kept)                 # one per cube
    assert 900 <= len(kept) <= 1331
    rows = {tuple(p): tuple(c) for p, c in zip(points.tolist(), rgb.tolist())}
    assert all(rows[tuple(p)] == tuple(c) for p, c in zip(kept.tolist(), kept_rgb.tolist()))  # real points


def test_thin_off_returns_everything():
    points = np.zeros((5, 3), np.float32)
    assert len(refine.thin(points, np.zeros((5, 3), np.uint8), 0)[0]) == 5


def _wall_and_corner(rng, noise):
    """A 2 m x 2 m wall (x = 0) meeting a floor (z = 0) along y, with noise in metres."""
    count = 60000
    wall = np.column_stack([np.zeros(count), rng.uniform(0, 2, count), rng.uniform(0, 2, count)])
    floor = np.column_stack([rng.uniform(0, 2, count), rng.uniform(0, 2, count), np.zeros(count)])
    clean = np.vstack([wall, floor])
    normal = np.vstack([np.tile([1, 0, 0], (count, 1)), np.tile([0, 0, 1], (count, 1))])
    noisy = clean + normal * rng.normal(0, noise, (2 * count, 1))
    return clean, noisy.astype(np.float32), normal


@pytest.mark.parametrize('level', settings_module.SMOOTH_CHOICES[1:])
def test_smooth_flattens_surfaces_and_keeps_the_corner(level):
    rng = np.random.default_rng(1)
    clean, noisy, normal = _wall_and_corner(rng, 0.008)
    smoothed, summary = refine.smooth(noisy, level=level)
    before = np.abs(np.einsum('ij,ij->i', noisy - clean, normal))
    after = np.abs(np.einsum('ij,ij->i', smoothed - clean, normal))
    away = (clean[:, 0] > 0.2) | (clean[:, 2] > 0.2)                  # clear of the corner
    assert np.median(after[away]) < 0.5 * np.median(before[away])
    assert np.abs(smoothed - noisy).max() <= refine.SMOOTH_LEVELS[level].max_move_m + 1e-5
    corner = (clean[:, 0] < 0.05) & (clean[:, 2] < 0.05)
    assert np.percentile(after[corner], 90) < 0.03                    # the corner is not rounded off
    assert summary['points_moved_over_1mm'] > 0


def test_refine_writes_the_thinned_cloud(tmp_path):
    from raven_app.eagle_cameras import write_ply
    rng = np.random.default_rng(2)
    points = rng.uniform(0, 1, (5000, 3)).astype(np.float32)
    write_ply(tmp_path / 'in.ply', points, np.full((5000, 3), 128, np.uint8))
    summary = refine.refine(tmp_path / 'in.ply', tmp_path / 'out.ply', {'thin_spacing_cm': 20.0, 'smooth': 'off'})
    out, rgb = refine.read_ply(tmp_path / 'out.ply')
    assert summary['points_before'] == 5000 and summary['points_after'] == len(out) <= 125
    assert (rgb == 128).all()


@pytest.mark.parametrize('flag, value', [(['--thin', '2'], 2.0), ([], 0.0)])
def test_command_line_thin_flag(flag, value, monkeypatch, tmp_path):
    from rawlidarprocessor import __main__ as cli
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 's.json'))
    seen = {}
    monkeypatch.setattr(cli, '_single', lambda capture, output, settings: seen.update(settings) or 0)
    cli.main([str(tmp_path / 'missing'), str(tmp_path / 'out'), *flag, '--smooth'])
    assert seen['thin_spacing_cm'] == value and seen['smooth'] == 'gentle'


@pytest.mark.parametrize('level', ['standard', 'strong'])
def test_curved_smoothing_keeps_a_pipe_its_size(level):
    rng = np.random.default_rng(3)
    angle, along = rng.uniform(0, 2 * np.pi, 90000), rng.uniform(0, 1.5, 90000)
    radius = 0.1 + rng.normal(0, 0.008, 90000)
    pipe = np.column_stack([radius * np.cos(angle), along, radius * np.sin(angle)]).astype(np.float32)
    error = np.hypot(*refine.smooth(pipe, level=level)[0][:, [0, 2]].T) - 0.1
    assert abs(error.mean()) < 0.002 and error.std() < 0.004


def test_noise_filter_drops_strays_and_clumps_but_not_the_wall():
    rng = np.random.default_rng(4)
    wall = np.column_stack([np.zeros(40000), rng.uniform(0, 2, 40000), rng.uniform(0, 2, 40000)])
    strays = np.column_stack([np.linspace(1, 9, 9), np.zeros(9), np.zeros(9)])
    clump = np.array([5.0, 5, 5]) + rng.uniform(0, 0.04, (30, 3))
    points = np.vstack([wall, strays, clump]).astype(np.float32)
    light, _ = refine.drop_noise(points, 'light')
    assert light[:40000].all() and not light[40000:40009].any() and light[40009:].all()
    standard, summary = refine.drop_noise(points, 'standard')
    assert standard[:40000].all() and not standard[40000:].any()
    assert summary == {'stray_points': 9, 'clump_points': 30}


def test_removing_every_point_is_an_error(tmp_path):
    from raven_app.eagle_cameras import write_ply
    write_ply(tmp_path / 'in.ply', np.arange(30, dtype=np.float32).reshape(10, 3), np.zeros((10, 3), np.uint8))
    with pytest.raises(ValueError, match='lighter'):
        refine.refine(tmp_path / 'in.ply', tmp_path / 'out.ply', {'noise_filter': 'light'})


@pytest.mark.parametrize('extra, noise, smooth', [
    (['--noise-filter', 'light', '--smooth', 'strong'], 'light', 'strong'), (['--smooth'], 'off', 'gentle'), ([], 'off', 'off')])
def test_command_line_levels(extra, noise, smooth, monkeypatch, tmp_path):
    from rawlidarprocessor import __main__ as cli
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 's.json'))
    seen = {}
    monkeypatch.setattr(cli, '_single', lambda capture, output, settings: seen.update(settings) or 0)
    cli.main([*extra, str(tmp_path / 'missing'), str(tmp_path / 'out')])       # a bare --smooth before the folders
    assert seen['noise_filter'] == noise and seen['smooth'] == smooth


def _scene():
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
    return scene[:, :3].astype(np.float32), scene[:, 3].astype(np.float32), scene[:, 4], scene[:, 5].astype(int)


@pytest.mark.parametrize('level', settings_module.STEAM_CHOICES[1:])
def test_steam_filter_drops_only_what_is_dim_and_brief(level):
    points, intensity, times, kind = _scene()
    keep, summary = refine.drop_steam(points, intensity, times, level)
    assert not keep[kind == 1].any()
    assert keep[kind == 0].all() and keep[kind == 2].all()
    assert summary == {'steam_points': int((kind == 1).sum())}


def _write_map(folder, points, intensity, times):
    (folder / 'pcd').mkdir(parents=True)
    raw = np.column_stack([points, intensity]).astype('<f4')
    bad = np.full((1, 4), np.nan, '<f4')                            # the colour step drops such rows
    raw = np.vstack([raw[:5], bad, raw[5:]])
    times = np.insert(times, 5, times[4])
    header = (f'VERSION 0.7\nFIELDS x y z intensity\nSIZE 4 4 4 4\nTYPE F F F F\nCOUNT 1 1 1 1\nWIDTH {len(raw)}\n'
              f'HEIGHT 1\nPOINTS {len(raw)}\nDATA binary\n')
    (folder / 'pcd' / 'all_raw_points.pcd').write_bytes(header.encode() + raw.tobytes())
    stamps, starts, counts = np.unique(times, return_index=True, return_counts=True)
    np.savetxt(folder / 'scan_ranges.csv', np.column_stack([stamps, starts, counts]), delimiter=',',
               header='timestamp,point_start,point_count', comments='', fmt='%.3f')


def test_refine_reads_intensity_and_time_from_the_map(tmp_path):
    from raven_app.eagle_cameras import write_ply
    points, intensity, times, kind = _scene()
    _write_map(tmp_path / 'slam', points, intensity, times)
    write_ply(tmp_path / 'in.ply', points, np.zeros((len(points), 3), np.uint8))
    summary = refine.refine(tmp_path / 'in.ply', tmp_path / 'out.ply', {'steam_filter': 'standard'},
                            slam_dir=tmp_path / 'slam')
    assert summary['points_after'] == (kind != 1).sum()
    write_ply(tmp_path / 'other.ply', points[::-1], np.zeros((len(points), 3), np.uint8))
    with pytest.raises(ValueError, match='match'):                  # a cloud from another map
        refine.refine(tmp_path / 'other.ply', tmp_path / 'out.ply', {'steam_filter': 'standard'},
                      slam_dir=tmp_path / 'slam')


def test_command_line_steam_filter(monkeypatch, tmp_path):
    from rawlidarprocessor import __main__ as cli
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(tmp_path / 's.json'))
    seen = {}
    monkeypatch.setattr(cli, '_single', lambda capture, output, settings: seen.update(settings) or 0)
    cli.main(['--steam-filter', 'gentle', str(tmp_path / 'missing'), str(tmp_path / 'out')])
    assert seen['steam_filter'] == 'gentle' and settings_module.DEFAULTS['steam_filter'] == 'off'
