"""Compare a SLAM run of this app with RayStudio's output for the same capture.

    python tools/compare_raystudio.py SLAM_DIR RAYSTUDIO_SHADING_DIR OUTPUT_PREFIX

Reports trajectory agreement, cloud-to-cloud distance and whether surfaces scanned at
the start and the end of the walk coincide (drift shows up as doubled surfaces).
"""
import json
import sys
from pathlib import Path

import numpy as np
import open3d as o3d
from scipy.optimize import least_squares
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation as R

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from raven_app.eagle_cameras import load_cloud  # noqa: E402
from raven_app.time_gating import point_scan_times  # noqa: E402


def load_rgb_pcd(path):
    with open(path, 'rb') as f:
        count = 0
        while True:
            line = f.readline().decode().strip()
            if line.startswith('POINTS'):
                count = int(line.split()[1])
            if line.startswith('DATA'):
                break
        return np.fromfile(f, dtype=[('p', '<f4', 3), ('c', '<u4')], count=count)['p'].astype(np.float64)


def percentiles(d):
    return {'median_m': round(float(np.median(d)), 4), 'p90_m': round(float(np.percentile(d, 90)), 4),
            'p95_m': round(float(np.percentile(d, 95)), 4), 'within_5cm': round(float((d < .05).mean()), 4),
            'beyond_10cm': round(float((d > .10).mean()), 4)}


def surface_gap(cloud, times, a, b, limit=400000):
    """Point-to-plane distance from points scanned in window b to the surface scanned in window a."""
    def pick(lo, hi):
        s = np.flatnonzero((times >= lo) & (times < hi))
        return cloud[s[::max(1, len(s) // limit)]]
    A, B = pick(*b), pick(*a)
    if len(A) < 1000 or len(B) < 1000:
        return None
    pc = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(B))
    pc.estimate_normals(o3d.geometry.KDTreeSearchParamHybrid(0.2, 30))
    normals = np.asarray(pc.normals)
    dist, idx = cKDTree(B).query(A, distance_upper_bound=0.3)
    ok = np.isfinite(dist)
    if ok.sum() < 1000:
        return None
    plane = np.abs(((A[ok] - B[idx[ok]]) * normals[idx[ok]]).sum(1))
    return {'overlap_points': int(ok.sum()), 'median_mm': round(1e3 * float(np.median(plane)), 1),
            'p95_mm': round(1e3 * float(np.percentile(plane, 95)), 1)}


def main():
    slam, ray, prefix = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    mine = np.loadtxt(sorted((slam / 'result').glob('*.txt'))[0])
    rs = np.loadtxt(ray / 'trj.txt')
    t = mine[:, 0]
    m = (t >= rs[0, 0]) & (t <= rs[-1, 0])
    t, pm, body = t[m], mine[m, 1:4], R.from_quat(mine[m, 4:8]).as_matrix()
    pr = np.stack([np.interp(t, rs[:, 0], rs[:, i]) for i in (1, 2, 3)], 1)
    rel = t - t[0]

    def residual(x):  # rigid map-frame fit plus the offset between the two tracked body points
        return ((pm + body @ x[6:9]) @ R.from_rotvec(x[:3]).as_matrix().T + x[3:6] - pr).ravel()
    x = least_squares(residual, np.zeros(9)).x
    Rg = R.from_rotvec(x[:3]).as_matrix()
    e = np.linalg.norm(residual(x).reshape(-1, 3), axis=1)
    fitted = (pm + body @ x[6:9]) @ Rg.T + x[3:6]
    step = np.linalg.norm(np.diff(pr, axis=0), axis=1)
    slope = np.polyfit(rel, e, 1)[0]
    report = {'duration_s': round(float(rel[-1]), 1),
              'path_length_m': round(float(np.linalg.norm(np.diff(pm, axis=0), axis=1).sum()), 1),
              'start_to_end_m': {'mine': round(float(np.linalg.norm(pm[-1] - pm[0])), 3),
                                 'raystudio': round(float(np.linalg.norm(pr[-1] - pr[0])), 3)},
              'trajectory_difference': {'rmse_m': round(float(np.sqrt((e ** 2).mean())), 4), **percentiles(e),
                                        'max_m': round(float(e.max()), 3), 'max_at_s': round(float(rel[e.argmax()]), 1),
                                        'trend_mm_per_minute': round(float(slope * 60e3), 2)},
              'map_frame_rotation_deg': round(float(np.degrees(np.linalg.norm(x[:3]))), 3)}

    ray_cloud = load_rgb_pcd(ray / 'all_color.pcd')
    my_cloud, finite = load_cloud(slam / 'pcd' / 'all_raw_points.pcd')
    A = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(my_cloud @ Rg.T + x[3:6])).voxel_down_sample(0.03)
    B = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(ray_cloud)).voxel_down_sample(0.03)
    icp = o3d.pipelines.registration.registration_icp(
        B, A, 0.3, np.eye(4), o3d.pipelines.registration.TransformationEstimationPointToPoint(),
        o3d.pipelines.registration.ICPConvergenceCriteria(max_iteration=60))
    B.transform(icp.transformation)
    d = np.asarray(B.compute_point_cloud_distance(A))
    pts = np.asarray(B.points)
    report['points'] = {'mine': int(len(my_cloud)), 'raystudio': int(len(ray_cloud))}
    report['raystudio_to_mine'] = percentiles(d)
    _, nearest = cKDTree(fitted[:, :2]).query(pts[:, :2])
    walked = rel[nearest]
    edges = np.linspace(0, rel[-1], 7)
    report['cloud_difference_by_time_walked'] = [
        {'from_s': round(float(a)), 'to_s': round(float(b)), 'median_m': round(float(np.median(d[(walked >= a) & (walked < b)])), 4)}
        for a, b in zip(edges[:-1], edges[1:]) if ((walked >= a) & (walked < b)).sum() > 1000]

    times = point_scan_times(slam, finite)
    if times is not None:
        times = times - times[0]
        T = float(times.max())
        report['my_cloud_surface_gap'] = {
            'adjacent_baseline': surface_gap(my_cloud, times, (10, 25), (25, 40)),
            'end_vs_start': surface_gap(my_cloud, times, (0, 25), (T - 25, T)),
            'second_half_vs_first_half': surface_gap(my_cloud, times, (0, T / 2), (T / 2, T))}

    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(1, 2, figsize=(15, 5.5), gridspec_kw={'width_ratios': [1, 1.4]})
    ax[0].plot(rel, e * 100, lw=1)
    ax[0].plot(rel, np.polyval(np.polyfit(rel, e * 100, 1), rel), 'r--', lw=1, label='linear trend')
    ax[0].set_xlabel('time into scan (s)'); ax[0].set_ylabel('trajectory difference (cm)')
    ax[0].set_title('This app vs RayStudio: walked path'); ax[0].grid(alpha=.3); ax[0].legend()
    order = np.random.default_rng(0).permutation(len(pts))[::3]
    sc = ax[1].scatter(pts[order, 0], pts[order, 1], c=np.clip(d[order] * 100, 0, 10), s=0.05, cmap='turbo', vmin=0, vmax=10, rasterized=True)
    ax[1].plot(fitted[:, 0], fitted[:, 1], 'k-', lw=0.8)
    lo, hi = np.percentile(pts[:, :2], 1, axis=0), np.percentile(pts[:, :2], 99, axis=0)
    ax[1].set_xlim(lo[0], hi[0]); ax[1].set_ylim(lo[1], hi[1]); ax[1].set_aspect('equal')
    plt.colorbar(sc, ax=ax[1], label='distance to this app\'s cloud (cm, capped at 10)')
    ax[1].set_title('RayStudio points by distance to this app\'s cloud (top-down, random draw order)')
    plt.tight_layout(); plt.savefig(prefix + '.png', dpi=110)
    Path(prefix + '.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
