"""Orthographic previews of a coloured PLY written by raven_app.eagle_cameras."""
import sys
from pathlib import Path
import numpy as np
from PIL import Image


def load(path):
    with open(path, 'rb') as f:
        n = 0
        while True:
            line = f.readline().decode().strip()
            if line.startswith('element vertex'): n = int(line.split()[-1])
            if line == 'end_header': break
        v = np.fromfile(f, dtype=[('p', '<f4', 3), ('c', 'u1', 3)], count=n)
    return v['p'], v['c']


def render(p, c, ax, ay, depth_sign, out, width=1800, lo=None, hi=None):
    lo = np.percentile(p, 0.5, axis=0) if lo is None else np.asarray(lo, float)
    hi = np.percentile(p, 99.5, axis=0) if hi is None else np.asarray(hi, float)
    m = np.all((p >= lo) & (p <= hi), axis=1)
    q, col = p[m], c[m]
    az = 3 - ax - ay
    order = np.argsort(depth_sign * q[:, az])
    q, col = q[order], col[order]
    s = (width - 1) / (hi[ax] - lo[ax])
    height = int((hi[ay] - lo[ay]) * s) + 1
    x = ((q[:, ax] - lo[ax]) * s).astype(int)
    y = height - 1 - ((q[:, ay] - lo[ay]) * s).astype(int)
    img = np.zeros((height, width, 3), np.uint8)
    img[y, x] = col
    Image.fromarray(img).save(out)
    return img.shape


if __name__ == '__main__':
    ply, prefix = Path(sys.argv[1]), sys.argv[2]
    p, c = load(ply)
    print('top', render(p, c, 0, 1, 1, prefix + '_top.png'))
    print('front', render(p, c, 0, 2, -1, prefix + '_front.png'))
