"""Capture folder -> SLAM -> colour -> exported point clouds.

    run(capture_dir, output_dir, settings, progress=None, cancel=None, gate=None) -> report dict

progress(stage, fraction, message): stage is one of STAGES; fraction is 0..1 or None when
unknown.  cancel is a threading.Event; setting it stops the run with Cancelled.  gate(stage),
when given, is called before the SLAM, colour and export stages and may block: the batch
scheduler (batch.py) uses it to keep, say, only one colour step on the GPU at a time.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import settings as settings_module

ROOT = Path(__file__).resolve().parents[1]
STAGES = ('slam', 'loop_closure', 'color', 'export')
STAGE_LABELS = {'slam': 'Building the map (SLAM)', 'loop_closure': 'Closing loops',
                'color': 'Colouring from the cameras', 'export': 'Writing point clouds'}

#: Loop closure is only applied when the raw map shows drift: at least this share of
#: revisited planes sitting more than 6 cm apart.  Below it the correction is noise; on a
#: drift-free capture an accepted correction moved poses 12 cm and matched RayStudio
#: slightly worse, while a capture with 0.6 m of injected drift scored 0.21 here.
LOOP_CLOSURE_MIN_DOUBLED = 0.05

#: Disk space, in bytes.  A point of the map takes 19 to 23 in the scanner's LiDAR bags (assumed at the
#: start: 33, in case less of a scan reaches the map), 32 in the map, 15 in the coloured cloud, 15 more
#: when the cloud is cleaned up, and this in a file:
LIDAR_BAG_BYTES, MAP_BYTES, CLOUD_BYTES = 33, 32, 15
FORMAT_BYTES = {'e57': 27, 'rcs': 12, 'las': 26, 'ply': 27, 'pcd': 16, 'pts': 36, 'xyz': 34}
NORMALS_BYTES = {'e57': 12, 'rcs': 0, 'las': 12, 'ply': 12, 'pcd': 12, 'pts': 24, 'xyz': 24}


class PipelineError(Exception):
    """A problem the user can act on; the message is shown as is."""


class Cancelled(Exception):
    pass


@dataclass
class Capture:
    folder: Path
    lidar_bags: list
    image_bags: list     # long scans are split over several
    calibration: Path

    @property
    def name(self):
        return self.folder.name


def find_capture(folder):
    """The scanner's capture folder: LIDAR_*.bag, IMAGE_*.bag and calibration/calib.json."""
    folder = Path(folder)
    if not folder.is_dir():
        raise PipelineError(f'Not a folder: {folder}')
    def part(path):  # ..._2.bag before ..._10.bag
        return [int(piece) if piece.isdigit() else -1 for piece in path.stem.split('_')], path.name
    lidar, image = (sorted(folder.glob(f'{kind}_*.bag'), key=part) for kind in ('LIDAR', 'IMAGE'))
    calibration = folder / 'calibration' / 'calib.json'
    missing = [name for name, found in (('LIDAR_*.bag', lidar), ('IMAGE_*.bag', image),
                                        ('calibration/calib.json', calibration.is_file())) if not found]
    if missing:
        raise PipelineError(f'{folder.name} is not an Eagle capture folder: missing {", ".join(missing)}')
    return Capture(folder, lidar, image, calibration)


def tool(name):
    """A native helper from bin/ (packaged) or build/native/ (built from source)."""
    filename = name + ('.exe' if os.name == 'nt' else '')
    for directory in (ROOT / 'bin', ROOT / 'build' / 'native', ROOT / 'build' / 'native' / 'Release'):
        if (directory / filename).is_file():
            return directory / filename
    raise PipelineError(f'{filename} is not built. See docs/BUILD-{"WINDOWS" if os.name == "nt" else "MAC"}.md')


def space_needed(capture, settings, clean_up, points):
    """The least disk space a run takes, in bytes, when its map has so many points."""
    each = MAP_BYTES + CLOUD_BYTES
    if not settings['thin_spacing_cm']:  # thinning can make the files many times smaller
        each += CLOUD_BYTES * clean_up + sum(FORMAT_BYTES[ext] + NORMALS_BYTES[ext] * bool(settings['normals'])
                                             for ext in FORMAT_BYTES if settings['formats'].get(ext))
    return sum(bag.stat().st_size for bag in capture.image_bags) + points * each


def check_space(capture, output_dir, settings, clean_up, slam_dir=None):
    """Stop when the results cannot fit: a full disk would show only at the end of a long run.

    Before the map is built the number of points is a guess, a low one, from the size of the capture.
    """
    if slam_dir is None:
        points = sum(bag.stat().st_size for bag in capture.lidar_bags) / LIDAR_BAG_BYTES
    else:
        points = (slam_dir / 'pcd' / 'all_raw_points.pcd').stat().st_size / MAP_BYTES
    earlier = [output_dir / f'{capture.name}.{ext}' for ext in FORMAT_BYTES]  # reused or overwritten
    earlier += (output_dir / f'{capture.name}.work').rglob('*')
    room = shutil.disk_usage(output_dir).free + sum(path.stat().st_size for path in earlier if path.is_file())
    needed = space_needed(capture, settings, clean_up, points)
    if needed > room:
        raise PipelineError(f'Not enough free disk space in the output folder: {capture.name} needs at least '
                            f'{needed / 1e9:.1f} GB, and there is room for {room / 1e9:.1f} GB')


def _run(command, log_path, cancel, on_line=None):
    """Run a helper, appending its output to log_path; returns the exit code."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    with open(log_path, 'a', encoding='utf-8', errors='replace') as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding='utf-8', errors='replace', creationflags=flags)
        try:
            for line in process.stdout:
                log.write(line)
                if on_line:
                    on_line(line.rstrip('\n'))
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
            return process.wait()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _slam(capture, work, threads, cancel):
    slam_dir = work / 'slam'
    if (slam_dir / 'pcd' / 'all_raw_points.pcd').is_file() and (slam_dir / 'scan_ranges.csv').is_file():
        return slam_dir, None
    if slam_dir.exists():
        shutil.rmtree(slam_dir)  # an interrupted run
    # LiDAR + IMU only, recording which scan every saved point came from.
    config = (ROOT / 'FAST-LIVO2/config/eagle.yaml').read_text(encoding='utf-8')
    config, count = re.subn(r'(?m)^pcd_save:\s*$', 'pcd_save:\n  scan_provenance_en: true', config, count=1)
    if count != 1:
        raise PipelineError('eagle.yaml lacks a pcd_save section')
    prepared = work / 'eagle_lio.yaml'
    prepared.write_text(config.replace('img_en: 1', 'img_en: 0'), encoding='utf-8')
    command = [sys.executable, str(ROOT / 'lidarcamera360.py'), '--headless', 'slam', '--scanner', 'eagle', '--lio',
               '--config', str(prepared), '--output', str(slam_dir), '--threads', str(threads or os.cpu_count() or 4),
               '--bag', *map(str, capture.lidar_bags)]
    started = time.perf_counter()
    if _run(command, work / 'slam.log', cancel) != 0:
        raise PipelineError(f'SLAM failed. Details: {work / "slam.log"}')
    return slam_dir, round(time.perf_counter() - started, 1)


def close_loops(slam_dir, work, log=None):
    """Measure drift and correct it when there is any; return (directory to use, summary)."""
    from raven_app.slam_refinement import refine
    started = time.perf_counter()
    with (work / 'loop_closure.log').open('w', encoding='utf-8') as stream:
        def write(message):
            print(message, file=stream, flush=True)
            if log:
                log(str(message))
        report = refine(slam_dir, work / 'loop_closure', log=write, min_doubled=LOOP_CLOSURE_MIN_DOUBLED)
    validation, graph = report.get('validation') or {}, report.get('graph') or {}
    before = (validation.get('doubled_surfaces') or {}).get('share_over_6cm')
    after = (validation.get('doubled_surfaces_after') or {}).get('share_over_6cm')
    summary = {'status': report['status'], 'loops': report.get('accepted_loops', 0),
               'doubled_surfaces_before': before, 'doubled_surfaces_after': after,
               'max_correction_m': graph.get('max_translation_m'), 'seconds': round(time.perf_counter() - started, 1)}
    if report['status'] == 'no_drift':
        summary['applied'], summary['reason'] = False, 'raw map shows no drift to correct'
    elif report['status'] != 'accepted':
        summary['applied'], summary['reason'] = False, 'the refinement rejected its own result or found no revisits'
    elif before is None or before < LOOP_CLOSURE_MIN_DOUBLED:
        summary['applied'], summary['reason'] = False, 'raw map shows no drift to correct'
    else:
        summary['applied'] = True
    return (work / 'loop_closure' if summary['applied'] else slam_dir), summary


def export(cloud, output_dir, name, settings, progress=None, cancel=None, log_path=None):
    """Write cloud (a .ply/.pcd/.las) to every enabled format with the Ray2RCS engine."""
    formats = [ext for ext in settings_module.FORMATS if settings['formats'].get(ext)]
    if not formats:
        raise PipelineError('No output format is selected')
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    targets = [output_dir / f'{name}.{ext}' for ext in formats]
    command = [str(tool('rcs_export')), str(cloud), '--units', settings['units'], '--origin', settings['origin']]
    for target in targets:
        command += ['--out', str(target)]
    command += [flag for flag, on in (('--no-level', not settings['level_floor']),
                                      ('--no-square', not settings['square_walls']),
                                      ('--no-normals', not settings['normals'])) if on]
    results, errors = [], []

    def on_line(line):
        if line.startswith('PROGRESS '):
            filename, stage, percent = line[9:].rsplit(' ', 2)  # the file name may hold spaces
            done = formats.index(filename.rsplit('.', 1)[-1]) if '.' in filename else 0
            if progress:
                progress('export', (done + int(percent) / 100) / len(formats),
                         f'{filename}: {stage.replace("_", " ")}' if filename != '-' else 'Analysing the cloud')
        elif line.startswith('RESULT '):
            results.append(json.loads(line[7:]))
        elif line.startswith('ERROR'):
            errors.append(line)

    def state(path):
        return (path.stat().st_mtime_ns, path.stat().st_size) if path.is_file() else None

    log_path = log_path or output_dir / 'export.log'
    before, complete = [state(target) for target in targets], False
    try:
        complete = _run(command, log_path, cancel, on_line) == 0 and len(results) == len(targets)
    finally:
        if not complete:  # failed or cancelled: leave no half-written file that looks like a finished one
            finished = {result['output_format'] for result in results}
            for ext, target, old in zip(formats, targets, before):
                if ext not in finished and state(target) != old:
                    target.unlink(missing_ok=True)
    if not complete:
        raise PipelineError(errors[-1].removeprefix('ERROR: ') if errors else f'Export failed. Details: {log_path}')
    return [{'format': r['output_format'], 'path': r['output_rcs'], 'bytes': r['output_bytes'],
             'points': r['exported_points'], 'seconds': r['elapsed_sec']} for r in results]


def run(capture_dir, output_dir, settings=None, progress=None, cancel=None, gate=None):
    """Process one capture; returns the report also written to OUTPUT/<name>.report.json."""
    settings = settings or settings_module.load()
    capture = find_capture(capture_dir)
    if settings['color_source'] != 'eagle':
        raise PipelineError('Colouring from Insta360 video is not available yet; choose the built-in cameras')
    if not any(settings['formats'].get(ext) for ext in settings_module.FORMATS):
        raise PipelineError('No output format is selected')
    output_dir = Path(output_dir)
    work = output_dir / f'{capture.name}.work'
    work.mkdir(parents=True, exist_ok=True)
    from . import refine
    clean_up = bool(refine.options(settings))
    for name in ('fastlivo2', 'rcs_export', *(['cloud_refine'] if clean_up else [])):
        tool(name)  # fail before the long part, not after it
    check_space(capture, output_dir, settings, clean_up)

    def step(stage, fraction=None, message=''):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        if progress:
            progress(stage, fraction, message)

    def wait_for(stage):
        if gate is not None:
            gate(stage)
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    started = time.perf_counter()
    report = {'capture': capture.name, 'settings': {k: v for k, v in settings.items() if not k.startswith('last_')}}
    wait_for('slam')
    step('slam', None, 'Reading the LiDAR bag')
    slam_dir, seconds = _slam(capture, work, settings['threads'], cancel)
    report['slam_seconds'] = seconds
    step('slam', 1.0, 'Reused the earlier map' if seconds is None else 'Map built')
    check_space(capture, output_dir, settings, clean_up, slam_dir)

    cloud_dir = slam_dir
    if settings['loop_closure']:
        step('loop_closure', None, 'Looking for revisited places')
        cloud_dir, report['loop_closure'] = close_loops(slam_dir, work, log=lambda m: step('loop_closure', None, m))
        step('loop_closure', 1.0, 'Applied' if report['loop_closure']['applied'] else report['loop_closure']['reason'])

    wait_for('color')
    step('color', None, 'Extracting camera frames')
    from raven_app.eagle_cameras import colorize
    color = colorize(cloud_dir, capture.image_bags, capture.calibration, work,
                     time_window=settings['time_window_s'] or None, log=lambda message: step('color', None, message))
    report['color'] = {k: v for k, v in color.items() if k != 'output'}
    step('color', 1.0, f'{color["colored_fraction"]:.0%} of points coloured')

    wait_for('export')
    cloud, written = work / 'colored.ply', progress
    if clean_up:  # optional, off by default: RayStudio-style clean-up; takes the first half of the progress bar
        step('export', 0.0, 'Cleaning up the cloud')
        report['refine'] = refine.refine(cloud, work / 'refined.ply', settings, cancel=cancel, slam_dir=cloud_dir,
                                         progress=lambda fraction, message: step('export', fraction / 2, message))
        cloud = work / 'refined.ply'
        written = progress and (lambda stage, fraction, message: progress(stage, 0.5 + fraction / 2, message))
    step('export', 0.5 if clean_up else 0.0, 'Analysing the cloud')
    report['outputs'] = export(cloud, output_dir, capture.name, settings, written, cancel,
                               log_path=work / 'export.log')
    report['total_seconds'] = round(time.perf_counter() - started, 1)
    (output_dir / f'{capture.name}.report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if not settings['keep_work_files']:
        shutil.rmtree(work, ignore_errors=True)
    step('export', 1.0, 'Done')
    return report
