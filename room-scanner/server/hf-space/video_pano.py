"""Ordinary phone video -> 360 degree panorama, with no sensor data at all.

The sweep path in the app gets each frame's angle from the phone's motion
sensors. A video file carries none, so here the angles come from the pictures:

  1. SIFT features in every frame (contrast-boosted, because painted walls
     are plain and the few features they have are faint).
  2. Neighbouring frames matched; a homography with RANSAC keeps the matches
     that agree with a camera turning on the spot.
  3. Frames that end up looking the same way again (the end of a full turn
     against the start) are matched too: that closes the loop.
  4. One bundle adjustment solves every frame's rotation and the lens focal
     length together, by making matched rays point the same way in the room.
     A weak steady-turn prior carries the solve across a stretch of blank wall
     where no frame pair matched.
  5. "Up" is found from the turn itself: turning round on the spot sweeps every
     frame's sideways axis through the horizontal plane, so the normal of that
     plane is vertical even when the phone was tilted down the whole time.
  6. Every panorama pixel is looked up in the frames that saw it, weighted
     towards each frame's centre.

The panorama it returns is the same 1024 x 512 equirectangular image the
sensor path produces, so the layout endpoint reads it unchanged. Nothing here
needs a GPU.
"""

import math

import numpy as np

try:
    import cv2
except Exception:  # pragma: no cover - reported to the caller instead
    cv2 = None


PANO_W, PANO_H = 1024, 512
MAX_SIDE = 640            # frames are worked on at this size at most
MIN_INLIERS = 14          # a pair with fewer agreeing matches is not trusted
PTS_PER_PAIR = 60         # matches per pair kept for the bundle adjustment


# --------------------------------------------------------------------------
# Small rotation helpers (Rodrigues), so nothing else needs importing.

def _rotvec_to_mat(v):
    v = np.asarray(v, dtype=np.float64)
    th = np.linalg.norm(v)
    if th < 1e-12:
        return np.eye(3)
    k = v / th
    K = np.array([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(th) * K + (1 - math.cos(th)) * K @ K


def _mats_from_rotvecs(V):
    """(N,3) rotation vectors -> (N,3,3) matrices, vectorised."""
    th = np.linalg.norm(V, axis=1)
    safe = np.where(th < 1e-12, 1.0, th)
    k = V / safe[:, None]
    K = np.zeros((len(V), 3, 3))
    K[:, 0, 1], K[:, 0, 2] = -k[:, 2], k[:, 1]
    K[:, 1, 0], K[:, 1, 2] = k[:, 2], -k[:, 0]
    K[:, 2, 0], K[:, 2, 1] = -k[:, 1], k[:, 0]
    s = np.sin(th)[:, None, None]
    c = (1 - np.cos(th))[:, None, None]
    R = np.eye(3)[None] + s * K + c * (K @ K)
    R[th < 1e-12] = np.eye(3)
    return R


def _mat_to_rotvec(R):
    R = np.asarray(R, dtype=np.float64)
    cos = max(-1.0, min(1.0, (np.trace(R) - 1) / 2))
    th = math.acos(cos)
    if th < 1e-9:
        return np.zeros(3)
    if th > math.pi - 1e-6:
        # Near 180 degrees: take the axis from the symmetric part.
        w, V = np.linalg.eigh((R + R.T) / 2)
        axis = V[:, np.argmax(w)]
        return axis * th
    axis = np.array([R[2, 1] - R[1, 2], R[0, 2] - R[2, 0], R[1, 0] - R[0, 1]]) / (2 * math.sin(th))
    return axis * th


def _angle_between(R1, R2):
    return np.linalg.norm(_mat_to_rotvec(R1.T @ R2))


def _kabsch(a, b):
    """Rotation R minimising |b - R a| for unit rays a, b of shape (N,3)."""
    H = a.T @ b
    U, _, Vt = np.linalg.svd(H)
    d = np.sign(np.linalg.det(Vt.T @ U.T))
    D = np.diag([1.0, 1.0, d])
    return Vt.T @ D @ U.T


# --------------------------------------------------------------------------
# Features and matching

def _prepare(frames_rgb):
    """Resize to a common working size; returns uint8 RGB arrays."""
    out = []
    h0, w0 = frames_rgb[0].shape[:2]
    s = min(1.0, MAX_SIDE / float(max(h0, w0)))
    size = (int(round(w0 * s)), int(round(h0 * s)))
    for f in frames_rgb:
        if f.shape[1::-1] != size:
            f = cv2.resize(f, size, interpolation=cv2.INTER_AREA)
        out.append(np.ascontiguousarray(f[..., :3]))
    return out


def _features(frames):
    sift = cv2.SIFT_create(nfeatures=1500, contrastThreshold=0.02)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    feats = []
    for f in frames:
        g = clahe.apply(cv2.cvtColor(f, cv2.COLOR_RGB2GRAY))
        kps, des = sift.detectAndCompute(g, None)
        pts = np.float32([k.pt for k in kps]) if kps else np.zeros((0, 2), np.float32)
        feats.append((pts, des))
    return feats


_MATCHER = None


def _match(fa, fb, ratio=0.75):
    """Matches that agree with a pure turn between two frames, or None."""
    global _MATCHER
    pa_all, da = fa
    pb_all, db = fb
    if da is None or db is None or len(da) < 8 or len(db) < 8:
        return None
    if _MATCHER is None:
        _MATCHER = cv2.BFMatcher(cv2.NORM_L2)
    knn = _MATCHER.knnMatch(da, db, k=2)
    good = [p[0] for p in knn if len(p) == 2 and p[0].distance < ratio * p[1].distance]
    if len(good) < MIN_INLIERS:
        return None
    pa = np.float32([pa_all[m.queryIdx] for m in good])
    pb = np.float32([pb_all[m.trainIdx] for m in good])
    H, mask = cv2.findHomography(pa, pb, cv2.RANSAC, 3.0)
    if H is None or mask is None:
        return None
    keep = mask.ravel().astype(bool)
    if keep.sum() < MIN_INLIERS:
        return None
    pa, pb = pa[keep], pb[keep]
    # A homography this far from a rotation is a bad match (e.g. a repeating
    # pattern locked onto the wrong copy).
    if abs(np.linalg.det(H[:2, :2])) < 0.3 or abs(np.linalg.det(H[:2, :2])) > 3.0:
        return None
    return pa, pb


def _rays(pts, f, cx, cy):
    r = np.stack([(pts[:, 0] - cx) / f, (pts[:, 1] - cy) / f, np.ones(len(pts))], axis=1)
    return r / np.linalg.norm(r, axis=1, keepdims=True)


# --------------------------------------------------------------------------
# Chaining, focal search, loop closure, bundle adjustment

def _chain(pairs, n, f, cx, cy):
    """Camera-to-room rotations from neighbour pairs; gaps get the local average turn."""
    rel = [None] * (n - 1)
    for (a, b), (pa, pb) in pairs.items():
        if b == a + 1:
            R = _kabsch(_rays(pa, f, cx, cy), _rays(pb, f, cx, cy))   # ray_b = R ray_a
            rel[a] = R
    known = [i for i, r in enumerate(rel) if r is not None]
    if not known:
        return None
    for i in range(n - 1):
        if rel[i] is None:
            near = sorted(known, key=lambda k: abs(k - i))[:4]
            v = np.mean([_mat_to_rotvec(rel[k]) for k in near], axis=0)
            rel[i] = _rotvec_to_mat(v)
    C = [np.eye(3)]
    for i in range(n - 1):
        C.append(C[-1] @ rel[i].T)
    return np.array(C)


def _pair_residual(C, pairs, f, cx, cy):
    errs = []
    for (a, b), (pa, pb) in pairs.items():
        wa = _rays(pa, f, cx, cy) @ C[a].T
        wb = _rays(pb, f, cx, cy) @ C[b].T
        errs.append(np.linalg.norm(wa - wb, axis=1))
    return float(np.median(np.concatenate(errs))) if errs else 1.0


def _find_loop_pairs(C, feats, pairs, n, max_tries=40):
    """Match frames far apart in time that the chain says face the same way."""
    axes = C[:, :, 2]
    cand = []
    for a in range(n):
        for b in range(a + 6, n):
            if (a, b) in pairs:
                continue
            ang = math.degrees(math.acos(max(-1.0, min(1.0, float(axes[a] @ axes[b])))))
            if ang < 35:
                cand.append((ang, a, b))
    cand.sort()
    # Spread the tries over the sweep rather than spending them all on one spot.
    used, found = set(), 0
    for ang, a, b in cand:
        if found >= max_tries:
            break
        key = (a // 3, b // 3)
        if key in used:
            continue
        used.add(key)
        m = _match(feats[a], feats[b])
        found += 1
        if m is not None:
            pairs[(a, b)] = m
    return pairs


def _bundle_adjust(C0, pairs, f0, cx, cy, n, smooth_weight=0.15):
    from scipy.optimize import least_squares
    from scipy.sparse import lil_matrix

    rng = np.random.default_rng(0)
    ia, ib, PA, PB = [], [], [], []
    for (a, b), (pa, pb) in pairs.items():
        k = len(pa)
        sel = rng.choice(k, size=min(k, PTS_PER_PAIR), replace=False)
        ia.append(np.full(len(sel), a))
        ib.append(np.full(len(sel), b))
        PA.append(pa[sel])
        PB.append(pb[sel])
    ia, ib = np.concatenate(ia), np.concatenate(ib)
    PA, PB = np.concatenate(PA).astype(np.float64), np.concatenate(PB).astype(np.float64)
    m = len(ia)

    v0 = np.array([_mat_to_rotvec(c) for c in C0[1:]]).ravel()
    x0 = np.concatenate([[math.log(f0)], v0])

    def unpack(x):
        f = math.exp(x[0])
        V = np.vstack([np.zeros(3), x[1:].reshape(n - 1, 3)])
        return f, _mats_from_rotvecs(V)

    def residuals(x):
        f, C = unpack(x)
        ra = _rays(PA, f, cx, cy)
        rb = _rays(PB, f, cx, cy)
        wa = np.einsum('nij,nj->ni', C[ia], ra)
        wb = np.einsum('nij,nj->ni', C[ib], rb)
        r = (wa - wb).ravel()
        if n >= 3:
            # Steady-turn prior: each step's turn close to the one before it.
            rel = np.einsum('nji,njk->nik', C[:-1], C[1:])      # C_i^T C_{i+1}
            d = rel[1:] - rel[:-1]
            r = np.concatenate([r, smooth_weight * d.reshape(len(d), -1)[:, [1, 2, 5]].ravel()])
        return r

    # Sparsity: a ray residual touches f and its two cameras; a prior term its three.
    n_par = 1 + 3 * (n - 1)
    n_smooth = 3 * max(0, n - 2)
    S = lil_matrix((3 * m + n_smooth, n_par), dtype=np.uint8)
    S[:, 0] = 1
    rows = np.arange(m)
    for cams in (ia, ib):
        for k in range(3):
            ok = cams > 0
            for c in range(3):
                S[3 * rows[ok] + k, 1 + 3 * (cams[ok] - 1) + c] = 1
    for i in range(n - 2):
        for cam in (i, i + 1, i + 2):
            if cam == 0:
                continue
            for k in range(3):
                for c in range(3):
                    S[3 * m + 3 * i + k, 1 + 3 * (cam - 1) + c] = 1

    res = least_squares(residuals, x0, jac_sparsity=S, method='trf', loss='soft_l1',
                        f_scale=0.004, max_nfev=80, x_scale='jac')
    f, C = unpack(res.x)
    return f, C


def _level(C):
    """Room 'down' from the turn: the normal of the plane the frames' x-axes sweep."""
    X = C[:, :, 0]
    Y = C[:, :, 1]
    _, s, Vt = np.linalg.svd(X - 0.0)
    normal = Vt[2]
    planar = s[1] > 0.35 * s[0] and s[2] < 0.25 * s[1]
    if planar:
        down = normal
    else:
        # Not enough of a turn to tell; assume the phone was held level.
        down = Y.mean(axis=0)
    down /= np.linalg.norm(down)
    if float((Y @ down).mean()) < 0:
        down = -down
    return down, planar


# --------------------------------------------------------------------------
# Rendering

def _render(frames, C, f, cx, cy, down, W=PANO_W, H=PANO_H):
    h, w = frames[0].shape[:2]
    fwd = C[0][:, 2] - (C[0][:, 2] @ down) * down
    fwd /= np.linalg.norm(fwd)
    right = np.cross(down, fwd)

    u = (np.arange(W) + 0.5) / W
    v = (np.arange(H) + 0.5) / H
    b = (u - 0.5) * 2 * math.pi                  # bearing, increasing to the right
    e = (0.5 - v) * math.pi                      # elevation, up positive
    B, E = np.meshgrid(b, e)
    ce = np.cos(E)
    D = ((ce * np.sin(B))[..., None] * right + (ce * np.cos(B))[..., None] * fwd
         - np.sin(E)[..., None] * down).astype(np.float32)          # (H,W,3)
    acc = np.zeros((H, W, 3), np.float32)
    wsum = np.zeros((H, W), np.float32)
    # Rays round each frame's border, to find which panorama columns it can reach.
    t = np.linspace(0, 1, 24, endpoint=False)
    bx = np.concatenate([t * w, np.full_like(t, w), (1 - t) * w, np.zeros_like(t)])
    by = np.concatenate([np.zeros_like(t), t * h, np.full_like(t, h), (1 - t) * h])
    border = np.stack([(bx - cx) / f, (by - cy) / f, np.ones_like(bx)], 1)
    for img, Ci in zip(frames, C):
        # Skip the columns a frame cannot see: most of the work otherwise.
        # A frame that holds the point straight up or down sees every column.
        c0, c1 = 0, W
        pole = False
        for p in (down, -down):
            q = Ci.T @ p
            if q[2] > 0 and abs(f * q[0] / q[2]) < w / 2 and abs(f * q[1] / q[2]) < h / 2:
                pole = True
        if not pole:
            rw = border @ Ci.T
            bb = np.arctan2(rw @ right, rw @ fwd)
            ax = Ci[:, 2]
            mid = math.atan2(float(ax @ right), float(ax @ fwd))
            dev = (bb - mid + math.pi) % (2 * math.pi) - math.pi
            lo, hi = mid + dev.min() - 0.02, mid + dev.max() + 0.02
            if hi - lo < math.pi:
                ucols = ((b - lo) % (2 * math.pi)) <= (hi - lo)
                keep = np.nonzero(ucols)[0]
                if not len(keep):
                    continue
                if keep.max() - keep.min() + 1 == len(keep):
                    c0, c1 = keep.min(), keep.max() + 1
                # else it straddles the seam; do the whole width
        sub = D[:, c0:c1]
        dc = sub @ Ci.astype(np.float32)          # room -> camera: C^T d, row form
        z = dc[..., 2]
        front = z > 0.05
        zs = np.where(front, z, 1.0)
        mx = (f * dc[..., 0] / zs + cx).astype(np.float32)
        my = (f * dc[..., 1] / zs + cy).astype(np.float32)
        nx = np.abs(mx - cx) / (w / 2.0)
        ny = np.abs(my - cy) / (h / 2.0)
        inside = front & (nx < 0.995) & (ny < 0.995)
        if not inside.any():
            continue
        wt = np.where(inside, ((1 - nx) * (1 - ny)) ** 3, 0.0).astype(np.float32)
        sample = cv2.remap(img, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        acc[:, c0:c1] += sample.astype(np.float32) * wt[..., None]
        wsum[:, c0:c1] += wt
    seen = wsum > 1e-9
    out = np.full((H, W, 3), 128, np.uint8)
    out[seen] = np.clip(acc[seen] / wsum[seen][:, None], 0, 255).astype(np.uint8)
    return out, seen


def _band(seen, elevation_deg):
    H = seen.shape[0]
    row = int(round((0.5 - math.radians(elevation_deg) / math.pi) * H))
    row = max(0, min(H - 1, row))
    return float(seen[row].mean())


# --------------------------------------------------------------------------

def stitch_video_frames(frames_rgb, fov_hint_deg=None):
    """frames_rgb: list of HxWx3 uint8 arrays in time order (one turn on the spot).

    Returns a dict: ok, image (H x W x 3 uint8), coverage, floor_band,
    ceiling_band, fov_deg, turned_deg, loop_closed, level_from_turn, frames, used,
    error (when ok is False).
    """
    if cv2 is None:
        return {"ok": False, "error": "OpenCV is not installed on the Space."}
    if len(frames_rgb) < 6:
        return {"ok": False, "error": "Too few frames came through from the video (need at least 6)."}

    frames = _prepare(frames_rgb)
    n = len(frames)
    h, w = frames[0].shape[:2]
    cx, cy = (w - 1) / 2.0, (h - 1) / 2.0
    feats = _features(frames)

    pairs = {}
    for a in range(n):
        for step in (1, 2, 3):
            b = a + step
            if b < n:
                m = _match(feats[a], feats[b])
                if m is not None:
                    pairs[(a, b)] = m
    linked = sum(1 for a in range(n - 1) if (a, a + 1) in pairs or (a, a + 2) in pairs)
    if linked < max(4, 0.5 * (n - 1)):
        return {"ok": False, "error": "The frames could not be matched to each other - the video "
                "probably moves too fast, or the walls are completely blank. Turn more slowly.",
                "frames": n, "used": linked}

    # Focal length: the value at which matched rays agree best. Searched on the
    # neighbour pairs first, then on the loop once it is found.
    span = max(w, h)
    if fov_hint_deg:
        guesses = [w / 2.0 / math.tan(math.radians(fov_hint_deg) / 2.0)]
    else:
        guesses = []
    grid = list(np.geomspace(0.35 * span, 2.2 * span, 28)) + guesses
    best = None
    for fg in grid:
        C = _chain(pairs, n, fg, cx, cy)
        if C is None:
            continue
        err = _pair_residual(C, pairs, fg, cx, cy)
        if best is None or err < best[0]:
            best = (err, fg, C)
    if best is None:
        return {"ok": False, "error": "No frame pair matched well enough to start from."}
    _, f, C = best

    n_before = len(pairs)
    pairs = _find_loop_pairs(C, feats, pairs, n)
    loop_pairs = len(pairs) - n_before

    try:
        f, C = _bundle_adjust(C, pairs, f, cx, cy, n)
    except Exception as exc:                       # pragma: no cover
        return {"ok": False, "error": "The camera solve failed: %s" % exc}

    # A second look for loop pairs now the rotations are better, then refine.
    n_before = len(pairs)
    pairs = _find_loop_pairs(C, feats, pairs, n, max_tries=30)
    if len(pairs) > n_before:
        loop_pairs += len(pairs) - n_before
        f, C = _bundle_adjust(C, pairs, f, cx, cy, n)

    down, planar = _level(C)

    # How far round did the video go? Bearings of each frame's view axis.
    fwd0 = C[0][:, 2] - (C[0][:, 2] @ down) * down
    fwd0 /= np.linalg.norm(fwd0)
    right0 = np.cross(down, fwd0)
    bearings = [math.atan2(float(c[:, 2] @ right0), float(c[:, 2] @ fwd0)) for c in C]
    turned = float(np.sum(np.abs(np.diff(np.unwrap(bearings)))))

    img, seen = _render(frames, C, f, cx, cy, down)
    residual = _pair_residual(C, pairs, f, cx, cy)
    return {
        "ok": True,
        "image": img,
        "coverage": round(float(seen[PANO_H // 2].mean()), 3),
        "floor_band": round(_band(seen, -28.0), 3),
        "ceiling_band": round(_band(seen, 20.0), 3),
        "fov_deg": round(math.degrees(2 * math.atan(w / 2.0 / f)), 1),
        "turned_deg": round(math.degrees(turned)),
        "loop_closed": loop_pairs > 0,
        "level_from_turn": bool(planar),
        "frames": n,
        "pairs": len(pairs),
        "residual_deg": round(math.degrees(residual), 3),
    }
