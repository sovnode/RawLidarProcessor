"""Eagle capture folder -> coloured point cloud, without RayStudio.

    python tools/process_eagle.py CAPTURE_DIR OUTPUT_DIR [--threads N] [--time-window S] [--loop-closure]

CAPTURE_DIR holds LIDAR_*.bag, IMAGE_*.bag and calibration/calib.json as the scanner
writes them.  Runs LiDAR-inertial SLAM, then colours the cloud from the four built-in
cameras on the GPU.  Writes OUTPUT_DIR/colored.ply and OUTPUT_DIR/report.json.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

#: Loop closure is only applied when the raw map shows drift: at least this share of
#: revisited planes sitting more than 6 cm apart.  Below it the correction is noise; on a
#: drift-free capture an accepted correction moved poses 12 cm and matched RayStudio
#: slightly worse, while a capture with 0.6 m of injected drift scored 0.21 here.
LOOP_CLOSURE_MIN_DOUBLED = 0.05


def close_loops(slam_dir, output):
    """Run revisit refinement; return (directory to use, summary)."""
    from raven_app.slam_refinement import refine
    started = time.perf_counter()
    with (output / 'loop_closure.log').open('w') as log:
        report = refine(slam_dir, output / 'loop_closure', log=lambda message: print(message, file=log, flush=True))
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
    return (output / 'loop_closure' if summary['applied'] else slam_dir), summary


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('capture', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--time-window', type=float, default=None)
    parser.add_argument('--loop-closure', action='store_true',
                        help='Correct drift at revisited places when the raw map shows any (adds a few minutes)')
    args = parser.parse_args()
    lidar = sorted(args.capture.glob('LIDAR_*.bag'))
    image = sorted(args.capture.glob('IMAGE_*.bag'))
    calib = args.capture / 'calibration' / 'calib.json'
    if not lidar or not image or not calib.is_file():
        sys.exit('Capture folder needs LIDAR_*.bag, IMAGE_*.bag and calibration/calib.json')
    if len(image) > 1:
        sys.exit('Split image bags are not supported yet')
    slam_dir = args.output / 'slam'
    args.output.mkdir(parents=True, exist_ok=True)
    report = {}
    if not (slam_dir / 'pcd' / 'all_raw_points.pcd').is_file():
        # LiDAR + IMU only, recording which scan every saved point came from.
        config = (ROOT / 'FAST-LIVO2/config/eagle.yaml').read_text()
        config, count = re.subn(r'(?m)^pcd_save:\s*$', 'pcd_save:\n  scan_provenance_en: true', config, count=1)
        if count != 1:
            sys.exit('eagle.yaml lacks a pcd_save section')
        prepared = args.output / 'eagle_lio.yaml'
        prepared.write_text(config.replace('img_en: 1', 'img_en: 0'))
        started = time.perf_counter()
        command = [sys.executable, str(ROOT / 'lidarcamera360.py'), '--headless', 'slam', '--scanner', 'eagle', '--lio',
                   '--config', str(prepared), '--output', str(slam_dir), '--threads', str(args.threads), '--bag',
                   *map(str, lidar)]
        with (args.output / 'slam.log').open('w') as log:
            if subprocess.run(command, stdout=log, stderr=subprocess.STDOUT).returncode != 0:
                sys.exit(f'SLAM failed: see {args.output / "slam.log"}')
        report['slam_seconds'] = round(time.perf_counter() - started, 1)
    from raven_app.eagle_cameras import colorize
    cloud_dir = slam_dir
    if args.loop_closure:
        cloud_dir, report['loop_closure'] = close_loops(slam_dir, args.output)
    report.update(colorize(cloud_dir, image[0], calib, args.output, time_window=args.time_window))
    (args.output / 'report.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
