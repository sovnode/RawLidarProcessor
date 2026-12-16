"""Draw LiDAR points over a camera frame to check extrinsics by eye."""
import sys, json
from pathlib import Path
import numpy as np, cv2
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from raven_app.eagle_cameras import load_calibration, load_trajectory, load_cloud, build_views
from raven_app.time_gating import point_scan_times

slam, color, calib, frame_index, out = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], int(sys.argv[4]), sys.argv[5]
spec = sys.argv[6] if len(sys.argv) > 6 else ''
rot = {k: int(v) for k, v in (item.split(':') for item in spec.split(',') if ':' in item)}
only = sys.argv[7].split(',') if len(sys.argv) > 7 else ['front', 'right', 'back', 'left']
frames = {k: [tuple(f) for f in v] for k, v in json.loads((color / 'images/frames.json').read_text()).items()}
cal = load_calibration(calib, rotations=rot)
traj = load_trajectory(sorted((slam / 'result').glob('*.txt'))[0])
pts, finite = load_cloud(slam / 'pcd/all_raw_points.pcd')
times = point_scan_times(slam, finite)
tiles = []
for cam in only:
    one = {cam: [frames[cam][frame_index]]}
    (path, R, C, prm), = build_views(one, cal, traj, color / 'images')[0]
    t = frames[cam][frame_index][1]
    lo, hi = np.searchsorted(times, [t - 1.0, t + 1.0])
    P = (pts[lo:hi] - C) @ R.T
    P = P[P[:, 2] > 0.15]
    d = np.linalg.norm(P, axis=1)
    x, y = P[:, 0] / P[:, 2], P[:, 1] / P[:, 2]
    r = np.maximum(np.hypot(x, y), 1e-8); th = np.arctan(r)
    fx, fy, cx, cy, k1, k2, _, _, k3, k4, _, _ = prm
    thd = th * (1 + k1 * th**2 + k2 * th**4 + k3 * th**6 + k4 * th**8)
    u, v = fx * x * thd / r + cx, fy * y * thd / r + cy
    img = cv2.imread(str(path))
    ok = (u >= 0) & (u < img.shape[1]) & (v >= 0) & (v < img.shape[0])
    hue = (np.clip(d[ok] / 20.0, 0, 1) * 120).astype(np.uint8)
    cols = cv2.cvtColor(np.stack([hue, np.full_like(hue, 255), np.full_like(hue, 255)], 1)[None], cv2.COLOR_HSV2BGR)[0]
    for (a, b), c in zip(np.stack([u[ok], v[ok]], 1).astype(int)[::6], cols[::6]):
        cv2.circle(img, (int(a), int(b)), 3, c.tolist(), -1)
    img = cv2.resize(img, (800, 600)); cv2.putText(img, f'{cam} n={int(ok.sum())}', (20, 40), 0, 1, (255, 255, 255), 2)
    tiles.append(img)
cv2.imwrite(out, np.hstack(tiles) if len(tiles) < 4 else np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])]))
