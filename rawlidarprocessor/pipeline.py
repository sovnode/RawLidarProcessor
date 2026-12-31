"""Capture folder, or a scan on a Raven's SD card -> SLAM -> colour -> exported point clouds.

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

from . import raven_card, settings as settings_module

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


#: how far from the scanner points are kept, when the scanner's own file in FAST-LIVO2/config does not say
MAP_RANGE_M = 70


#: colour time window of a Raven scan, unless the setting was changed. Its one camera sees a surface the laser passed
#: only when the walk turns that way: 6 s coloured 76% of the points of a 5-minute scan, 20 s 96%
RAVEN_TIME_WINDOW_S = 20.0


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
    on_card: object = None  # the raven_card.Scan while the capture is still on the scanner's card (its bags are not Paths)
    copied: int = 0         # bytes a copy from the card takes in the work folder

    @property
    def name(self):
        return self.folder.name

    @property
    def scanner(self):
        """'Raven' or 'Eagle', for messages."""
        if self.on_card:
            return 'Raven'
        try:
            cameras = json.loads(self.calibration.read_text(encoding='utf-8')).get('camera_info') or {}
        except (OSError, ValueError, AttributeError):
            return 'Eagle'
        return 'Raven' if set(cameras) == {'front'} else 'Eagle'


def is_folder(path):
    """True for a folder and for a place on a Raven's card, which Windows itself cannot open."""
    try:
        return Path(path).is_dir()
    except OSError:
        return raven_card.is_card(path)


def bag_bytes(bags):
    return sum(bag.size if isinstance(bag, raven_card.File) else bag.stat().st_size for bag in bags)


def find_capture(folder):
    """The scanner's capture folder: LIDAR_*.bag, IMAGE_*.bag and calibration/calib.json."""
    folder = Path(folder)
    if raven_card.is_card(folder):
        try:
            scan = raven_card.find_scan(folder)
            problem = scan.problem()
        except raven_card.CardError as error:
            raise PipelineError(str(error)) from error
        if problem:
            raise PipelineError(problem)
        return Capture(folder, scan.bags('LIDAR'), scan.bags('IMAGE'), None, scan, scan.size)
    if not is_folder(folder):
        if os.name == 'nt' and folder.parent.name == 'data' and folder.parent.parent == Path(folder.anchor):
            raise PipelineError(f'{folder.name} was on a Raven card in {folder.drive} that is not in the reader now')
        raise PipelineError(f'Not a folder: {folder}')
    def part(path):  # ..._2.bag before ..._10.bag
        return [int(piece) if piece.isdigit() else -1 for piece in path.stem.split('_')], path.name
    lidar, image = (sorted(folder.glob(f'{kind}_*.bag'), key=part) for kind in ('LIDAR', 'IMAGE'))
    calibration = folder / 'calibration' / 'calib.json'
    missing = [name for name, found in (('LIDAR_*.bag', lidar), ('IMAGE_*.bag', image),
                                        ('calibration/calib.json', calibration.is_file())) if not found]
    if missing:
        raise PipelineError(f'{folder.name} is not an Eagle or Raven capture folder: missing {", ".join(missing)}')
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
    return capture.copied + bag_bytes(capture.image_bags) + points * each


def check_space(capture, output_dir, settings, clean_up, slam_dir=None):
    """Stop when the results cannot fit: a full disk would show only at the end of a long run.

    Before the map is built the number of points is a guess, a low one, from the size of the capture.
    """
    if slam_dir is None:
        points = bag_bytes(capture.lidar_bags) / LIDAR_BAG_BYTES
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


def copied_scan(name, output_dir):
    """Where a scan from a Raven's card is kept while it is processed, and with the working files afterwards."""
    return Path(output_dir) / f'{name}.work' / 'scan' / name


def _copy_from_card(capture, output_dir, step, cancel):
    """Copy the scan off the card, so that the card is needed for a minute and not for the whole run."""
    folder = copied_scan(capture.name, output_dir)
    place, started = folder.parent, time.perf_counter()
    if not capture.on_card.copied_to(place):
        unfinished = place.with_name('scan.part')
        shutil.rmtree(place, ignore_errors=True)
        shown = [None]

        def progress(done, total):
            if shown[0] != done * 100 // total:
                shown[0] = done * 100 // total
                step('slam', done / total, f'Copying the scan from the card, {shown[0]}%')
        try:
            capture.on_card.copy(unfinished, progress, cancel.is_set if cancel is not None else None)
        except raven_card.Stopped:
            raise Cancelled() from None
        except raven_card.CardError as error:
            raise PipelineError(str(error)) from error
        unfinished.rename(place)
    copy = find_capture(folder)
    copy.copied = capture.copied
    return copy, round(time.perf_counter() - started, 1)


def _slam(capture, work, threads, cancel):
    slam_dir = work / 'slam'
    if (slam_dir / 'pcd' / 'all_raw_points.pcd').is_file() and (slam_dir / 'scan_ranges.csv').is_file():
        return slam_dir, None
    if slam_dir.exists():
        shutil.rmtree(slam_dir)  # an interrupted run
    # LiDAR + IMU only, recording which scan every saved point came from.
    from raven_app.bag_io import detect_bag_topics
    scanner = 'raven' if detect_bag_topics(capture.lidar_bags[:1])['scanner_type'] == 'raven' else 'eagle'
    config = (ROOT / f'FAST-LIVO2/config/{scanner}.yaml').read_text(encoding='utf-8')
    extra = '\n  scan_provenance_en: true' + ('' if 'max_range:' in config else f'\n  max_range: {MAP_RANGE_M}')
    config, count = re.subn(r'(?m)^pcd_save:[ \t]*$', 'pcd_save:' + extra, config, count=1)
    if count != 1:
        raise PipelineError(f'{scanner}.yaml lacks a pcd_save section')
    prepared = work / f'{scanner}_lio.yaml'
    prepared.write_text(config.replace('img_en: 1', 'img_en: 0'), encoding='utf-8')
    command = [sys.executable, str(ROOT / 'lidarcamera360.py'), '--headless', 'slam', '--scanner', scanner, '--lio',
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


def walked_path(cloud_dir, work):
    """Put the scanner's path beside the cloud as trj.txt, where the export engine looks for the floor under it."""
    paths = sorted((Path(cloud_dir) / 'result').glob('*.txt'))
    if len(paths) == 1:
        shutil.copyfile(paths[0], work / 'trj.txt')
    else:
        (work / 'trj.txt').unlink(missing_ok=True)  # one from an earlier run would lead it astray


#: Said when rcs_export was built before its engine learned to tell the floor from a ceiling or a table.
OLD_EXPORTER = 'rcs_export is an older build that can take a ceiling for the floor; run tools/build_rcs_export.py'


def floor_warning(outputs):
    """What to tell the user when the floor of these outputs could not be levelled for certain, or ''."""
    note = next((output['floor_note'] for output in outputs if output.get('floor_note')), '')
    return f'Check the floor: {note}' if note else ''


def export(cloud, output_dir, name, settings, progress=None, cancel=None, log_path=None):
    """Write cloud (a .ply/.pcd/.las) to every enabled format with the Ray2RCS engine.

    Each output's floor_note says why the floor could not be levelled; it is empty when it was.
    """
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
             'points': r['exported_points'], 'seconds': r['elapsed_sec'],
             'floor_tilt_removed_deg': r.get('floor_tilt_removed_deg'),
             'floor_note': r.get('floor_note', OLD_EXPORTER) if settings['level_floor'] else ''} for r in results]


def run(capture_dir, output_dir, settings=None, progress=None, cancel=None, gate=None):
    """Process one capture; returns the report also written to OUTPUT/<name>.report.json."""
    settings = settings or settings_module.load()
    copied = copied_scan(Path(capture_dir).name, output_dir)
    if copied.is_dir() and not is_folder(capture_dir):  # the card is out, but an earlier run kept its copy
        capture = find_capture(copied)
        capture.copied = sum(path.stat().st_size for path in copied.rglob('*') if path.is_file())
    else:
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
    message = 'Reading the LiDAR bag'
    if capture.on_card:
        capture, report['copy_seconds'] = _copy_from_card(capture, output_dir, step, cancel)
        message = 'Reading the LiDAR bag. The scan is copied: this card can be taken out'
    report['scanner'] = capture.scanner
    step('slam', None, message)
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
    window = settings['time_window_s']
    if capture.scanner == 'Raven' and window == settings_module.DEFAULTS['time_window_s']:
        window = RAVEN_TIME_WINDOW_S
    color = colorize(cloud_dir, capture.image_bags, capture.calibration, work,
                     time_window=window or None, log=lambda message: step('color', None, message))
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
    walked_path(cloud_dir, work)
    report['outputs'] = export(cloud, output_dir, capture.name, settings, written, cancel,
                               log_path=work / 'export.log')
    report['total_seconds'] = round(time.perf_counter() - started, 1)
    (output_dir / f'{capture.name}.report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    if not settings['keep_work_files']:
        shutil.rmtree(work, ignore_errors=True)
    step('export', 1.0, 'Done')
    return report
