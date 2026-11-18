"""
Room Scanner — automatic reconstruction service.

Two endpoints:

    detect       one frame  -> object suggestions            (unchanged)
    reconstruct  N frames   -> a complete room, automatically

`reconstruct` is the one that removes the tapping. The client sends a handful of
frames from a sweep, each with the phone's orientation at the instant it was
taken, and gets back a finished room outline with doors, windows and furniture.

------------------------------------------------------------------------------
HOW IT WORKS, AND WHY IT IS NOT STRUCTURE-FROM-MOTION
------------------------------------------------------------------------------

The hard part of reconstructing a room from pictures is normally working out
where the camera was. Structure-from-motion solves that by matching features
between frames, which fails on plain painted walls — exactly the walls this app
exists to measure.

We do not have to solve it. The phone already knows which way it is pointing,
and the client sends that with every frame. So the camera pose is an INPUT, not
something to be recovered. What is left is a segmentation problem:

  1. Segment each frame (ADE20K classes). Take the FLOOR mask.
  2. For each image column, the topmost floor pixel is the point where the wall
     meets the floor — the same junction a person would tap.
  3. Back-project that pixel through the known camera rotation onto the floor
     plane, a known height below the camera. That yields a metric coordinate.
     This is identical to the client's own ray cast, which reconstructs a test
     room to zero error.
  4. Repeat across every column of every frame. Each frame contributes an
     angular sector; together they cover the room.
  5. Collapse to a polar profile — radius as a function of bearing — because a
     room seen from one standing point is star-shaped. Take a high percentile
     per bearing bin so furniture standing in front of a wall does not pull the
     wall inwards.
  6. Simplify the profile into straight segments. Those are the walls, and
     their intersections are the corners.

Doors and windows come from the same segmentation, projected onto the wall they
sit on by bearing. Furniture comes from the detector, placed by its ground
contact point.

------------------------------------------------------------------------------
WHAT THIS SERVICE NOW RETURNS, AND THE BOUNDARY THAT MOVED
------------------------------------------------------------------------------

The earlier version deliberately returned no geometry, on the grounds that only
the browser knew the camera pose. That reasoning no longer applies: the pose is
sent with every frame, so the geometry can be computed correctly here.

What has NOT changed is that every number is derived, never invented. The
network segments pixels; trigonometry does the measuring. A wrong segmentation
produces a visibly wrong wall, not a plausible fabrication. Everything comes
back with a confidence and lands in an editor where it can be corrected.
"""

import base64
import io
import json
import math
import re

import gradio as gr
import numpy as np
from PIL import Image

try:
    import spaces          # ZeroGPU only; absent on CPU basic
    HAS_ZERO_GPU = True
except ImportError:                                   # pragma: no cover
    HAS_ZERO_GPU = False

    class _Shim:
        @staticmethod
        def GPU(fn=None, **_kw):
            return fn if fn else (lambda f: f)

    spaces = _Shim()

from transformers import pipeline

SEG_ID = "nvidia/segformer-b4-finetuned-ade-512-512"
DETECTOR_ID = "hustvl/yolos-small"
DEPTH_ID = "depth-anything/Depth-Anything-V2-Small-hf"

_seg = None
_detector = None
_depther = None


def segmenter():
    global _seg
    if _seg is None:
        _seg = pipeline("image-segmentation", model=SEG_ID)
    return _seg


def detector():
    global _detector
    if _detector is None:
        _detector = pipeline("object-detection", model=DETECTOR_ID)
    return _detector


def depther():
    global _depther
    if _depther is None:
        try:
            _depther = pipeline("depth-estimation", model=DEPTH_ID)
        except Exception:
            _depther = False
    return _depther


# --------------------------------------------------------------------------
# Label handling. Matching ADE20K by NAME rather than by class index, because
# index order differs between checkpoints and a silent off-by-one would put the
# ceiling where the floor should be.
# --------------------------------------------------------------------------
FLOOR_LABELS = {"floor", "flooring", "rug", "carpet", "mat", "earth", "ground"}
WALL_LABELS = {"wall"}
CEILING_LABELS = {"ceiling"}
DOOR_LABELS = {"door", "double door", "screen door"}
WINDOW_LABELS = {"windowpane", "window", "screen"}

# ADE20K label -> the app's object catalogue (js/core/schema.js OBJECTS)
SEG_OBJECTS = {
    "bed": "bed_double",
    "sofa": "sofa_3",
    "armchair": "armchair",
    "chair": "chair",
    "swivel chair": "chair",
    "table": "dining_table",
    "coffee table": "coffee_table",
    "desk": "desk",
    "wardrobe": "wardrobe",
    "closet": "wardrobe",
    "cabinet": "cabinet",
    "chest of drawers": "dresser",
    "shelf": "bookshelf",
    "bookcase": "bookshelf",
    "toilet": "toilet",
    "sink": "basin",
    "bathtub": "bath",
    "shower": "shower",
    "refrigerator": "fridge",
    "oven": "oven",
    "stove": "hob",
    "dishwasher": "dishwasher",
    "washer": "washer",
    "television receiver": "tv",
    "crt screen": "tv",
    "screen door": None,
    "radiator": "radiator",
    "stairs": "stairs",
    "stairway": "stairs",
    "fireplace": "fireplace",
    "countertop": "counter",
    "kitchen island": "island",
    "pot": "plant",
    "plant": "plant",
}

COCO_OBJECTS = {
    "bed": "bed_double", "couch": "sofa_3", "chair": "chair",
    "dining table": "dining_table", "tv": "tv", "toilet": "toilet",
    "sink": "basin", "refrigerator": "fridge", "oven": "oven",
    "potted plant": "plant", "book": "bookshelf",
}

MIN_SCORE = 0.45


# --------------------------------------------------------------------------
# Geometry. Deliberately mirrors js/capture/raycast.js and
# js/capture/orientation.js so both sides agree to the last decimal.
# --------------------------------------------------------------------------
def rotation_matrix(alpha, beta, gamma):
    """W3C deviceorientation Z-X'-Y'' intrinsic rotation, device -> world."""
    a, b, g = math.radians(alpha), math.radians(beta), math.radians(gamma)
    cA, sA = math.cos(a), math.sin(a)
    cB, sB = math.cos(b), math.sin(b)
    cG, sG = math.cos(g), math.sin(g)
    return np.array([
        [cA * cG - sA * sB * sG, -sA * cB, cA * sG + sA * sB * cG],
        [sA * cG + cA * sB * sG,  cA * cB, sA * sG - cA * sB * cG],
        [-cB * sG,                sB,      cB * cG],
    ])


def screen_rotation(angle_deg):
    """The screen may be rotated relative to the device body."""
    t = math.radians(angle_deg)
    c, s = math.cos(t), math.sin(t)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


def floor_points(px, py, width, height, pose, camera_height, fov_deg):
    """Image pixels -> metric plan coordinates on the floor.

    px, py are arrays of pixel coordinates. Returns (xy, valid) where xy is
    (N, 2) in the plan frame: x right, y down the page, metres, relative to
    where the surveyor stood.
    """
    tan_h = math.tan(math.radians(fov_deg) / 2.0)
    tan_v = tan_h * (height / float(width))

    nx = (px / float(width)) * 2.0 - 1.0
    ny = (py / float(height)) * 2.0 - 1.0

    # Ray in the screen-camera frame; the rear camera looks along -z.
    d_cam = np.stack([nx * tan_h, -ny * tan_v, -np.ones_like(nx)], axis=1)

    R = rotation_matrix(pose["alpha"], pose["beta"], pose["gamma"])
    Rs = screen_rotation(pose.get("screenAngle", 0.0))
    d_world = (R @ Rs @ d_cam.T).T

    dz = d_world[:, 2]
    valid = dz < -0.02                      # must point below the horizon
    t = np.where(valid, -camera_height / np.where(valid, dz, -1.0), 0.0)

    wx = d_world[:, 0] * t
    wy = d_world[:, 1] * t
    rng = np.hypot(wx, wy)
    valid &= (t > 0) & (rng < 30.0)         # 30 m is beyond any room

    return np.stack([wx, -wy], axis=1), valid


def decode(data_url):
    payload = re.sub(r"^data:image/[a-zA-Z+]+;base64,", "", data_url or "")
    return Image.open(io.BytesIO(base64.b64decode(payload))).convert("RGB")


def masks_by_label(seg_result):
    """pipeline output -> {label: bool array}, merged across duplicate labels."""
    out = {}
    for item in seg_result:
        label = str(item.get("label", "")).lower().strip()
        m = np.array(item["mask"]) > 127
        out[label] = out[label] | m if label in out else m
    return out


def union(masks, wanted):
    got = None
    for label, m in masks.items():
        if label in wanted:
            got = m if got is None else (got | m)
    return got


# --------------------------------------------------------------------------
# The reconstruction itself
# --------------------------------------------------------------------------
def wall_floor_points(floor_mask, wall_mask, pose, camera_height, fov_deg, step=6):
    """Find the wall-floor junction and back-project it.

    For each image column the topmost floor pixel is the junction — the same
    place a person is told to tap. Columns where a wall does not actually sit
    above the floor are dropped: that guards against a table top or a doorway
    through to another room being read as the edge of this one.
    """
    h, w = floor_mask.shape
    cols, rows = [], []

    for x in range(0, w, step):
        col = floor_mask[:, x]
        ys = np.flatnonzero(col)
        if ys.size < 4:
            continue
        y = int(ys.min())
        if y <= 1:
            continue                       # floor runs off the top: no junction
        if wall_mask is not None:
            above = wall_mask[max(0, y - 12):y, x]
            if above.size and above.mean() < 0.34:
                continue                   # nothing wall-like above it
        cols.append(x)
        rows.append(y)

    if not cols:
        return np.zeros((0, 2)), np.zeros(0)

    xy, valid = floor_points(
        np.array(cols, dtype=float) + step / 2.0,
        np.array(rows, dtype=float),
        w, h, pose, camera_height, fov_deg,
    )
    return xy[valid], np.hypot(xy[valid][:, 0], xy[valid][:, 1])


def wall_ceiling_points(ceiling_mask, wall_mask, pose, drop, fov_deg, step=6):
    """The wall-CEILING junction, back-projected onto the ceiling plane.

    This is what rescues a room with furniture in it. A sofa against a wall can
    hide that wall's base completely from where you are standing — and what was
    never in shot cannot be recovered from the floor, at any percentile, with
    any amount of extra sweeping.

    But the wall is still perfectly visible above the sofa. Nothing stands in
    front of the ceiling. So the same ray cast, aimed upward at a plane `drop`
    metres above the camera instead of `camera_height` below it, measures the
    same wall at a height no furniture reaches.
    """
    h, w = ceiling_mask.shape
    cols, rows = [], []

    for x in range(0, w, step):
        col = ceiling_mask[:, x]
        ys = np.flatnonzero(col)
        if ys.size < 4:
            continue
        y = int(ys.max())                  # lowest ceiling pixel = the junction
        if y >= h - 2:
            continue
        if wall_mask is not None:
            below = wall_mask[y + 1:min(h, y + 13), x]
            if below.size and below.mean() < 0.34:
                continue
        cols.append(x)
        rows.append(y)

    if not cols:
        return np.zeros((0, 2))

    # Identical maths to the floor cast, with the plane above rather than below:
    # the ray must point UP, and the plane sits +drop away.
    tan_h = math.tan(math.radians(fov_deg) / 2.0)
    tan_v = tan_h * (h / float(w))
    nx = (np.array(cols, dtype=float) + step / 2.0) / float(w) * 2.0 - 1.0
    ny = (np.array(rows, dtype=float)) / float(h) * 2.0 - 1.0
    d_cam = np.stack([nx * tan_h, -ny * tan_v, -np.ones_like(nx)], axis=1)

    R = rotation_matrix(pose["alpha"], pose["beta"], pose["gamma"])
    Rs = screen_rotation(pose.get("screenAngle", 0.0))
    d_world = (R @ Rs @ d_cam.T).T

    dz = d_world[:, 2]
    valid = dz > 0.02
    t = np.where(valid, drop / np.where(valid, dz, 1.0), 0.0)
    wx = d_world[:, 0] * t
    wy = d_world[:, 1] * t
    valid &= (t > 0) & (np.hypot(wx, wy) < 30.0)

    return np.stack([wx, -wy], axis=1)[valid]


def solve_ceiling_drop(floor_profile, ceiling_profile, assumed_drop):
    """How far above the camera the ceiling really is.

    Everything measured against the ceiling plane scales linearly with that
    height, exactly as the floor scales with camera height. So where a bearing
    shows BOTH the floor and the ceiling, the two must report the same wall —
    and the ratio between them gives the true drop. No tape measure, no guess.
    """
    fmap = {round(a, 4): r for a, r, _ in floor_profile}
    ratios = []
    for a, r_c, _ in ceiling_profile:
        r_f = fmap.get(round(a, 4))
        if r_f and r_c > 0.3 and r_f > 0.3:
            ratios.append(r_f / r_c)
    if len(ratios) < 8:
        return assumed_drop, None
    k = float(np.median(ratios))
    if not (0.4 < k < 2.5):
        return assumed_drop, None
    return assumed_drop * k, round(k, 4)


def polar_profile(points, bin_deg=2.0, percentile=80.0, min_hits=2):
    """Collapse a cloud of boundary points into radius per bearing.

    A room seen from one standing position is star-shaped, so radius as a
    function of bearing is the natural description and it removes the ordering
    problem entirely.

    The percentile is the important parameter. Furniture in front of a wall
    produces short radii in that direction; the wall itself produces the long
    ones. Taking a high percentile rather than the median biases towards the
    wall, which is what we are trying to measure.
    """
    if len(points) == 0:
        return []

    bearings = (np.degrees(np.arctan2(points[:, 0], -points[:, 1])) + 360.0) % 360.0
    radii = np.hypot(points[:, 0], points[:, 1])

    nbins = int(round(360.0 / bin_deg))
    idx = np.minimum((bearings / bin_deg).astype(int), nbins - 1)

    profile = []
    for b in range(nbins):
        sel = radii[idx == b]
        if sel.size < min_hits:
            continue
        r = float(np.percentile(sel, percentile))
        ang = math.radians((b + 0.5) * bin_deg)
        profile.append((ang, r, int(sel.size)))
    return profile


def profile_to_polygon(profile, tolerance=0.12):
    """Simplify the polar profile straight into a polygon.

    Fast and accurate on an empty room, but it traces whatever it sees — so a
    sofa against a wall becomes part of the outline. fit_walls() is preferred;
    this is the fallback when too few walls can be fitted.
    """
    if len(profile) < 8:
        return []

    pts = [(r * math.sin(a), -r * math.cos(a)) for a, r, _ in profile]
    simplified = douglas_peucker(pts, tolerance, closed=True)

    cleaned = []
    for i, p in enumerate(simplified):
        a = simplified[i - 1]
        b = simplified[(i + 1) % len(simplified)]
        v1 = (p[0] - a[0], p[1] - a[1])
        v2 = (b[0] - p[0], b[1] - p[1])
        n1 = math.hypot(*v1)
        n2 = math.hypot(*v2)
        if n1 < 1e-6 or n2 < 1e-6:
            continue
        cos = (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)
        if cos > 0.985 and n1 > 0.25 and n2 > 0.25:
            continue
        cleaned.append(p)

    return cleaned if len(cleaned) >= 3 else simplified


# --------------------------------------------------------------------------
# Wall fitting
#
# The reason this exists rather than just simplifying the profile: furniture.
# A sofa against a wall hides that wall in every single frame, so no percentile
# and no amount of extra sweeping recovers it — the outline simply gets traced
# around the sofa and the room comes out too small.
#
# The fix is a prior that is almost always true indoors: a wall is straight,
# and it is the OUTERMOST thing in its direction. So instead of tracing the
# profile, break it into straight runs, fit a line to each, and where two runs
# lie along the same line keep the one further from where you stood. The wall
# visible on either side of the sofa then defines the wall behind it.
# --------------------------------------------------------------------------
def _segment_runs(pts, tol):
    """Split an ordered point sequence into runs that lie on a straight line."""
    runs = []
    n = len(pts)
    start = 0
    while start < n - 1:
        end = start + 1
        while end < n - 1 and _max_deviation(pts[start:end + 2]) <= tol:
            end += 1
        runs.append((start, end))
        start = end
    return runs


def _max_deviation(seq):
    if len(seq) < 3:
        return 0.0
    x1, y1 = seq[0]
    x2, y2 = seq[-1]
    dx, dy = x2 - x1, y2 - y1
    den = math.hypot(dx, dy)
    if den < 1e-9:
        return 1e9
    worst = 0.0
    for px, py in seq[1:-1]:
        d = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / den
        worst = max(worst, d)
    return worst


def _fit_line(seq):
    """Total least squares. Returns (centroid, unit direction)."""
    arr = np.asarray(seq, dtype=float)
    c = arr.mean(axis=0)
    u, s, vt = np.linalg.svd(arr - c, full_matrices=False)
    d = vt[0]
    return c, d / (np.linalg.norm(d) or 1.0)


def fit_walls(profile, tol=0.085, min_points=5, min_length=0.45):
    """Polar profile -> polygon, via straight walls rather than a traced outline."""
    if len(profile) < 14:
        return []

    pts = [(r * math.sin(a), -r * math.cos(a)) for a, r, _ in profile]
    runs = _segment_runs(pts, tol)

    walls = []
    for a, b in runs:
        seq = pts[a:b + 1]
        if len(seq) < min_points:
            continue
        length = math.hypot(seq[-1][0] - seq[0][0], seq[-1][1] - seq[0][1])
        if length < min_length:
            continue
        c, d = _fit_line(seq)
        # Signed distance from the standing point to the line.
        normal = np.array([-d[1], d[0]])
        offset = float(np.dot(c, normal))
        mid_bearing = math.degrees(math.atan2(
            (seq[0][0] + seq[-1][0]) / 2.0, -(seq[0][1] + seq[-1][1]) / 2.0)) % 360.0
        walls.append({
            "c": c, "d": d, "normal": normal, "offset": offset,
            "length": length, "n": len(seq), "bearing": mid_bearing,
            "seq": seq,
        })

    if len(walls) < 3:
        return []

    # Merge runs that lie on the SAME line. The profile starts at due north, so
    # a wall straddling that bearing always arrives as two pieces — and trying
    # to intersect two halves of one wall yields no corner at all, which is why
    # this has to happen before anything else.
    walls = _merge_collinear(walls)
    if len(walls) < 3:
        return []

    # Drop a wall that lies along the same line as a longer one but nearer the
    # standing point: that is furniture in front of the real wall.
    kept = []
    for w in sorted(walls, key=lambda z: -z["length"]):
        occluded = False
        for k in kept:
            parallel = abs(float(np.dot(w["d"], k["d"]))) > 0.985
            if not parallel:
                continue
            gap = abs(abs(w["offset"]) - abs(k["offset"]))
            bearing_gap = abs(((w["bearing"] - k["bearing"]) % 360 + 540) % 360 - 180)
            # Same direction, roughly the same part of the room, but closer in.
            if bearing_gap < 55 and 0.05 < gap < 1.6 and abs(w["offset"]) < abs(k["offset"]):
                occluded = True
                break
        if not occluded:
            kept.append(w)

    if len(kept) < 3:
        return []

    kept.sort(key=lambda z: z["bearing"])

    # Corners are where consecutive walls meet.
    poly = []
    for i in range(len(kept)):
        w1 = kept[i]
        w2 = kept[(i + 1) % len(kept)]
        p = _intersect(w1, w2)
        if p is None:
            return []
        # A corner implausibly far away means two near-parallel walls were
        # intersected; the traced outline is safer than a spike to infinity.
        if math.hypot(p[0], p[1]) > 25.0:
            return []
        poly.append(p)

    return poly if len(poly) >= 3 else []


def _merge_collinear(walls, offset_tol=0.14):
    """Combine runs that lie along one line, and refit from all their points."""
    merged = []
    for w in sorted(walls, key=lambda z: -z["length"]):
        target = None
        for m in merged:
            if abs(float(np.dot(w["d"], m["d"]))) <= 0.985:
                continue
            if abs(abs(w["offset"]) - abs(m["offset"])) > offset_tol:
                continue
            # Same line, but check the normals agree in sign — two opposite
            # walls of a narrow room are parallel and equidistant, and must not
            # be fused into one.
            if float(np.dot(w["normal"], m["normal"])) * w["offset"] * m["offset"] < 0:
                continue
            target = m
            break
        if target is None:
            merged.append(dict(w))
            continue
        seq = target["seq"] + w["seq"]
        c, d = _fit_line(seq)
        normal = np.array([-d[1], d[0]])
        xs = [p[0] for p in seq]
        ys = [p[1] for p in seq]
        target.update({
            "c": c, "d": d, "normal": normal,
            "offset": float(np.dot(c, normal)),
            "length": math.hypot(max(xs) - min(xs), max(ys) - min(ys)),
            "n": len(seq), "seq": seq,
            "bearing": math.degrees(math.atan2(c[0], -c[1])) % 360.0,
        })
    return merged


def _intersect(w1, w2):
    d1, d2 = w1["d"], w2["d"]
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 0.06:                    # too close to parallel to trust
        return None
    diff = w2["c"] - w1["c"]
    t = (diff[0] * d2[1] - diff[1] * d2[0]) / den
    p = w1["c"] + d1 * t
    return (float(p[0]), float(p[1]))


def douglas_peucker(points, epsilon, closed=False):
    pts = list(points)
    if closed and len(pts) > 2:
        pts = pts + [pts[0]]
    keep = _dp(pts, epsilon)
    if closed and len(keep) > 1 and keep[0] == keep[-1]:
        keep = keep[:-1]
    return keep


def _dp(pts, epsilon):
    if len(pts) < 3:
        return list(pts)
    start, end = pts[0], pts[-1]
    dx, dy = end[0] - start[0], end[1] - start[1]
    den = math.hypot(dx, dy)
    worst, index = 0.0, 0
    for i in range(1, len(pts) - 1):
        px, py = pts[i]
        if den < 1e-9:
            d = math.hypot(px - start[0], py - start[1])
        else:
            d = abs(dy * px - dx * py + end[0] * start[1] - end[1] * start[0]) / den
        if d > worst:
            worst, index = d, i
    if worst <= epsilon:
        return [start, end]
    left = _dp(pts[:index + 1], epsilon)
    right = _dp(pts[index:], epsilon)
    return left[:-1] + right


def squarish(points, tol_deg=14.0, iterations=60):
    """Pull near-axis walls onto the dominant grid. Mirrors RS.Geom.squareUp."""
    n = len(points)
    if n < 3:
        return points

    # Length-weighted dominant orientation, modulo 90 degrees.
    best_ang, best_score = 0.0, -1.0
    for cand in np.arange(0.0, 90.0, 0.5):
        score = 0.0
        for i in range(n):
            a, b = points[i], points[(i + 1) % n]
            L = math.hypot(b[0] - a[0], b[1] - a[1])
            if L < 0.05:
                continue
            ang = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) - cand
            dev = abs(((ang % 90.0) + 90.0) % 90.0)
            dev = min(dev, 90.0 - dev)
            score += L * max(0.0, 1.0 - dev / tol_deg)
        if score > best_score:
            best_ang, best_score = cand, score

    t = math.radians(-best_ang)
    c, s = math.cos(t), math.sin(t)
    work = [[p[0] * c - p[1] * s, p[0] * s + p[1] * c] for p in points]

    locked = []
    for i in range(n):
        a, b = work[i], work[(i + 1) % n]
        ang = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))
        nearest = round(ang / 90.0) * 90.0
        dev = abs(((ang - nearest) % 360.0 + 540.0) % 360.0 - 180.0)
        if dev <= tol_deg:
            locked.append("h" if abs(((nearest % 180) + 180) % 180) < 45 else "v")
        else:
            locked.append(None)

    for _ in range(iterations):
        for e in range(n):
            kind = locked[e]
            if not kind:
                continue
            a, b = work[e], work[(e + 1) % n]
            if kind == "h":
                m = (a[1] + b[1]) / 2.0
                a[1] = b[1] = m
            else:
                m = (a[0] + b[0]) / 2.0
                a[0] = b[0] = m

    t = math.radians(best_ang)
    c, s = math.cos(t), math.sin(t)
    return [(p[0] * c - p[1] * s, p[0] * s + p[1] * c) for p in work]


def openings_from_masks(masks, pose, fov_deg, width, height, kind_labels, op_type):
    """Doors and windows as bearing spans.

    Deliberately bearing only. The horizontal extent of a door is accurate
    regardless of how high up the frame it appears, whereas its distance is not
    — so the client places it by intersecting the bearing with the wall it has
    already measured.
    """
    mask = union(masks, kind_labels)
    if mask is None:
        return []

    tan_h = math.tan(math.radians(fov_deg) / 2.0)
    out = []
    cols = np.flatnonzero(mask.any(axis=0))
    if cols.size == 0:
        return []

    # Split into runs of adjacent columns: one run per opening.
    breaks = np.flatnonzero(np.diff(cols) > 12)
    groups = np.split(cols, breaks + 1)

    R = rotation_matrix(pose["alpha"], pose["beta"], pose["gamma"])
    Rs = screen_rotation(pose.get("screenAngle", 0.0))

    for g in groups:
        if g.size < max(8, width * 0.02):
            continue
        span = []
        for x in (int(g.min()), int(g.max())):
            nx = (x / float(width)) * 2.0 - 1.0
            d = np.array([nx * tan_h, 0.0, -1.0])
            dw = R @ Rs @ d
            span.append(math.degrees(math.atan2(dw[0], dw[1])) % 360.0)
        cover = float(mask[:, g].mean())
        out.append({
            "type": op_type,
            "bearing_from": round(span[0], 2),
            "bearing_to": round(span[1], 2),
            "confidence": round(min(0.7, 0.3 + cover), 3),
        })
    return out


def objects_from_masks(masks, pose, camera_height, fov_deg, width, height):
    """Furniture placed at its ground contact point — the bottom of its mask."""
    out = []
    for label, mask in masks.items():
        mapped = SEG_OBJECTS.get(label)
        if not mapped:
            continue
        ys, xs = np.nonzero(mask)
        if xs.size < (width * height) * 0.002:
            continue
        cx = float(np.median(xs))
        base = float(np.percentile(ys, 98))     # bottom edge, robust to specks
        xy, valid = floor_points(
            np.array([cx]), np.array([base]), width, height,
            pose, camera_height, fov_deg,
        )
        if not valid[0]:
            continue
        out.append({
            "type": mapped,
            "label": label,
            "x": round(float(xy[0, 0]), 3),
            "y": round(float(xy[0, 1]), 3),
            "confidence": round(min(0.5, 0.2 + xs.size / float(width * height)), 3),
        })
    return out


@spaces.GPU(duration=110)
def reconstruct(frames_json, camera_height=1.45, fov_deg=66.0):
    """N posed frames -> one finished room. This is the automatic path."""
    try:
        frames = json.loads(frames_json) if isinstance(frames_json, str) else frames_json
    except Exception as exc:
        return {"ok": False, "error": "Could not read the frames: %s" % exc}

    if not frames:
        return {"ok": False, "error": "No frames were sent."}

    camera_height = float(camera_height or 1.45)
    fov_deg = float(fov_deg or 66.0)

    seg = segmenter()
    assumed_drop = max(0.4, 2.4 - camera_height)   # a 2.4 m ceiling, refined below
    all_boundary = []
    all_ceiling = []
    openings, objects = [], []
    diagnostics = {"frames": len(frames), "used": 0, "no_floor": 0, "columns": 0}

    for fr in frames[:24]:                      # a sweep needs no more than this
        try:
            img = decode(fr.get("image"))
        except Exception:
            continue
        w, h = img.size
        pose = {
            "alpha": float(fr.get("alpha", 0.0)),
            "beta": float(fr.get("beta", 90.0)),
            "gamma": float(fr.get("gamma", 0.0)),
            "screenAngle": float(fr.get("screenAngle", 0.0)),
        }

        try:
            masks = masks_by_label(seg(img))
        except Exception:
            continue

        floor = union(masks, FLOOR_LABELS)
        wall = union(masks, WALL_LABELS)
        ceiling = union(masks, CEILING_LABELS)
        if ceiling is not None and ceiling.mean() > 0.005:
            cpts = wall_ceiling_points(ceiling, wall, pose, assumed_drop, fov_deg)
            if len(cpts):
                all_ceiling.append(cpts)
        if floor is None or floor.mean() < 0.01:
            diagnostics["no_floor"] += 1
            continue

        pts, _ = wall_floor_points(floor, wall, pose, camera_height, fov_deg)
        if len(pts):
            all_boundary.append(pts)
            diagnostics["columns"] += len(pts)
            diagnostics["used"] += 1

        openings += openings_from_masks(masks, pose, fov_deg, w, h, DOOR_LABELS, "door")
        openings += openings_from_masks(masks, pose, fov_deg, w, h, WINDOW_LABELS, "window")
        objects += objects_from_masks(masks, pose, camera_height, fov_deg, w, h)

    if not all_boundary:
        return {
            "ok": False,
            "error": "No floor could be found in any frame. Point the camera lower so the "
                     "bottom of the walls is in shot, and make sure the room is well lit.",
            "diagnostics": diagnostics,
        }

    cloud = np.concatenate(all_boundary, axis=0)
    floor_profile = polar_profile(cloud)

    # Prefer the ceiling junction wherever it exists: nothing stands in front of
    # the ceiling, so it measures walls that furniture hides at floor level.
    profile = floor_profile
    ceiling_profile = []
    if all_ceiling:
        ceiling_cloud = np.concatenate(all_ceiling, axis=0)
        raw_ceiling = polar_profile(ceiling_cloud)
        true_drop, k = solve_ceiling_drop(floor_profile, raw_ceiling, assumed_drop)
        diagnostics["ceiling_scale"] = k
        diagnostics["ceiling_height_m"] = round(camera_height + true_drop, 2)
        if k:
            ceiling_profile = [(a, r * k, n) for a, r, n in raw_ceiling]
            cmap = {round(a, 4): (r, n) for a, r, n in ceiling_profile}
            fmap = {round(a, 4): (r, n) for a, r, n in floor_profile}
            merged_profile = []
            for key in sorted(set(list(cmap.keys()) + list(fmap.keys()))):
                c = cmap.get(key)
                f = fmap.get(key)
                # Ceiling wins where both exist, and it is the only reading in
                # the directions that matter most — the ones with a sofa in them.
                use = c if c else f
                merged_profile.append((key, use[0], use[1]))
            profile = merged_profile

    diagnostics["floor_bins"] = len(floor_profile)
    diagnostics["ceiling_bins"] = len(ceiling_profile)
    diagnostics["profile_bins"] = len(profile)
    diagnostics["coverage_deg"] = round(len(profile) * 2.0, 1)

    # Wall fitting first, because it sees past furniture. Fall back to tracing
    # the profile only if too few walls could be fitted to close a room.
    polygon = fit_walls(profile)
    method = "wall-fit"
    if len(polygon) < 3:
        polygon = profile_to_polygon(profile)
        method = "traced"
    if len(polygon) < 3:
        return {
            "ok": False,
            "error": "The floor was found but its outline could not be resolved into walls. "
                     "Try turning more slowly, all the way round.",
            "diagnostics": diagnostics,
        }

    polygon = squarish(polygon)
    diagnostics["method"] = method

    # De-duplicate furniture: the same sofa appears in several frames.
    merged = []
    for o in sorted(objects, key=lambda z: -z["confidence"]):
        if any(o["type"] == m["type"] and math.hypot(o["x"] - m["x"], o["y"] - m["y"]) < 0.9
               for m in merged):
            continue
        merged.append(o)

    # And likewise for openings, which are bearing spans.
    merged_ops = []
    for o in sorted(openings, key=lambda z: -z["confidence"]):
        mid = ((o["bearing_from"] + o["bearing_to"]) / 2.0) % 360.0
        if any(abs(((mid - ((m["bearing_from"] + m["bearing_to"]) / 2.0)) % 360 + 540) % 360 - 180) < 8.0
               and o["type"] == m["type"] for m in merged_ops):
            continue
        merged_ops.append(o)

    area = 0.0
    for i in range(len(polygon)):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % len(polygon)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2.0

    # Coverage is the honest confidence signal: a sweep that only saw 200
    # degrees cannot have found the whole room, whatever the polygon looks like.
    coverage = min(1.0, (len(profile) * 2.0) / 360.0)

    return {
        "ok": True,
        "points": [[round(float(x), 3), round(float(y), 3)] for x, y in polygon],
        "openings": merged_ops[:12],
        "objects": merged[:20],
        "area_sqm": round(area, 2),
        "coverage": round(coverage, 3),
        "confidence": round(min(0.75, coverage * 0.8), 3),
        "diagnostics": diagnostics,
        "note": "Automatic reconstruction from segmented floor boundary and recorded "
                "camera poses. Scale depends on the camera height supplied; correct it "
                "against one measured wall.",
    }


@spaces.GPU(duration=60)
def detect(image_data_url, fov_deg=66.0):
    """One frame in, object suggestions out. Unchanged contract."""
    try:
        img = decode(image_data_url)
    except Exception as exc:
        return {"objects": [], "depth_available": False, "note": "bad image: %s" % exc}

    w, h = img.size
    results = detector()(img)

    depth_map = None
    dp = depther()
    if dp:
        try:
            depth_map = np.array(dp(img)["depth"], dtype=np.float32)
        except Exception:
            depth_map = None

    objects = []
    half = math.tan(math.radians(fov_deg) / 2.0)
    for r in results:
        if r["score"] < MIN_SCORE:
            continue
        mapped = COCO_OBJECTS.get(r["label"])
        if not mapped:
            continue
        box = r["box"]
        cx = (box["xmin"] + box["xmax"]) / 2.0
        nx = (cx / w) * 2.0 - 1.0
        rel_depth = None
        if depth_map is not None:
            y0 = int(np.clip(box["ymax"] - 4, 0, depth_map.shape[0] - 1))
            x0 = int(np.clip(cx, 0, depth_map.shape[1] - 1))
            patch = depth_map[max(0, y0 - 3):y0 + 4, max(0, x0 - 3):x0 + 4]
            if patch.size:
                rel_depth = float(np.median(patch))
        objects.append({
            "type": mapped,
            "label": r["label"],
            "confidence": round(float(r["score"]), 3),
            "bearing_deg": round(math.degrees(math.atan(nx * half)), 2),
            "ground_v": round(float(box["ymax"]) / h, 4),
            "relative_depth": rel_depth,
            "box": {k: round(float(v), 1) for k, v in box.items()},
        })

    objects.sort(key=lambda o: -o["confidence"])
    return {
        "objects": objects[:24],
        "depth_available": depth_map is not None,
        "image_size": [w, h],
    }


# --------------------------------------------------------------------------
# LAYOUT — the panorama path, and the one the app now uses first.
#
# HorizonNet (Sun et al., CVPR 2019; MIT licence) reads a 360° panorama taken
# from one standing point and predicts, for every column, where the ceiling
# meets the wall, where the floor meets the wall, and how likely that column is
# to be a corner. It is trained here on the Zillow Indoor Dataset — 20,077
# panoramas of real, furnished homes — which is the closest public match to the
# rooms this app is for.
#
# Two reasons it beats the segmentation route above:
#   * It is trained end to end on the exact question — "where are the walls of
#     this room" — rather than inferring walls from where the floor stops.
#   * It derives the corners from the CEILING line and infers the floor from
#     it, so furniture against a wall does not pull the wall inwards.
#
# The app stitches the sweep into the panorama itself, from the recorded camera
# angles, so the panorama arrives gravity-aligned. HorizonNet normally needs a
# vanishing-point pass for that; here it is free.
#
# Code is fetched from the upstream repository pinned to one commit, so the
# model the app was tested against is the model it runs. Weights come from the
# authors' own Hugging Face repository. The weights carry the licence of the
# dataset they were trained on (ZInD: non-commercial) — see README.
# --------------------------------------------------------------------------
HN_COMMIT = "43b7fdea131e306f781a57b5476dd37390040fa5"
HN_FILES = ["model.py", "misc/__init__.py", "misc/post_proc.py", "misc/utils.py"]
HN_DIR = "/tmp/horizonnet"
HN_REPO = "sunset1995/HorizonNet"
# Four checkpoints of the same network, each trained on a different collection
# of rooms: real furnished homes (ZInD, Matterport3D), a large synthetic set
# (Structured3D) and a small hand-labelled one (PanoContext + Stanford2D3D).
# Each makes different mistakes; voting per column keeps what they agree on.
# ZInD comes first because it is the closest match and must load.
HN_WEIGHTS = [
    "resnet50_rnn__zind.pth",
    "resnet50_rnn__mp3d.pth",
    "resnet50_rnn__st3d.pth",
    "resnet50_rnn__panos2d3d.pth",
]

_hn = None


def _fetch_horizonnet():
    import os
    import sys
    import urllib.request
    for rel in HN_FILES:
        dest = os.path.join(HN_DIR, rel)
        if os.path.exists(dest):
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        url = "https://raw.githubusercontent.com/sunset1995/HorizonNet/%s/%s" % (HN_COMMIT, rel)
        urllib.request.urlretrieve(url, dest)
    if HN_DIR not in sys.path:
        sys.path.insert(0, HN_DIR)
    _ensure_distutils()


def _ensure_distutils():
    """HorizonNet's model.py imports distutils, which Python 3.12 removed. All
    it does with it is compare two version strings, so if setuptools has not
    put its own copy back, a stand-in built on `packaging` is enough."""
    import sys
    try:
        import distutils.version                      # noqa: F401
        return
    except Exception:
        pass
    import types
    from packaging.version import Version
    pkg = types.ModuleType("distutils")
    ver = types.ModuleType("distutils.version")
    ver.LooseVersion = Version
    pkg.version = ver
    sys.modules["distutils"] = pkg
    sys.modules["distutils.version"] = ver


def _load_checkpoint(path):
    """Read a HorizonNet checkpoint. Tensors-only loading first: it cannot run
    code hidden in the file. Fall back to the full loader only if the file
    holds something the safe one refuses."""
    import torch
    try:
        return torch.load(path, map_location="cpu", weights_only=True)
    except Exception:
        return torch.load(path, map_location="cpu", weights_only=False)


def horizonnet():
    """Load every HorizonNet checkpoint once, on the CPU; the GPU function moves
    them across. Returns ([(weights_name, net), ...], post_proc)."""
    global _hn
    if _hn is not None:
        return _hn
    _fetch_horizonnet()
    import torch
    import torchvision
    from huggingface_hub import hf_hub_download

    # Building the network normally downloads ~100 MB of ImageNet weights for
    # the backbone, every one of which the checkpoint then overwrites. Skip it:
    # a faster cold start and one fewer thing that can fail.
    original = torchvision.models.resnet50
    torchvision.models.resnet50 = lambda *a, **k: original(weights=None)
    nets = []
    try:
        from model import HorizonNet
        for i, name in enumerate(HN_WEIGHTS):
            try:
                path = hf_hub_download(HN_REPO, name)
                ckpt = _load_checkpoint(path)
                net = HorizonNet(**ckpt["kwargs"])
                net.load_state_dict(ckpt["state_dict"])
                net.eval()
                nets.append((name, net))
            except Exception:
                if i == 0:
                    raise                   # the primary model is not optional
    finally:
        torchvision.models.resnet50 = original

    import misc.post_proc as post_proc
    _hn = (nets, post_proc)
    return _hn


def _find_peaks(signal, r, min_v, n=None):
    from scipy.ndimage import maximum_filter
    max_v = maximum_filter(signal, size=r, mode="wrap")
    loc = np.where(max_v == signal)[0]
    loc = loc[signal[loc] > min_v]
    if n is not None:
        order = np.argsort(-signal[loc])
        loc = loc[order[:n]]
        loc = loc[np.argsort(loc)]
    return loc, signal[loc]


def _hn_raw(net, x, device):
    """One checkpoint's answer, with test-time augmentation.

    Flip plus three rotations: the model sees the room five ways round and the
    answers are averaged, which steadies the corner signal on a stitched
    panorama whose seams it was never trained on.
    """
    import torch

    W = x.shape[3]
    variants = [("", x)]
    variants.append(("flip", torch.flip(x, dims=[3])))
    for frac in (0.25, 0.5, 0.75):
        s = int(round(frac * W))
        variants.append(("rot %d" % s, torch.roll(x, s, dims=3)))

    batch = torch.cat([v for _, v in variants], 0).to(device)
    y_bon, y_cor = net(batch)
    y_bon = y_bon.detach().cpu().numpy()
    y_cor = torch.sigmoid(y_cor).detach().cpu().numpy()

    undone_b, undone_c = [], []
    for i, (kind, _) in enumerate(variants):
        b, c = y_bon[i], y_cor[i]
        if kind == "flip":
            b, c = b[..., ::-1], c[..., ::-1]
        elif kind.startswith("rot"):
            s = int(kind.split()[1])
            b, c = np.roll(b, -s, axis=-1), np.roll(c, -s, axis=-1)
        undone_b.append(b)
        undone_c.append(c)
    return np.mean(undone_b, 0), np.mean(undone_c, 0)[0]


def _hn_infer(nets, post_proc, x, device, force_cuboid=False):
    """HorizonNet's own inference(), run across every checkpoint.

    Boundaries are combined by per-column MEDIAN, so one model misreading a
    stretch of wall is outvoted rather than averaged in; corner likelihoods are
    averaged. How far the models disagree on the floor line is returned too —
    it is the most honest confidence figure available.
    """
    from shapely.geometry import Polygon

    H, W = x.shape[2], x.shape[3]
    bons, cors = [], []
    for _, net in nets:
        b, c = _hn_raw(net, x, device)
        bons.append(b)
        cors.append(c)
    y_bon = np.median(bons, 0)
    y_cor = np.mean(cors, 0)
    floor_rows = (np.array(bons)[:, 1] / np.pi + 0.5) * H
    spread_px = float(np.median(floor_rows.max(0) - floor_rows.min(0))) if len(bons) > 1 else 0.0

    y_bon = (y_bon / np.pi + 0.5) * H - 0.5
    y_bon[0] = np.clip(y_bon[0], 1, H / 2 - 1)
    y_bon[1] = np.clip(y_bon[1], H / 2 + 1, H - 2)

    z0 = 50
    _, z1 = post_proc.np_refine_by_fix_z(*y_bon, z0)

    r = int(round(W * 0.05 / 2))
    min_v = 0 if force_cuboid else 0.05
    xs, strengths = _find_peaks(y_cor, r=r, min_v=min_v, n=4 if force_cuboid else None)
    cor, xy_cor = post_proc.gen_ww(xs, y_bon[0], z0, tol=abs(0.16 * z1 / 1.6), force_cuboid=force_cuboid)

    fell_back = False
    if not force_cuboid:
        xy2d = np.zeros((len(xy_cor), 2), np.float32)
        for i in range(len(xy_cor)):
            xy2d[i, xy_cor[i]["type"]] = xy_cor[i]["val"]
            xy2d[i, xy_cor[i - 1]["type"]] = xy_cor[i - 1]["val"]
        if len(xy2d) < 3 or not Polygon(xy2d).is_valid:
            # A self-intersecting outline is worse than a plain box: fall back
            # to the four strongest corners, and say so.
            xs, strengths = _find_peaks(y_cor, r=r, min_v=0, n=4)
            cor, xy_cor = post_proc.gen_ww(xs, y_bon[0], z0, tol=abs(0.16 * z1 / 1.6), force_cuboid=True)
            fell_back = True

    cor = np.hstack([cor, post_proc.infer_coory(cor[:, 1], z1 - z0, z0)[:, None]])
    return {
        "cor": cor, "z0": float(z0), "z1": float(z1), "W": W, "H": H,
        "strengths": [float(s) for s in strengths], "fell_back": fell_back,
        "corner_signal": y_cor, "boundary_rows": y_bon,
        "models": [name for name, _ in nets], "spread_px": spread_px,
    }


def _bearing(u):
    """Panorama column fraction -> compass bearing in radians (north at centre)."""
    return (u - 0.5) * 2.0 * math.pi


def _elevation(v):
    return (0.5 - v) * math.pi


def _pano_openings(masks, W, labels, op_type):
    """Door and window spans straight from panorama columns.

    In an equirectangular panorama a column IS a bearing, so no camera model is
    involved at all: the left and right edges of a door's mask are its two
    jambs. The client intersects those bearings with the wall it has already
    measured, exactly as it does for a tapped jamb.
    """
    mask = union(masks, labels)
    if mask is None:
        return []
    cols = mask.any(axis=0)
    if not cols.any():
        return []
    # Roll so the scan starts in a gap; a door straddling the seam stays whole.
    gaps = np.flatnonzero(~cols)
    shift = int(gaps[0]) if gaps.size else 0
    rolled = np.roll(cols, -shift)
    out, x = [], 0
    while x < W:
        if not rolled[x]:
            x += 1
            continue
        start = x
        while x < W and rolled[x]:
            x += 1
        end = x - 1
        if end - start + 1 < max(6, W * 0.012):
            continue
        a = ((start + shift) % W + 0.5) / W
        b = ((end + shift) % W + 0.5) / W
        span_cols = (np.arange(start, end + 1) + shift) % W
        cover = float(mask[:, span_cols].mean())
        out.append({
            "type": op_type,
            "bearing_from": round(math.degrees(_bearing(a)) % 360.0, 2),
            "bearing_to": round(math.degrees(_bearing(b)) % 360.0, 2),
            "confidence": round(min(0.7, 0.3 + cover * 2.0), 3),
        })
    return out


def _pano_objects(masks, W, H, camera_height):
    """Furniture from panorama segmentation, one item per connected region."""
    from scipy.ndimage import label as cc_label
    out = []
    for name, mask in masks.items():
        mapped = SEG_OBJECTS.get(name)
        if not mapped:
            continue
        lab, n = cc_label(mask)
        for k in range(1, n + 1):
            ys, xs = np.nonzero(lab == k)
            if xs.size < W * H * 0.0015:
                continue
            base = float(np.percentile(ys, 98))
            el = _elevation((base + 0.5) / H)
            if el > -0.05:
                continue                  # its base is not on the floor in view
            # A region can straddle the seam; take the circular mean column.
            ang = (xs + 0.5) / W * 2 * math.pi
            cu = (math.atan2(np.sin(ang).mean(), np.cos(ang).mean()) / (2 * math.pi)) % 1.0
            b = _bearing(cu)
            rr = camera_height / math.tan(-el)
            if rr > 15:
                continue
            out.append({
                "type": mapped, "label": name,
                "x": round(rr * math.sin(b), 3), "y": round(-rr * math.cos(b), 3),
                "confidence": round(min(0.5, 0.2 + xs.size / float(W * H) * 4), 3),
            })
    return out


# --------------------------------------------------------------------------
# SCALE — how high was the phone?
#
# The layout is exact in shape, but its size is the camera height times a
# ratio, and the camera height is a guess. Doors fix that. An internal door is
# close to the same height in every Irish and UK home (leaf 1981 mm). Its top
# edge and the floor line below it give two angles, and the ratio of their
# tangents is the door's height in units of camera height. No distance needed.
#
# Doors are found by OWLv2, an open-vocabulary detector asked for "a door", on
# ordinary photographs rendered from the panorama. SegFormer's ADE20K door
# class was tried first and missed both doors in HorizonNet's own demo room.
#
# Metric monocular depth (Depth Anything V2 Metric Indoor) was tried as a
# second ruler and rejected: on that same room its answer moved from 1.39 m to
# 2.36 m with the virtual lens alone, and its ceiling-to-floor proportion
# disagreed with HorizonNet's by half.
# --------------------------------------------------------------------------
DOOR_HEIGHT_M = 2.00     # 1981 mm leaf; a detector's box takes in a little of the head
DOOR_DETECTOR_ID = "google/owlv2-base-patch16-ensemble"

_door_det = None


def door_detector():
    global _door_det
    if _door_det is None:
        try:
            from transformers import Owlv2ForObjectDetection, Owlv2Processor
            _door_det = (Owlv2Processor.from_pretrained(DOOR_DETECTOR_ID),
                         Owlv2ForObjectDetection.from_pretrained(DOOR_DETECTOR_ID).eval())
        except Exception:
            _door_det = False
    return _door_det


def _detect_doors(views, min_score):
    """Door boxes for every view, in one batch on the GPU (about 14 s a view
    on a CPU, which would spend the whole GPU allowance on waiting)."""
    import torch
    loaded = door_detector()
    if not loaded:
        return None
    proc, model = loaded
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = model.to(device)
    per_view = []
    # Transformers 5 renamed the box post-processing; older releases only have
    # the old name. Same arguments, same scores and boxes either way.
    post = getattr(proc, "post_process_grounded_object_detection", None)
    if post is None:
        post = proc.post_process_object_detection
    # Two at a time: OWLv2 attends over 3,600 patches, and eight views in one
    # batch need 5 GB for a single attention layer.
    for i in range(0, len(views), 2):
        chunk = views[i:i + 2]
        inputs = proc(text=[["a door"]] * len(chunk), images=chunk, return_tensors="pt").to(device)
        with torch.no_grad():
            out = model(**inputs)
        sizes = torch.tensor([[v.height, v.width] for v in chunk], device=device)
        for r in post(out, threshold=min_score, target_sizes=sizes):
            per_view.append([{
                "score": float(s),
                "box": dict(zip(("xmin", "ymin", "xmax", "ymax"), [float(v) for v in b])),
            } for s, b in zip(r["scores"].tolist(), r["boxes"].tolist())])
    return per_view


def _view_rays(yaw, pitch, fov_deg, size, px=None, py=None):
    """World ray for every pixel centre of a pinhole view — or, given px/py in
    pixel-edge coordinates (0..size), for those points only. Scaled so the
    forward component is 1. Axes: east, north, up — bearing clockwise from
    north, matching the panorama."""
    f = (size / 2.0) / math.tan(math.radians(fov_deg) / 2.0)
    if px is None:
        j, i = np.meshgrid(np.arange(size) + 0.5 - size / 2.0, np.arange(size) + 0.5 - size / 2.0)
    else:
        j, i = np.asarray(px, float) - size / 2.0, np.asarray(py, float) - size / 2.0
    xn, yn = j / f, i / f
    fwd = np.array([math.cos(pitch) * math.sin(yaw), math.cos(pitch) * math.cos(yaw), math.sin(pitch)])
    right = np.array([math.cos(yaw), -math.sin(yaw), 0.0])
    up = np.array([-math.sin(pitch) * math.sin(yaw), -math.sin(pitch) * math.cos(yaw), math.cos(pitch)])
    return fwd + xn[..., None] * right - yn[..., None] * up


def _rays_to_pano(rays, W, H):
    """Fractional panorama column and row for each ray."""
    x, y, z = rays[..., 0], rays[..., 1], rays[..., 2]
    b = np.arctan2(x, y)
    e = np.arctan2(z, np.hypot(x, y))
    col = (b / (2 * math.pi) + 0.5) * W - 0.5
    row = (0.5 - e / math.pi) * H - 0.5
    return col, row


def _sample(arr, col, row):
    """Bilinear sample, wrapping across the panorama seam."""
    W, H = arr.shape[1], arr.shape[0]
    row = np.clip(row, 0, H - 1.001)
    x0 = np.floor(col).astype(int)
    y0 = np.floor(row).astype(int)
    fx = (col - x0)[..., None]
    fy = (row - y0)[..., None]
    x0 %= W
    x1 = (x0 + 1) % W
    y1 = y0 + 1
    a = arr if arr.ndim == 3 else arr[..., None]
    out = (a[y0, x0] * (1 - fx) * (1 - fy) + a[y0, x1] * fx * (1 - fy) +
           a[y1, x0] * (1 - fx) * fy + a[y1, x1] * fx * fy)
    return out if arr.ndim == 3 else out[..., 0]


def _door_reading(top_ray, bottom_ray, rows, W, H):
    """Camera height implied by one door box, or None if the box is not a
    whole standard door standing on the floor line."""
    b = math.atan2(top_ray[0], top_ray[1])
    e_top = math.atan2(top_ray[2], math.hypot(top_ray[0], top_ray[1]))
    e_bot = math.atan2(bottom_ray[2], math.hypot(bottom_ray[0], bottom_ray[1]))
    c = int(((b / (2 * math.pi) + 0.5) * W)) % W
    ceil_row, floor_row = rows[0][c], rows[1][c]
    top_row = (0.5 - e_top / math.pi) * H - 0.5
    bot_row = (0.5 - e_bot / math.pi) * H - 0.5
    e_floor = _elevation((floor_row + 0.5) / H)
    if e_top <= 0 or e_floor > -0.05:
        return None                     # top below eye level, or no floor in view
    if top_row <= ceil_row + 3:
        return None                     # runs to the ceiling: a wardrobe, not a door
    if bot_row < floor_row - H * 0.04:
        return None                     # stops short of the floor: a cupboard or window
    h = DOOR_HEIGHT_M / (1.0 + math.tan(e_top) / math.tan(-e_floor))
    return (b, h) if 0.9 < h < 2.1 else None


def _door_heights(pano, rows, W, H, views=8, fov_deg=90.0, size=640, min_score=0.15):
    """Every door in the room, each with the camera height it implies."""
    arr = np.asarray(pano, dtype=np.float32)[..., :3]
    yaws, images = [], []
    for k in range(views):
        yaw = 2 * math.pi * k / views
        col, row = _rays_to_pano(_view_rays(yaw, 0.0, fov_deg, size), W, H)
        yaws.append(yaw)
        images.append(Image.fromarray(np.clip(_sample(arr, col, row), 0, 255).astype(np.uint8)))
    detections = _detect_doors(images, min_score)
    if not detections:
        return []
    found = []
    for yaw, dets in zip(yaws, detections):
        for d in dets:
            box = d["box"]               # pixel-edge coordinates, 0..size
            x0, y0, x1, y1 = box["xmin"], box["ymin"], box["xmax"], box["ymax"]
            # A door cut off by the edge of this view is whole in the next one.
            if y0 <= 2 or x0 <= 2 or x1 >= size - 2:
                continue
            if (y1 - y0) < 1.4 * (x1 - x0):
                continue                # doors are tall; this is something else
            # Seen at an angle, a door's head slopes, so the box top touches it
            # at the jamb nearer the camera only. Read both jambs: at the other
            # one the box top sits above the real head and under-reads, so the
            # larger reading is the true one.
            readings = []
            for jx in (x0, x1):
                ends = _view_rays(yaw, 0.0, fov_deg, size, px=[jx, jx], py=[y0, y1])
                r = _door_reading(ends[0], ends[1], rows, W, H)
                if r:
                    readings.append(r)
            if readings:
                # Group by the door's middle, not the jamb that won, or one door
                # seen from two views counts as two doors agreeing.
                mid = _view_rays(yaw, 0.0, fov_deg, size, px=[(x0 + x1) / 2.0], py=[size / 2.0])[0]
                h = max(t[1] for t in readings)
                found.append((math.atan2(mid[0], mid[1]), h, float(d["score"])))
    # Views overlap, so one door is usually seen twice. Group by bearing.
    found.sort(key=lambda t: t[0])
    groups = []
    for b, h, s in found:
        if groups and abs(math.degrees(b - groups[-1][-1][0])) < 10:
            groups[-1].append((b, h, s))
        else:
            groups.append([(b, h, s)])
    if len(groups) > 1 and abs(math.degrees(groups[0][0][0] + 2 * math.pi - groups[-1][-1][0])) < 10:
        groups[0] = groups.pop() + groups[0]          # one door across the seam
    out = []
    for g in groups:
        bs = np.array([t[0] for t in g])
        out.append({
            "bearing_deg": round(math.degrees(math.atan2(np.sin(bs).mean(), np.cos(bs).mean())) % 360, 1),
            "camera_height_m": round(float(np.median([t[1] for t in g])), 3),
            "score": round(max(t[2] for t in g), 3),
        })
    return out


def _scale_estimate(pano, rows, W, H):
    """The camera height the doors imply, and whether they agree on it."""
    doors = _door_heights(pano, rows, W, H)
    if not doors:
        return None
    hs = [d["camera_height_m"] for d in doors]
    value = float(np.median(hs))
    # One door could be a tall cupboard. Two that agree are hard to argue with —
    # if they are really two: the leaves of a French door sit side by side and
    # share one frame, so the readings that agree must be 30° or more apart.
    close = [d for d in doors if abs(d["camera_height_m"] - value) / value < 0.03]
    apart = any(abs((a["bearing_deg"] - b["bearing_deg"] + 180) % 360 - 180) >= 30
                for a in close for b in close)
    agreed = len(close) >= 2 and apart
    return {"camera_height_m": round(value, 3), "agreed": bool(agreed),
            "source": "doors", "doors": doors}


@spaces.GPU(duration=120)
def layout(pano_data_url, camera_height=1.45, force_cuboid=False):
    """A 360° panorama from one standing point -> a finished room."""
    import torch

    try:
        img = decode(pano_data_url)
    except Exception as exc:
        return {"ok": False, "error": "Could not read the panorama: %s" % exc}
    if img.size != (1024, 512):
        img = img.resize((1024, 512), Image.BICUBIC)
    camera_height = float(camera_height or 1.45)

    try:
        nets, post_proc = horizonnet()
    except Exception as exc:
        return {"ok": False, "error": "The layout model could not be loaded: %s" % exc}

    device = "cuda" if torch.cuda.is_available() else "cpu"
    nets = [(name, net.to(device)) for name, net in nets]
    arr = np.asarray(img, dtype=np.float32)[..., :3].transpose(2, 0, 1) / 255.0
    x = torch.from_numpy(arr[None].copy())

    with torch.no_grad():
        res = _hn_infer(nets, post_proc, x, device, force_cuboid=bool(force_cuboid))

    cor, z0, z1 = res["cor"], res["z0"], res["z1"]
    W, H = res["W"], res["H"]

    # Each corner column carries a ceiling row and a floor row. The floor row
    # with the camera height gives metres directly: the same ray cast the
    # browser uses, with the angles read off the panorama instead of a sensor.
    # HorizonNet's rows are pixel rows offset by half a pixel, so (row + 0.5)/H
    # is the exact inverse of its own boundary mapping.
    points = []
    for c in cor:
        u = (c[0] + 0.5) / W
        v_floor = (c[2] + 0.5) / H
        b = _bearing(u)
        e = _elevation(v_floor)
        if e >= -0.01:
            return {"ok": False, "error": "A corner came back above the horizon; the panorama "
                    "probably has a gap where the floor should be."}
        r = camera_height / math.tan(-e)
        points.append([round(r * math.sin(b), 3), round(-r * math.cos(b), 3)])

    if len(points) < 3:
        return {"ok": False, "error": "Fewer than three corners were found."}

    # z0 is the ceiling's distance above the camera and |z1| the floor's
    # distance below it, in the model's own unit. Their ratio is scale-free.
    ceiling_height = camera_height * (z0 + abs(z1)) / abs(z1) if z1 else None

    area = 0.0
    for i in range(len(points)):
        x1, y1 = points[i]
        x2, y2 = points[(i + 1) % len(points)]
        area += x1 * y2 - x2 * y1
    area = abs(area) / 2.0

    # Doors, windows and furniture from the same panorama.
    openings, objects, masks = [], [], None
    try:
        masks = masks_by_label(segmenter()(img))
        openings = (_pano_openings(masks, W, DOOR_LABELS, "door") +
                    _pano_openings(masks, W, WINDOW_LABELS, "window"))
        objects = _pano_objects(masks, W, H, camera_height)
    except Exception:
        pass                                # the outline stands on its own

    scale = None
    try:
        scale = _scale_estimate(img, res["boundary_rows"], W, H)
    except Exception:
        pass
    if scale and ceiling_height:
        # A suggestion that puts the ceiling somewhere no room has one is wrong.
        implied = ceiling_height * scale["camera_height_m"] / camera_height
        scale["ceiling_height_m"] = round(implied, 2)
        if not 2.1 <= implied <= 4.2:
            scale["agreed"] = False

    strengths = res["strengths"]
    corner_conf = float(np.mean(strengths)) if strengths else 0.0
    # Models that agree to within a few pixels on the floor line earn trust;
    # wide disagreement means the room was hard to read, whatever the corners say.
    spread = res["spread_px"]
    agreement = 1.0 if len(res["models"]) < 2 else max(0.0, min(1.0, 1.0 - (spread - 2.0) / 14.0))
    return {
        "ok": True,
        "method": "horizonnet",
        "points": points,
        "openings": openings[:12],
        "objects": objects[:20],
        "area_sqm": round(area, 2),
        "ceiling_height_m": round(ceiling_height, 2) if ceiling_height else None,
        "confidence": round(min(0.85, (0.35 + corner_conf * 0.5) * (0.6 + 0.4 * agreement)), 3),
        "coverage": 1.0,
        "scale": scale,
        "diagnostics": {
            "corners": len(points),
            "corner_strengths": [round(s, 3) for s in strengths],
            "fell_back_to_box": res["fell_back"],
            "z0": round(z0, 2), "z1": round(z1, 2),
            "models": res["models"],
            "model_spread_px": round(spread, 2),
            "model_agreement": round(agreement, 3),
            "code_commit": HN_COMMIT[:12],
        },
        "note": "Layout by %d HorizonNet models voting on a panorama stitched from the "
                "recorded camera angles. Scale follows the camera height supplied unless "
                "the client applies the suggested one." % len(res["models"]),
    }


def video_pano(frames_json):
    """Frames from an ordinary video (no sensor data) -> a 360 panorama.

    CPU only: the camera angles and lens come from matching the frames to each
    other (video_pano.py). The panorama then goes to `layout` like any other."""
    import video_pano as vp

    try:
        items = json.loads(frames_json or "[]")
    except Exception as exc:
        return {"ok": False, "error": "The frames could not be read: %s" % exc}
    if not isinstance(items, list):
        return {"ok": False, "error": "Expected a list of frames."}
    frames = []
    for it in items[:120]:
        url = it.get("image") if isinstance(it, dict) else it
        try:
            frames.append(np.asarray(decode(url).convert("RGB")))
        except Exception:
            continue
    if len(frames) < 6:
        return {"ok": False, "error": "Fewer than six frames could be read from the video."}
    sizes = {f.shape[:2] for f in frames}
    if len(sizes) > 1:
        frames = [f for f in frames if f.shape[:2] == frames[0].shape[:2]]

    try:
        res = vp.stitch_video_frames(frames)
    except Exception as exc:
        return {"ok": False, "error": "Stitching failed: %s" % exc}
    img = res.pop("image", None)
    if img is not None:
        buf = io.BytesIO()
        Image.fromarray(img).save(buf, format="JPEG", quality=88)
        res["panorama"] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    return res


with gr.Blocks(title="Room Scanner — reconstruction") as demo:
    gr.Markdown(
        "## Room Scanner\n"
        "**reconstruct** — posed frames from a sweep become a finished room, "
        "automatically. **detect** — one frame becomes object suggestions.\n\n"
        "The camera pose arrives with every frame, so no structure-from-motion "
        "is needed: segmentation finds the wall-floor line and trigonometry "
        "does the measuring."
    )
    with gr.Tab("Layout"):
        pano_in = gr.Textbox(label="Panorama data URL (equirectangular, 2:1)", lines=3)
        with gr.Row():
            hl_in = gr.Number(label="Camera height (m)", value=1.45)
            cub_in = gr.Checkbox(label="Force a plain four-wall box", value=False)
        layout_out = gr.JSON(label="Room")
        gr.Button("Build layout", variant="primary").click(
            layout, inputs=[pano_in, hl_in, cub_in],
            outputs=layout_out, api_name="layout",
        )
    with gr.Tab("Video"):
        vframes_in = gr.Textbox(
            label='Frames JSON from a video, in time order — ["data:image/jpeg;base64,...", ...]',
            lines=4,
        )
        vpano_out = gr.JSON(label="Panorama")
        gr.Button("Stitch", variant="primary").click(
            video_pano, inputs=[vframes_in], outputs=vpano_out, api_name="video_pano",
        )
    with gr.Tab("Reconstruct"):
        frames_in = gr.Textbox(
            label='Frames JSON — [{"image": "data:image/jpeg;base64,...", '
                  '"alpha": 0, "beta": 90, "gamma": 0, "screenAngle": 0}]',
            lines=4,
        )
        with gr.Row():
            h_in = gr.Number(label="Camera height (m)", value=1.45)
            fov_in = gr.Number(label="Horizontal FOV (deg)", value=66.0)
        room_out = gr.JSON(label="Room")
        gr.Button("Reconstruct", variant="primary").click(
            reconstruct, inputs=[frames_in, h_in, fov_in],
            outputs=room_out, api_name="reconstruct",
        )
    with gr.Tab("Detect"):
        img_in = gr.Textbox(label="Image data URL", lines=3)
        fov2 = gr.Number(label="Horizontal FOV (deg)", value=66.0)
        det_out = gr.JSON(label="Detections")
        gr.Button("Detect").click(
            detect, inputs=[img_in, fov2], outputs=det_out, api_name="detect",
        )

def _preload():
    """Download and load every model at start-up rather than in the first
    request: on ZeroGPU that request's GPU allowance would otherwise be spent
    downloading about 2 GB of weights."""
    for load in (horizonnet, segmenter, door_detector):
        try:
            load()
        except Exception as exc:                      # pragma: no cover
            print("Preload of %s failed: %s" % (load.__name__, exc))


if __name__ == "__main__":
    _preload()
    demo.queue(max_size=4).launch()
