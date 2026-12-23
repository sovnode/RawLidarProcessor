"""Optional clean-up of the coloured cloud before export. Every step is off by default.

RayStudio does most of this on every scan; here each step is a choice. The work is done by the cloud_refine
program, whose source (native/cloud_refine/main.cpp) explains every rule next to its code:

    steam_filter     removes steam, smoke and dust: hardly any laser light comes back, and it drifts, so each spot
                     in the air is hit during a few seconds only
    moving_filter    removes people and things that moved: beams ended there at one time and went straight through
                     at another
    noise_filter     removes points with next to nothing around them and, at the higher levels, small floating clumps;
                     with standard or strong smoothing also loose points beside a densely scanned surface
    smooth           moves each point onto a curved surface fitted to the points around it
    thin_spacing_cm  keeps the one point nearest the centre of each cube

They run in that order, so the filters and the smoothing see every measured point. Thinning drops points but never
averages them, so colours stay as the cameras saw them.
"""
import json
from pathlib import Path

from . import pipeline

#: setting -> option of cloud_refine, for the steps that have levels
LEVEL_OPTIONS = {'steam_filter': '--steam', 'moving_filter': '--moving', 'noise_filter': '--noise', 'smooth': '--smooth'}


def options(settings):
    """The cloud_refine options for the steps these settings turn on; empty when there is nothing to do."""
    chosen = []
    for key, option in LEVEL_OPTIONS.items():
        level = settings.get(key) or 'off'
        if level != 'off':
            chosen += [option, level]
    spacing_cm = float(settings.get('thin_spacing_cm') or 0)
    if spacing_cm > 0:
        chosen += ['--thin', f'{spacing_cm / 100:g}']
    return chosen


def refine(ply_in, ply_out, settings, progress=None, cancel=None, slam_dir=None, log_path=None):
    """Clean up ply_in into ply_out as the settings say; returns a summary.

    slam_dir is the map ply_in was coloured from. It tells when and from where each point was measured, which the
    steam and moving-things filters need and smoothing makes good use of. progress(fraction, message).
    """
    command = [str(pipeline.tool('cloud_refine')), '--in', str(ply_in), '--out', str(ply_out), *options(settings)]
    if settings.get('threads'):
        command += ['--threads', str(int(settings['threads']))]
    if slam_dir is not None:
        folder = Path(slam_dir)
        ranges, points, paths = folder / 'scan_ranges.csv', folder / 'pcd' / 'all_raw_points.pcd', sorted((folder / 'result').glob('*.txt'))
        if ranges.is_file() and points.is_file() and len(paths) == 1:
            command += ['--scans', str(ranges), '--path', str(paths[0]), '--map', str(points)]
    summaries, errors = [], []

    def on_line(line):
        if line.startswith('PROGRESS '):
            _, fraction, message = line.split(' ', 2)
            if progress:
                progress(float(fraction), message)
        elif line.startswith('SUMMARY '):
            summaries.append(json.loads(line[8:]))
        elif line.startswith('ERROR '):
            errors.append(line[6:])

    log_path = log_path or Path(ply_out).with_suffix('.log')
    if pipeline._run(command, log_path, cancel, on_line) != 0 or not summaries:
        raise pipeline.PipelineError(errors[-1] if errors else f'The clean-up failed. Details: {log_path}')
    return summaries[-1]
