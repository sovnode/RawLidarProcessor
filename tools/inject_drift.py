"""Copy a SLAM result with a known, smoothly growing drift added (for testing loop closure).

    python tools/inject_drift.py SLAM_DIR OUTPUT_DIR --metres 0.6 --yaw-deg 1.5

Each scan and its pose are moved by a transform that grows linearly with time: a yaw
about the start point and a horizontal shift, reaching the given totals at the end.
"""
import argparse
import shutil
from pathlib import Path

import numpy as np
from scipy.spatial.transform import Rotation as R


def main():
    p = argparse.ArgumentParser()
    p.add_argument('slam', type=Path); p.add_argument('output', type=Path)
    p.add_argument('--metres', type=float, default=0.6); p.add_argument('--yaw-deg', type=float, default=1.5)
    a = p.parse_args()
    (a.output / 'pcd').mkdir(parents=True); (a.output / 'result').mkdir()
    trajectory_path = sorted((a.slam / 'result').glob('*.txt'))[0]
    trajectory = np.loadtxt(trajectory_path)
    t0, t1 = trajectory[0, 0], trajectory[-1, 0]

    def warp(points, times):
        s = np.clip((times - t0) / (t1 - t0), 0, 1)
        angle = np.deg2rad(a.yaw_deg) * s
        c, sn = np.cos(angle), np.sin(angle)
        out = points.copy()
        out[:, 0] = c * points[:, 0] - sn * points[:, 1] + a.metres * s
        out[:, 1] = sn * points[:, 0] + c * points[:, 1]
        return out, angle

    moved, angle = warp(trajectory[:, 1:4], trajectory[:, 0])
    quat = (R.from_rotvec(np.column_stack([angle * 0, angle * 0, angle])) * R.from_quat(trajectory[:, 4:8])).as_quat()
    np.savetxt(a.output / 'result' / trajectory_path.name, np.column_stack([trajectory[:, 0], moved, quat]), fmt='%.6f')
    ranges = np.loadtxt(a.slam / 'scan_ranges.csv', delimiter=',', skiprows=1)
    source = a.slam / 'pcd' / 'all_raw_points.pcd'
    with source.open('rb') as f:
        header = b''
        while True:
            line = f.readline(); header += line
            if line.startswith(b'DATA'):
                break
        fields = [l for l in header.decode().splitlines() if l.startswith('FIELDS')][0].split()[1:]
        raw = np.fromfile(f, dtype='<f4').reshape(-1, len(fields))
    times = np.repeat(ranges[:, 0], ranges[:, 2].astype(np.int64))
    xyz, _ = warp(raw[:, :3].astype(np.float64), times)
    raw[:, :3] = xyz.astype('<f4')
    with (a.output / 'pcd' / source.name).open('wb') as f:
        f.write(header); raw.tofile(f)
    for name in ('scan_ranges.csv', 'imu.txt'):
        if (a.slam / name).is_file():
            shutil.copyfile(a.slam / name, a.output / name)


if __name__ == '__main__':
    main()
