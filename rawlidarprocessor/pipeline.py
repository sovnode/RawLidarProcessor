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
    """Run revisit refinement; return (directory to use, summary)."""
    from raven_app.slam_refinement import refine
    started = time.perf_counter()
    with (work / 'loop_closure.log').open('w', encoding='utf-8') as stream:
        def write(message):
            print(message, file=stream, flush=True)
            if log:
                log(str(message))
        report = refine(slam_dir, work / 'loop_closure', log=write)
    validation, graph = report.get('validation') or {}, report.get('graph') or {}
    before = (validation.get('doubled_surfaces') or {}).get('share_over_6cm')
    after = (validation.get('doubled_surfaces_after') or {}).get('share_over_6cm')
    summary = {'status': report['status'], 'loops': report.get('accepted_loops', 0),
               'doubled_surfaces_before': before, 'doubled_surfaces_after': after,
               'max_correction_m': graph.get('max_translation_m'), 'seconds': round(time.perf_counter() - started, 1)}
    if report['status'] != 'accepted':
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

    log_path = log_path or output_dir / 'export.log'
    if _run(command, log_path, cancel, on_line) != 0 or len(results) != len(targets):
        raise PipelineError(errors[-1] if errors else f'Export failed. Details: {log_path}')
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
    tool('fastlivo2'), tool('rcs_export')  # fail before the long part, not after it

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

    cloud_dir = slam_dir
    if settings['loop_closure']:
        step('loop_closure', None, 'Looking for revisited places')
        cloud_dir, report['loop_closure'] = close_loops(slam_dir, work, log=lambda m: step('loop_closure', None, m))
        step('loop_closure', 1.0, 'Applied' if report['loop_closure']['applied'] else report['loop_closure']['reason'])

    wait_for('color')
    step('color', None, 'Extracting camera frames')
    from raven_app.eagle_cameras import colorize
    color = colorize(cloud_dir, capture.image_bags, capture.calibration, work,
                     time_window=settings['time_window_s'] or None)
    report['color'] = {k: v for k, v in color.items() if k != 'output'}
    step('color', 1.0, f'{color["colored_fraction"]:.0%} of points coloured')

    wait_for('export')
    cloud = work / 'colored.ply'
    if settings['thin_spacing_cm'] or any(settings[key] != 'off' for key in ('steam_filter', 'noise_filter', 'smooth')):
        # optional, off by default: RayStudio-style clean-up (refine.py)
        from . import refine
        step('export', 0.0, 'Cleaning up the cloud')
        try:
            report['refine'] = refine.refine(cloud, work / 'refined.ply', settings,
                                             progress=lambda f, m: step('export', None, m), cancel=cancel,
                                             slam_dir=cloud_dir)
        except refine.Cancelled:
            raise Cancelled()
        except ValueError as error:
            raise PipelineError(str(error))
        cloud = work / 'refined.ply'
    step('export', 0.0, 'Analysing the cloud')
    report['outputs'] = export(cloud, output_dir, capture.name, settings, progress, cancel,
                               log_path=work / 'export.log')
    report['total_seconds'] = round(time.perf_counter() - started, 1)
    (output_dir / f'{capture.name}.report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if not settings['keep_work_files']:
        shutil.rmtree(work, ignore_errors=True)
    step('export', 1.0, 'Done')
    return report
