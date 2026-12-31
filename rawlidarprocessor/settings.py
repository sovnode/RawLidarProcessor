"""Persistent user settings, one JSON file per user.

    macOS    ~/Library/Application Support/RawLidarProcessor/settings.json
    Windows  %APPDATA%\\RawLidarProcessor\\settings.json
    other    ~/.config/RawLidarProcessor/settings.json

RAWLIDARPROCESSOR_SETTINGS overrides the path (tests).
"""
import copy
import json
import os
import sys
from pathlib import Path

from . import APP_NAME

#: extension -> label, in the order the app lists them
FORMATS = {
    'e57': 'E57 (ASTM, open exchange)',
    'rcs': 'RCS (Autodesk ReCap / AutoCAD)',
    'las': 'LAS 1.2',
    'ply': 'PLY (binary)',
    'pcd': 'PCD (PCL binary)',
    'pts': 'PTS (text)',
    'xyz': 'XYZ (text)',
}
UNITS = ('meters', 'feet', 'inches', 'mm')
ORIGINS = ('lower-left', 'walk-start', 'raw')
#: 'insta360' is reserved for colouring from Insta360 X-series video (see docs/INSTA360.md)
COLOR_SOURCES = ('eagle', 'insta360')

DEFAULTS = {
    'formats': {'e57': True, 'rcs': True, 'las': False, 'ply': False, 'pcd': False, 'pts': False, 'xyz': False},
    'units': 'meters',          # .rcs is always stored in metres, as Autodesk expects
    'origin': 'lower-left',
    'level_floor': True,
    'square_walls': True,
    'normals': True,
    'color_source': 'eagle',
    'loop_closure': False,
    'steam_filter': 'off',      # drop steam, smoke and dust: off, gentle or standard (see refine.py)
    'moving_filter': 'off',     # drop people and things that moved: off or standard (see refine.py)
    'noise_filter': 'off',      # drop stray points: off, light, standard or strong (see refine.py)
    'thin_spacing_cm': 0.0,     # 0 = keep every point; else one point per cube this size (see refine.py)
    'smooth': 'off',            # move points onto their local surface: off, gentle, standard or strong
    'time_window_s': 6.0,       # a point takes colour only from frames this close to when it was scanned;
                                # left at 6, a Raven scan uses 20 (see pipeline.RAVEN_TIME_WINDOW_S)
    'threads': 0,               # 0 = all cores
    'keep_work_files': True,    # SLAM output and the intermediate coloured cloud, for fast re-export
    'batch_jobs': 0,            # several captures: 0 = automatic, 1 = one at a time, N = up to N at once
    'last_capture_dir': '',
    'last_output_dir': '',
    'last_capture_dirs': [],    # the window's queue when it holds more than one capture
}
#: thinning choices in centimetres (0 = off)
THIN_CHOICES_CM = (0.0, 0.3, 0.5, 1.0, 2.0, 3.0, 5.0)
#: levels of the other clean-up steps; native/cloud_refine/main.cpp holds what each one does
STEAM_CHOICES = ('off', 'gentle', 'standard')
MOVING_CHOICES = ('off', 'standard')
NOISE_CHOICES = ('off', 'light', 'standard', 'strong')
SMOOTH_CHOICES = ('off', 'gentle', 'standard', 'strong')
#: choices for batch_jobs offered in the window and on the command line
MAX_BATCH_JOBS = 4


def path():
    override = os.environ.get('RAWLIDARPROCESSOR_SETTINGS')
    if override:
        return Path(override)
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Application Support'
    elif os.name == 'nt':
        base = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
    else:
        base = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return base / APP_NAME / 'settings.json'


def load():
    """Saved settings over the defaults; unknown or wrongly typed entries are ignored."""
    settings = copy.deepcopy(DEFAULTS)
    try:
        saved = json.loads(path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return settings
    if not isinstance(saved, dict):
        return settings
    if isinstance(saved.get('smooth'), bool):  # an on/off tick until 2026-12-22
        saved['smooth'] = 'gentle' if saved['smooth'] else 'off'
    for key, default in DEFAULTS.items():
        value = saved.get(key)
        if key == 'formats':
            if isinstance(value, dict):
                settings[key].update({k: bool(v) for k, v in value.items() if k in FORMATS})
        elif isinstance(default, list):
            if isinstance(value, list):
                settings[key] = [item for item in value if isinstance(item, str)]
        elif isinstance(default, bool):
            if isinstance(value, bool):
                settings[key] = value
        elif isinstance(default, (int, float)):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                settings[key] = type(default)(value)
        elif isinstance(value, str):
            settings[key] = value
    if settings['units'] not in UNITS:
        settings['units'] = DEFAULTS['units']
    if settings['origin'] not in ORIGINS:
        settings['origin'] = DEFAULTS['origin']
    if settings['color_source'] not in COLOR_SOURCES:
        settings['color_source'] = DEFAULTS['color_source']
    if settings['thin_spacing_cm'] not in THIN_CHOICES_CM:
        settings['thin_spacing_cm'] = DEFAULTS['thin_spacing_cm']
    for key, choices in (('steam_filter', STEAM_CHOICES), ('moving_filter', MOVING_CHOICES),
                         ('noise_filter', NOISE_CHOICES), ('smooth', SMOOTH_CHOICES)):
        if settings[key] not in choices:
            settings[key] = DEFAULTS[key]
    if not 0 <= settings['batch_jobs'] <= MAX_BATCH_JOBS:
        settings['batch_jobs'] = DEFAULTS['batch_jobs']
    return settings


def save(settings):
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps(settings, indent=2), encoding='utf-8')
    temporary.replace(target)
