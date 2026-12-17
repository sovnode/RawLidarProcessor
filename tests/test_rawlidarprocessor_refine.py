"""Thinning and smoothing (rawlidarprocessor/refine.py), both off by default."""
import json

import numpy as np
import pytest

from rawlidarprocessor import refine, settings as settings_module


def test_off_by_default():
    assert settings_module.DEFAULTS['thin_spacing_cm'] == 0
    assert settings_module.DEFAULTS['smooth'] is False


def test_bad_saved_thinning_falls_back(tmp_path, monkeypatch):
    target = tmp_path / 'settings.json'
    target.write_text(json.dumps({'thin_spacing_cm': 7.5, 'smooth': True}), encoding='utf-8')
    monkeypatch.setenv('RAWLIDARPROCESSOR_SETTINGS', str(target))
    loaded = settings_module.load()
    assert loaded['thin_spacing_cm'] == 0 and loaded['smooth'] is True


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


def test_smooth_flattens_surfaces_and_keeps_the_corner():
    rng = np.random.default_rng(1)
    clean, noisy, normal = _wall_and_corner(rng, 0.008)
    smoothed, summary = refine.smooth(noisy)
    before = np.abs(np.einsum('ij,ij->i', noisy - clean, normal))
    after = np.abs(np.einsum('ij,ij->i', smoothed - clean, normal))
    away = (clean[:, 0] > 0.2) | (clean[:, 2] > 0.2)                  # clear of the corner
    assert np.median(after[away]) < 0.5 * np.median(before[away])
    assert np.abs(smoothed - noisy).max() <= refine.SMOOTH_MAX_MOVE_M + 1e-5
    corner = (clean[:, 0] < 0.05) & (clean[:, 2] < 0.05)
    assert np.percentile(after[corner], 90) < 0.03                    # the corner is not rounded off
    assert summary['points_moved_over_1mm'] > 0


def test_refine_writes_the_thinned_cloud(tmp_path):
    from raven_app.eagle_cameras import write_ply
    rng = np.random.default_rng(2)
    points = rng.uniform(0, 1, (5000, 3)).astype(np.float32)
    write_ply(tmp_path / 'in.ply', points, np.full((5000, 3), 128, np.uint8))
    summary = refine.refine(tmp_path / 'in.ply', tmp_path / 'out.ply', {'thin_spacing_cm': 20.0, 'smooth': False})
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
    assert seen['thin_spacing_cm'] == value and seen['smooth'] is True
