"""What the Eagle's photos themselves say: when they were taken, how bright they are, what is in their way.

    turning_speed(trajectory, times)   rad/s of the scanner at each time
    camera_clock(...)                  seconds to add to each camera's time stamps
    compare_photos(...)                per photo, a brightness correction and the parts not to be trusted

The Eagle stamps its photos early: by one camera frame (91 ms), on some recordings by none or two
for one of the cameras.  At walking pace that misplaces colours by 10 to 20 cm.  The offset is not
recorded anywhere, so it is measured: with the right one, photos taken a moment apart show the same
picture at the same laser points.  The Raven's stamps are right: 2 ms on the first scan measured.

The cameras also expose independently, the rear one often twice as bright as the others, which
speckles every wall that two of them saw.

And whoever carries the scanner is in most of the photos, but not among the laser's points: the
scanner drops everything nearer than about 0.8 m. Left alone, hair and clothes end up as dark dots on
the walls behind.
"""
import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from scipy.spatial.transform import Rotation, Slerp

FRAME_S = 0.0906                  # the cameras' frame period; stamps lag by whole frames
CLOCK_RANGE_S = (-0.06, 0.34)     # offsets tried
CLOCK_PHOTOS = 160                # per camera
CLOCK_POINTS = 120_000
CLOCK_MIN_PEAK = 0.05             # the best offset must beat those a frame away by this much agreement
EXPOSURE_PLACES = 60_000
EXPOSURE_CELL_M = 0.03
#: pull of every photo towards its own exposure, against 1 for agreeing with its neighbours: enough to
#: keep a dark room dark next to a sunny yard, while neighbouring photos still match
EXPOSURE_KEEP = 0.3
#: the colour programs correct no more than this either way (natural log), and refuse a job with numbers over 4
EXPOSURE_LIMIT = 1.6
#: a photo taken while turning this fast (rad/s) counts half
STEADY_RAD_S = 0.15
COVER_GRID = (24, 32)             # rows and columns of cells a photo is judged in; the colour programs know the same
COVER_POINTS_PER_S = 6000         # laser points looked up, per second of the scan
COVER_DIFFERENCE = 0.4            # a colour this far (natural log) from what other photos show there is not the surface's
COVER_SHARE = 0.35                # more such colours than this in a cell: something is in front of the scene
COVER_RETURNS = 3                 # fewer laser returns than this from a cell: something is in front, too near for the laser


_LOG_LEVEL = np.log(np.arange(256, dtype=np.float32) + 8)


def _threads():
    return min(os.cpu_count() or 4, 8)


def turning_speed(trajectory, times):
    """How fast the scanner was turning, in rad/s, at each of times."""
    turns = Rotation.from_quat(trajectory[:, 4:8])
    speed = (turns[:-1].inv() * turns[1:]).magnitude() / np.diff(trajectory[:, 0])
    return np.interp(times, (trajectory[1:, 0] + trajectory[:-1, 0]) / 2, speed)


def steadiness(trajectory, times):
    """Rank of a photo by motion blur: 1 when the scanner was still, less the faster it turned."""
    return 1.0 / (1.0 + (turning_speed(trajectory, times) / STEADY_RAD_S) ** 2)


def _project(params, points_cam):
    """Pixel, distance from the principal point and depth of points in the camera frame (fisheye)."""
    fx, fy, cx, cy, k1, k2, _, _, k3, k4 = params[:10]
    across = np.hypot(points_cam[:, 0], points_cam[:, 1])
    angle = np.arctan2(across, points_cam[:, 2])
    square = angle * angle
    scale = angle * (1 + square * (k1 + square * (k2 + square * (k3 + square * k4)))) / np.maximum(across, 1e-9)
    u, v = fx * points_cam[:, 0] * scale + cx, fy * points_cam[:, 1] * scale + cy
    return u, v, np.hypot(u - cx, v - cy), points_cam[:, 2]


def _inside(u, v, radius, depth, size, margin, share=1.0):
    return (depth > 0.15) & (radius < share * 1620 * min(size) / 3840) & (u >= margin) & (v >= margin) \
        & (u < size[0] - margin) & (v < size[1] - margin)


def _read_photo(path, how):
    """cv2.imread for any folder: on Windows that one cannot open names outside ASCII. None when unreadable."""
    import cv2
    try:
        return cv2.imdecode(np.fromfile(path, np.uint8), how)
    except (OSError, cv2.error):  # missing, or empty
        return None


def _fine_pattern(path):
    """A photo at an eighth of its size, reduced to its fine pattern, so brightness does not matter."""
    import cv2
    gray = _read_photo(path, cv2.IMREAD_REDUCED_GRAYSCALE_8)
    if gray is None:
        return None
    level = cv2.LUT(gray, _LOG_LEVEL)
    return level - cv2.GaussianBlur(level, (0, 0), 6)


def _clock_photos(frames, trajectory):
    """About CLOCK_PHOTOS consecutive frames per camera, from the parts of the walk with most turning."""
    start, end = trajectory[0, 0] + 1.5, trajectory[-1, 0] - 1.5
    stamps = [stamp for items in frames.values() for _, stamp in items]
    rate = max(len(stamps) / max(max(stamps) - min(stamps), 1e-6) / max(len(frames), 1), 1e-6)
    block = 6.0
    wanted = max(1, int(np.ceil(CLOCK_PHOTOS / rate / block)))
    starts = np.arange(start, max(end - block, start) + 1e-6, block)
    photos = np.diff(np.searchsorted(np.sort(stamps), np.stack([starts, starts + block])), axis=0)[0]
    starts = starts[photos >= photos.max() / 2]  # a recording may lack photos for a part of the walk
    speed = np.array([np.median(np.minimum(turning_speed(trajectory, np.linspace(t, t + block, 30)), 0.8)) for t in starts])
    chosen = np.sort(starts[np.argsort(-speed, kind='stable')[:wanted]])
    return [(t, min(t + block, end)) for t in chosen]


def camera_clock(frames, calibration, trajectory, points, point_times, images_dir, image_size=(4000, 3000), log=None,
                 usual=FRAME_S):
    """{camera: seconds to add to its time stamps}, measured from the photos; {camera: how it was found}.

    usual: the offset to use where the photos do not tell.
    """
    log = log or (lambda message: None)
    offsets, how = {camera: usual for camera in frames}, {camera: 'usual offset' for camera in frames}
    if not any(frames.values()):
        return offsets, how
    blocks = _clock_photos(frames, trajectory)
    times = trajectory[:, 0]
    turns = Slerp(times, Rotation.from_quat(trajectory[:, 4:8]))
    rng = np.random.default_rng(0)
    # laser points scanned during those parts, 1 to 6 m from the scanner
    pool = np.concatenate([np.arange(*np.searchsorted(point_times, (a - 1, b + 1))) for a, b in blocks])
    pool = np.unique(rng.choice(pool, min(len(pool), 6 * CLOCK_POINTS), replace=False)) if len(pool) else pool
    at = np.stack([np.interp(point_times[pool], times, trajectory[:, 1 + axis]) for axis in range(3)], axis=1)
    away = np.linalg.norm(points[pool] - at, axis=1)
    pool = pool[(away > 1) & (away < 6)]
    pool = np.sort(rng.choice(pool, min(len(pool), CLOCK_POINTS), replace=False)) if len(pool) else pool
    if len(pool) < 5000:
        return offsets, how
    origin = points[pool[0]]
    sample, sample_times = (points[pool] - origin).astype(np.float32), point_times[pool]
    middle = sum(CLOCK_RANGE_S) / 2
    with ThreadPoolExecutor(_threads()) as workers:
        for camera, items in frames.items():
            items = [(name, stamp) for name, stamp in items if any(a <= stamp < b for a, b in blocks)]
            patterns = list(workers.map(lambda item: _fine_pattern(os.path.join(images_dir, item[0])), items))
            items = [item for item, pattern in zip(items, patterns) if pattern is not None]
            if len(items) < 20:
                continue
            patterns = np.stack([pattern for pattern in patterns if pattern is not None])
            height, width = patterns.shape[1:]
            stamps = np.array([stamp for _, stamp in items])
            params, R_cl, t_cl = calibration[camera]

            def in_camera(offset, photo, point):
                moment = np.clip(stamps + offset, times[0], times[-1])
                R_wb = turns(moment).as_matrix()
                t_wb = np.stack([np.interp(moment, times, trajectory[:, 1 + axis]) for axis in range(3)], axis=1)
                R_cw = R_cl @ R_wb.transpose(0, 2, 1)
                shift = (t_cl - np.einsum('nij,nj->ni', R_cw, t_wb - origin)).astype(np.float32)
                R_cw = R_cw.astype(np.float32)
                return np.stack([sum(R_cw[photo, row, axis] * sample[point, axis] for axis in range(3)) + shift[photo, row]
                                 for row in range(3)], axis=1)

            # every pair of a photo and a point scanned within a second of it, if roughly in front of the lens
            low, high = np.searchsorted(sample_times, stamps + middle - 1), np.searchsorted(sample_times, stamps + middle + 1)
            photo = np.repeat(np.arange(len(stamps)), high - low)
            point = np.arange(len(photo)) + np.repeat(low - (np.cumsum(high - low) - (high - low)), high - low)
            seen = in_camera(middle, photo, point)
            front = seen[:, 2] > 0.1 * np.linalg.norm(seen, axis=1)
            photo, point = photo[front], point[front]

            def agreement(offset):
                """1 when every photo shows the same pattern at the same laser points, 0 when unrelated."""
                u, v, radius, depth = _project(params, in_camera(offset, photo, point))
                inside = np.flatnonzero(_inside(u, v, radius, depth, image_size, 40, 0.9))
                x, y = (u[inside] - 3.5) / 8, (v[inside] - 3.5) / 8
                column, row = np.minimum(x.astype(np.int64), width - 2), np.minimum(y.astype(np.int64), height - 2)
                x, y, first = x - column, y - row, (photo[inside] * height + row) * width + column
                flat = patterns.ravel()
                value = (flat[first] * (1 - x) + flat[first + 1] * x) * (1 - y) \
                    + (flat[first + width] * (1 - x) + flat[first + width + 1] * x) * y
                value = np.clip(value.astype(np.float64), -1, 1)
                where = point[inside]
                count = np.bincount(where, minlength=len(sample))
                mean = np.bincount(where, value, minlength=len(sample)) / np.maximum(count, 1)
                several = count[where] >= 3
                if several.sum() < 1000:
                    return 0.0
                n = count[where][several]
                spread = np.mean((value - mean[where])[several] ** 2 * n / (n - 1))
                return 1 - spread / max(value[several].var(), 1e-12)

            tried = np.arange(CLOCK_RANGE_S[0], CLOCK_RANGE_S[1], 0.03)
            curve = np.array(list(workers.map(agreement, tried)))
            best = int(np.argmax(curve))
            elsewhere = curve[np.abs(tried - tried[best]) > 0.075]
            if curve[best] - elsewhere.max() < CLOCK_MIN_PEAK or best in (0, len(tried) - 1):
                continue
            tried = np.append(tried[best] + np.arange(-2, 3) * 0.01, 0.0)
            *curve, stamped = workers.map(agreement, tried)
            best = int(np.clip(np.argmax(curve), 1, 3))
            before, peak, after = curve[best - 1:best + 2]
            bend = before - 2 * peak + after
            shift = float(np.clip(0.005 * (before - after) / bend, -0.01, 0.01)) if bend < 0 else 0.0
            offsets[camera], how[camera] = round(float(tried[best]) + shift, 4), 'measured'
            log(f'{camera} camera: photos taken {offsets[camera] * 1000:.0f} ms after their time stamp '
                f'(agreement between photos {stamped:.2f} as stamped, {max(curve):.2f} corrected)')
    return offsets, how


def compare_photos(views, view_times, points, point_times, image_size=(4000, 3000)):
    """(gains, covered), from the colours that photos show at the laser points scanned within a second of them.

    gains, shape (photos, 3): the natural log of how much brighter (R, G, B) a photo is than its neighbours.
    covered, shape (photos, 24, 32): the cells of a photo that show something in front of the scene.
    """
    if len(views) < 2 or len(points) == 0:
        return np.zeros((len(views), 3)), np.zeros((len(views), *COVER_GRID), dtype=bool)
    view_times = np.asarray(view_times, dtype=np.float64)
    hits, place = _places(points, point_times)
    seconds = max(point_times.max() - point_times.min(), 1.0)
    spread = _thinned(len(points), int(len(points) / (seconds * COVER_POINTS_PER_S)), np.random.default_rng(0))
    spread = spread[np.argsort(point_times[spread], kind='stable')]
    on_places, spread = _look(views, view_times, [(points[some], point_times[some]) for some in (hits, spread)], image_size)
    gains = _exposure_gains(on_places, place)
    cameras = np.unique([os.path.dirname(str(view[0])) for view in views], return_inverse=True)[1]
    return gains, _covered_cells(spread, np.argsort(view_times, kind='stable'), cameras, gains)


def _thinned(count, step, rng):
    """One index out of every `step`, picked at random."""
    step = max(step, 1)
    some = np.arange(0, count - step + 1, step)
    return some + rng.integers(0, step, len(some))


def _places(points, point_times):
    """Points in places hit at least four times, in time order, and the 3 cm place each lies in.

    Every hit of a place is kept, so photos from separate visits are tied too.
    """
    rng = np.random.default_rng(0)
    some = _thinned(len(points), len(points) // 6_000_000, rng)
    cube = np.floor(points[some] / EXPOSURE_CELL_M).astype(np.int64) + 2 ** 20
    _, place, hits = np.unique(cube[:, 0] << 42 | cube[:, 1] << 21 | cube[:, 2], return_inverse=True, return_counts=True)
    solid = np.flatnonzero(hits >= 4)
    chosen = np.zeros(len(hits), dtype=bool)
    if len(solid):
        chosen[rng.choice(solid, min(len(solid), EXPOSURE_PLACES), replace=False)] = True
    kept = chosen[place]
    some, place = some[kept], np.unique(place[kept], return_inverse=True)[1]
    order = np.argsort(point_times[some], kind='stable')
    return some[order], place[order]


def _look(views, view_times, samples, image_size):
    """What each photo shows at the points scanned within a second of it: per sample, [(points, cells, colours), ...].

    samples: (points, their times in order) each. A photo is read once, at an eighth of its size.
    """
    import cv2
    rows, columns = COVER_GRID

    def look(i):
        path, R_cw, centre, params = views[i]
        found = []
        for points, times in samples:
            low, high = np.searchsorted(times, (view_times[i] - 1, view_times[i] + 1))
            u, v, radius, depth = _project(params, (points[low:high] - centre) @ R_cw.T)
            seen = np.flatnonzero(_inside(u, v, radius, depth, image_size, 8))
            found.append(((low + seen).astype(np.int32), u[seen] / image_size[0], v[seen] / image_size[1]))
        photo = _read_photo(path, cv2.IMREAD_REDUCED_COLOR_8) if any(len(which) for which, _, _ in found) else None
        if photo is None:
            return [(np.zeros(0, np.int32), np.zeros(0, np.int16), np.zeros((0, 3), np.uint8))] * len(samples)
        photo = cv2.blur(photo, (3, 3))
        height, width = photo.shape[:2]
        return [(which, (v * rows).astype(np.int16) * columns + (u * columns).astype(np.int16),
                 photo[(v * height).astype(int), (u * width).astype(int), ::-1]) for which, u, v in found]
    with ThreadPoolExecutor(_threads()) as workers:
        return list(zip(*workers.map(look, range(len(views)))))


def _linear(level):
    """The light behind an sRGB value (0..1)."""
    return np.where(level <= 0.04045, level / 12.92, ((level + 0.055) / 1.055) ** 2.4)


def _exposure_gains(looks, place):
    """Per photo, the natural log of how much brighter (R, G, B) it is than its neighbours.

    Photos that saw the same 3 cm of surface around the time it was scanned should agree on its
    colour.  Each surface's own colour is eliminated, then the photos' gains are fitted robustly.
    """
    from scipy.sparse import csr_matrix, diags
    from scipy.sparse.linalg import LinearOperator, cg
    count = len(looks)
    gains = np.zeros((count, 3))
    photo = np.repeat(np.arange(count), [len(which) for which, _, _ in looks])
    place = place[np.concatenate([which for which, _, _ in looks])]
    colour = np.concatenate([colour for _, _, colour in looks])
    usable = np.flatnonzero((colour.max(axis=1) < 247) & (colour.min(axis=1) > 10))    # neither burnt out nor black
    if len(usable) == 0:
        return gains
    if len(usable) > 1_500_000:
        usable = np.random.default_rng(0).choice(usable, 1_500_000, replace=False)
    place, photo, level = place[usable], photo[usable], np.log(_linear(colour[usable] / 255))
    rows = np.arange(len(place))
    by_place = csr_matrix((np.ones(len(rows)), (place, rows)), shape=(int(place.max()) + 1, len(rows)))
    by_photo = csr_matrix((np.ones(len(rows)), (photo, rows)), shape=(count, len(rows)))
    weight = np.ones(len(rows))
    for _ in range(3):
        weights = diags(weight)
        total = np.maximum(by_place @ weight, 1e-9)
        shared = (by_place @ weights @ by_photo.T).tocsr()      # weight each photo has on each place
        own = by_photo @ weight
        keep = (1 + EXPOSURE_KEEP) * own + 1e-9
        system = LinearOperator((count, count), dtype=np.float64,
                                matvec=lambda x: keep * np.ravel(x) - shared.T @ ((shared @ np.ravel(x)) / total))
        ready = LinearOperator((count, count), dtype=np.float64, matvec=lambda x: np.ravel(x) / keep)
        for channel in range(3):
            seen = weight * level[:, channel]
            right = by_photo @ seen - shared.T @ ((by_place @ seen) / total)
            gains[:, channel], _ = cg(system, right, x0=gains[:, channel], rtol=1e-4, maxiter=100, M=ready)
        left = level - gains[photo]
        left -= ((by_place @ (weight[:, None] * left)) / total[:, None])[place]
        error = np.abs(left).mean(axis=1)
        weight = 1 / (1 + (error / max(2 * 1.48 * np.median(error), 1e-9)) ** 2)
    # the middle photo keeps its brightness
    return np.clip(gains - np.median(gains, axis=0), -EXPOSURE_LIMIT, EXPOSURE_LIMIT)


def _covered_cells(looks, order, cameras, gains):
    """The cells of each photo that show something in front of the scene.

    Either sign will do: the laser got (almost) nothing back from there within a second of the photo, as from a
    body too near for it; or many colours differ from what the other photos show at the same points, as they do
    where someone stood in the way of this one. order: the photos by time.
    """
    from scipy.ndimage import correlate1d
    cells = COVER_GRID[0] * COVER_GRID[1]
    linear, dimmed = _linear(np.arange(256) / 255).astype(np.float32), np.exp(-gains).astype(np.float32)
    covered = np.zeros((len(looks), *COVER_GRID), dtype=bool)

    def with_neighbours(amount):
        """Each cell plus half of those beside it and a quarter of those at its corners."""
        for axis in (1, 2):
            amount = correlate1d(amount.reshape(-1, *COVER_GRID), [0.5, 1, 0.5], axis=axis, mode='constant')
        return amount.reshape(-1, cells)

    def judge(photos):
        """Photos taken one after the other: compares each with the rest."""
        which = np.concatenate([looks[i][0] for i in photos])
        photo = np.repeat(np.arange(len(photos)), [len(looks[i][0]) for i in photos])
        cell, colour = (np.concatenate([looks[i][k] for i in photos]) for k in (1, 2))
        if len(which) == 0:
            return
        which = which - which.min()
        usual_cell, cell = cameras[photos][photo] * cells + cell, photo * cells + cell
        burnt = colour.max(axis=1) >= 247
        several = np.flatnonzero(np.bincount(which)[which] >= 4)
        if len(several) < 1000:
            return
        # adding a little light: what differs in the dark is mostly noise. Burnt-out spots count as well: near glare no
        # colour is right
        level = np.log(linear[colour] * dimmed[photos][photo] + 0.01)
        first = np.where(burnt, 0.1, 1.0)
        weight, trust = first, np.ones((cameras.max() + 1) * cells)
        for _ in range(3):
            weight = weight * trust[usual_cell]
            total = np.bincount(which, weight) + 1e-6
            error = sum(np.abs(level[:, c] - (np.bincount(which, weight * level[:, c]) / total)[which]) for c in range(3)) / 3
            weight = first / (1 + (2 * error / COVER_DIFFERENCE) ** 2)
            off = error[several] > COVER_DIFFERENCE
            seen = np.bincount(usual_cell[several], minlength=len(trust))
            # a cell that is covered in most photos of this camera; half where there is too little to tell
            usual = np.where(seen < 100, 0.5, np.bincount(usual_cell[several], off, len(trust)) / np.maximum(seen, 1))
            trust = (1 - np.minimum(usual, 0.95)) ** 4
        size, usual = len(photos) * cells, usual.reshape(-1, cells)[cameras[photos]]
        seen = np.bincount(cell[several], minlength=size).reshape(-1, cells).astype(float)
        off = np.bincount(cell[several], off, size).reshape(-1, cells)
        alone, around = (off + 4 * usual) / (seen + 4), (with_neighbours(off) + 4 * usual) / (with_neighbours(seen) + 4)
        returns = np.bincount(cell, minlength=size).reshape(-1, cells)
        found = (np.maximum(alone, around) > COVER_SHARE) | (returns < COVER_RETURNS)
        covered[photos] = found.reshape(-1, *COVER_GRID)
    with ThreadPoolExecutor(min(_threads(), 4)) as workers:
        list(workers.map(judge, np.array_split(order, max(1, len(order) // 500))))
    return covered
