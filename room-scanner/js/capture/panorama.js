/* ---------------------------------------------------------------------------
   Sweep -> 360° panorama, from the sensor angles alone.

   A room-layout model (HorizonNet) wants one equirectangular panorama taken
   from a single standing point. A sweep is exactly that, cut into frames. The
   usual way to stitch frames is to match features between them — which is
   structure-from-motion again, and fails on the same plain walls.

   We do not need to. Every frame was stored with the phone's orientation at the
   instant it was taken, so for any direction in the room we already know which
   frames saw it and where in each frame it landed. Stitching becomes pure
   projection: for each panorama pixel, cast the ray, find the frames it falls
   inside, and blend them with weights that fade towards each frame's edge.

   Conventions, shared with the Space so corners come back to the right place:
     column x  ->  bearing  b = (x/W - 0.5) * 360°   (north at the centre column)
     row    y  ->  elevation  e = (0.5 - y/H) * 180°  (horizon on the middle row)
   The panorama is gravity-aligned by construction — vertical lines are vertical
   — which is the alignment HorizonNet otherwise needs a vanishing-point pass for.
   --------------------------------------------------------------------------- */
window.RS = window.RS || {};

RS.Panorama = (function () {
  'use strict';

  var O = RS.Orientation;

  /* World->screen-camera rotation for a frame: the transpose of (R · Rs). */
  function worldToCamera(orient) {
    var R = orient.matrix;
    var t = (orient.screenAngle || 0) * Math.PI / 180;
    var c = Math.cos(t), s = Math.sin(t);
    /* Rs rotates about z; (R·Rs)^T = Rs^T · R^T. */
    var Rt = [
      [R[0][0], R[1][0], R[2][0]],
      [R[0][1], R[1][1], R[2][1]],
      [R[0][2], R[1][2], R[2][2]]
    ];
    return [
      [ c * Rt[0][0] + s * Rt[1][0],  c * Rt[0][1] + s * Rt[1][1],  c * Rt[0][2] + s * Rt[1][2]],
      [-s * Rt[0][0] + c * Rt[1][0], -s * Rt[0][1] + c * Rt[1][1], -s * Rt[0][2] + c * Rt[1][2]],
      [ Rt[2][0],                     Rt[2][1],                     Rt[2][2]]
    ];
  }

  /* Prepare frames once: pixel data plus the projection constants. */
  function prepare(frames, fovDeg) {
    return frames.map(function (f) {
      var tx = Math.tan(fovDeg * Math.PI / 360);
      var ty = tx * (f.h / f.w);
      var M = worldToCamera(f.orient);
      /* The direction the frame looks along, for a cheap "could this frame
         possibly see that pixel" test before doing the full projection. */
      var fwd = [-M[2][0], -M[2][1], -M[2][2]];
      var halfDiag = Math.atan(Math.sqrt(tx * tx + ty * ty));
      return {
        data: f.data, w: f.w, h: f.h, M: M, tx: tx, ty: ty,
        fwd: fwd, cosReach: Math.cos(Math.min(Math.PI * 0.99, halfDiag + 0.05))
      };
    });
  }

  /* The stitch itself. Returns { image: ImageData, coverage: 0..1,
     floorBand, ceilingBand } where the bands report how much of the region a
     layout model actually needs was captured. */
  function stitch(frames, fovDeg, W, H) {
    W = W || 1024; H = H || 512;
    var P = prepare(frames, fovDeg);
    var out = new Uint8ClampedArray(W * H * 4);
    var mask = new Uint8Array(W * H);        // 1 where a frame saw this pixel
    var covered = 0;
    var bandFloor = 0, bandFloorN = 0, bandCeil = 0, bandCeilN = 0;

    for (var y = 0; y < H; y++) {
      var el = (0.5 - (y + 0.5) / H) * Math.PI;
      var ce = Math.cos(el), se = Math.sin(el);
      var elDeg = el * 180 / Math.PI;
      /* The wall junctions in a domestic room sit roughly 15-55° either side
         of the horizon. That is the region worth reporting coverage for. */
      var inFloor = elDeg < -15 && elDeg > -55;
      var inCeil = elDeg > 15 && elDeg < 55;

      for (var x = 0; x < W; x++) {
        var b = ((x + 0.5) / W - 0.5) * 2 * Math.PI;
        var Dx = ce * Math.sin(b), Dy = ce * Math.cos(b), Dz = se;

        var r = 0, g = 0, bl = 0, wsum = 0;
        for (var k = 0; k < P.length; k++) {
          var p = P[k];
          if (Dx * p.fwd[0] + Dy * p.fwd[1] + Dz * p.fwd[2] < p.cosReach) continue;
          var M = p.M;
          var cx = M[0][0] * Dx + M[0][1] * Dy + M[0][2] * Dz;
          var cy = M[1][0] * Dx + M[1][1] * Dy + M[1][2] * Dz;
          var cz = M[2][0] * Dx + M[2][1] * Dy + M[2][2] * Dz;
          if (cz > -1e-6) continue;                         // behind the camera
          var nx = (cx / -cz) / p.tx;
          var ny = -(cy / -cz) / p.ty;
          if (nx <= -1 || nx >= 1 || ny <= -1 || ny >= 1) continue;

          /* Feather towards the edges so seams blend rather than step. */
          var wgt = (1 - Math.abs(nx)) * (1 - Math.abs(ny));
          wgt *= wgt;

          var px = (nx + 1) * 0.5 * p.w - 0.5;
          var py = (ny + 1) * 0.5 * p.h - 0.5;
          var x0 = px | 0, y0 = py | 0;
          if (x0 < 0) x0 = 0; if (y0 < 0) y0 = 0;
          var x1 = x0 + 1 < p.w ? x0 + 1 : x0, y1 = y0 + 1 < p.h ? y0 + 1 : y0;
          var fx = px - x0, fy = py - y0;
          if (fx < 0) fx = 0; if (fy < 0) fy = 0;
          var d = p.data;
          var i00 = (y0 * p.w + x0) * 4, i10 = (y0 * p.w + x1) * 4;
          var i01 = (y1 * p.w + x0) * 4, i11 = (y1 * p.w + x1) * 4;
          var w00 = (1 - fx) * (1 - fy), w10 = fx * (1 - fy), w01 = (1 - fx) * fy, w11 = fx * fy;
          r += wgt * (d[i00] * w00 + d[i10] * w10 + d[i01] * w01 + d[i11] * w11);
          g += wgt * (d[i00 + 1] * w00 + d[i10 + 1] * w10 + d[i01 + 1] * w01 + d[i11 + 1] * w11);
          bl += wgt * (d[i00 + 2] * w00 + d[i10 + 2] * w10 + d[i01 + 2] * w01 + d[i11 + 2] * w11);
          wsum += wgt;
        }

        var o = (y * W + x) * 4;
        if (wsum > 0) {
          out[o] = r / wsum; out[o + 1] = g / wsum; out[o + 2] = bl / wsum; out[o + 3] = 255;
          mask[y * W + x] = 1;
          covered++;
          if (inFloor) bandFloor++;
          if (inCeil) bandCeil++;
        } else {
          /* Neutral grey where nothing was captured, so a gap reads as a gap
             to the model rather than as a black wall. Fully OPAQUE: the
             panorama travels as a JPEG, which has no transparency, and a
             transparent pixel is flattened to black on the way. */
          out[o] = 128; out[o + 1] = 128; out[o + 2] = 128; out[o + 3] = 255;
        }
        if (inFloor) bandFloorN++;
        if (inCeil) bandCeilN++;
      }
    }

    return {
      image: new ImageData(out, W, H),
      mask: mask,
      coverage: covered / (W * H),
      floorBand: bandFloorN ? bandFloor / bandFloorN : 0,
      ceilingBand: bandCeilN ? bandCeil / bandCeilN : 0
    };
  }

  /* -- Lens calibration from the pictures themselves -------------------------
     A wrong field of view stretches every frame by the wrong amount, so the
     same wall arrives at slightly different places from neighbouring frames and
     the overlaps disagree. The right field of view is the one where they agree
     best. That needs no tape measure, no chequerboard and no knowledge of the
     phone — just the overlap the sweep already has. */
  function overlapError(P, W, H) {
    var err = 0, n = 0;
    for (var y = 0; y < H; y++) {
      var el = (0.5 - (y + 0.5) / H) * Math.PI;
      var ce = Math.cos(el), se = Math.sin(el);
      for (var x = 0; x < W; x++) {
        var b = ((x + 0.5) / W - 0.5) * 2 * Math.PI;
        var Dx = ce * Math.sin(b), Dy = ce * Math.cos(b), Dz = se;
        var first = -1, firstV = 0;
        for (var k = 0; k < P.length; k++) {
          var p = P[k];
          if (Dx * p.fwd[0] + Dy * p.fwd[1] + Dz * p.fwd[2] < p.cosReach) continue;
          var M = p.M;
          var cx = M[0][0] * Dx + M[0][1] * Dy + M[0][2] * Dz;
          var cy = M[1][0] * Dx + M[1][1] * Dy + M[1][2] * Dz;
          var cz = M[2][0] * Dx + M[2][1] * Dy + M[2][2] * Dz;
          if (cz > -1e-6) continue;
          var nx = (cx / -cz) / p.tx, ny = -(cy / -cz) / p.ty;
          if (nx <= -0.92 || nx >= 0.92 || ny <= -0.92 || ny >= 0.92) continue;
          var px = Math.min(p.w - 1, Math.max(0, ((nx + 1) * 0.5 * p.w) | 0));
          var py = Math.min(p.h - 1, Math.max(0, ((ny + 1) * 0.5 * p.h) | 0));
          var i = (py * p.w + px) * 4;
          var v = p.data[i] * 0.299 + p.data[i + 1] * 0.587 + p.data[i + 2] * 0.114;
          if (first < 0) { first = k; firstV = v; }
          else { err += Math.abs(v - firstV); n++; break; }
        }
      }
    }
    return n > 200 ? err / n : Infinity;
  }

  function calibrateFov(frames, guess) {
    var lo = Math.max(40, (guess || 66) - 22), hi = Math.min(100, (guess || 66) + 22);
    var best = null;
    /* Coarse to fine on a small panorama: the error surface is smooth. */
    var step = 2;
    for (var f = lo; f <= hi; f += step) {
      var e = overlapError(prepare(frames, f), 256, 128);
      if (!best || e < best.err) best = { fov: f, err: e };
    }
    if (!best || !isFinite(best.err)) return null;
    var fine = best;
    for (var g = best.fov - step; g <= best.fov + step; g += 0.25) {
      var e2 = overlapError(prepare(frames, g), 384, 192);
      if (e2 < fine.err) fine = { fov: g, err: e2 };
    }
    return fine;
  }

  /* -- Heading refinement ------------------------------------------------------
     The compass is the weak sensor indoors: steel, wiring and radiators bend
     it by a few degrees, and it wobbles frame to frame. Tilt comes from gravity
     and is solid; heading is not. A few degrees of heading error ghosts every
     seam in the panorama, and a layout model reading a ghosted corner puts the
     wall in the wrong place.

     So each frame's heading is nudged — and only its heading — until what it
     sees agrees with the frames overlapping it. This is not structure-from-
     motion: the sensor has already said where every frame points to within a
     few degrees, so this is a one-number-per-frame correction over a small
     range, not a search for the camera from scratch. It cannot run away on a
     blank wall either: with nothing to compare, the error is flat and the
     sensor's own heading is kept. */
  function headingOffset(orient, deg) {
    var e = orient.euler;
    var euler = { alpha: ((e.alpha + deg) % 360 + 360) % 360, beta: e.beta, gamma: e.gamma };
    return { euler: euler, matrix: O.matrix(euler), screenAngle: orient.screenAngle || 0 };
  }

  function grey(p, nx, ny) {
    var px = Math.min(p.w - 1, Math.max(0, ((nx + 1) * 0.5 * p.w) | 0));
    var py = Math.min(p.h - 1, Math.max(0, ((ny + 1) * 0.5 * p.h) | 0));
    var i = (py * p.w + px) * 4, d = p.data;
    return d[i] * 0.299 + d[i + 1] * 0.587 + d[i + 2] * 0.114;
  }

  function project(p, Dx, Dy, Dz) {
    var M = p.M;
    var cx = M[0][0] * Dx + M[0][1] * Dy + M[0][2] * Dz;
    var cy = M[1][0] * Dx + M[1][1] * Dy + M[1][2] * Dz;
    var cz = M[2][0] * Dx + M[2][1] * Dy + M[2][2] * Dz;
    if (cz > -1e-6) return null;
    var nx = (cx / -cz) / p.tx, ny = -(cy / -cz) / p.ty;
    if (nx <= -0.94 || nx >= 0.94 || ny <= -0.94 || ny >= 0.94) return null;
    return [nx, ny];
  }

  /* How badly frame k disagrees with the others, if its orientation were o. */
  function frameDisagreement(P, k, o, grid) {
    var p = P[k];
    var cam = { M: worldToCamera(o) };
    var Minv = cam.M;                         // rows are camera axes in world
    var err = 0, n = 0;
    for (var gi = 0; gi < grid.length; gi++) {
      var nx = grid[gi][0], ny = grid[gi][1];
      /* Ray for this frame pixel, in world coordinates: M^T · d. */
      var dx = nx * p.tx, dy = -ny * p.ty, dz = -1;
      var Wx = Minv[0][0] * dx + Minv[1][0] * dy + Minv[2][0] * dz;
      var Wy = Minv[0][1] * dx + Minv[1][1] * dy + Minv[2][1] * dz;
      var Wz = Minv[0][2] * dx + Minv[1][2] * dy + Minv[2][2] * dz;
      var L = Math.sqrt(Wx * Wx + Wy * Wy + Wz * Wz);
      Wx /= L; Wy /= L; Wz /= L;
      var mine = grey(p, nx, ny);
      for (var j = 0; j < P.length; j++) {
        if (j === k) continue;
        var q = P[j];
        if (Wx * q.fwd[0] + Wy * q.fwd[1] + Wz * q.fwd[2] < q.cosReach) continue;
        var uv = project(q, Wx, Wy, Wz);
        if (!uv) continue;
        err += Math.abs(mine - grey(q, uv[0], uv[1]));
        n++;
      }
    }
    return n > 30 ? err / n : null;
  }

  function refineHeadings(frames, fovDeg, opts) {
    opts = opts || {};
    var range = opts.range || 5, step = opts.step || 0.25, passes = opts.passes || 3;
    var grid = [];
    for (var gy = -0.85; gy <= 0.85; gy += 0.085) {
      for (var gx = -0.85; gx <= 0.85; gx += 0.12) grid.push([gx, gy]);
    }
    var work = frames.map(function (f) { return { data: f.data, w: f.w, h: f.h, orient: f.orient }; });
    var offsets = work.map(function () { return 0; });

    for (var pass = 0; pass < passes; pass++) {
      var P = prepare(work, fovDeg);
      var moved = 0;
      for (var k = 0; k < work.length; k++) {
        var base = frames[k].orient;
        var bestOff = offsets[k];
        var bestErr = frameDisagreement(P, k, headingOffset(base, bestOff), grid);
        if (bestErr === null) continue;       // nothing overlaps: keep the sensor
        var r = pass === 0 ? range : range / (pass * 2);
        var s = pass === 0 ? step * 2 : step;
        for (var off = offsets[k] - r; off <= offsets[k] + r + 1e-9; off += s) {
          var e = frameDisagreement(P, k, headingOffset(base, off), grid);
          if (e !== null && e < bestErr - 1e-6) { bestErr = e; bestOff = off; }
        }
        if (bestOff !== offsets[k]) {
          moved += Math.abs(bestOff - offsets[k]);
          offsets[k] = bestOff;
          work[k].orient = headingOffset(base, bestOff);
          P[k] = prepare([work[k]], fovDeg)[0];
        }
      }
      if (moved < 0.05) break;
    }
    return { frames: work, offsets: offsets };
  }

  /* Frames from a sweep (object URLs) -> pixel arrays at a working size. */
  function loadFrames(sweepFrames, maxW) {
    maxW = maxW || 512;
    return Promise.all(sweepFrames.map(function (f) {
      return new Promise(function (resolve) {
        var img = new Image();
        img.onload = function () {
          var k = Math.min(1, maxW / img.naturalWidth);
          var w = Math.max(1, Math.round(img.naturalWidth * k));
          var h = Math.max(1, Math.round(img.naturalHeight * k));
          var c = document.createElement('canvas');
          c.width = w; c.height = h;
          var ctx = c.getContext('2d');
          ctx.drawImage(img, 0, 0, w, h);
          resolve({ data: ctx.getImageData(0, 0, w, h).data, w: w, h: h, orient: f.orient });
        };
        img.onerror = function () { resolve(null); };
        img.src = f.url;
      });
    })).then(function (list) { return list.filter(Boolean); });
  }

  /* Pick frames that cover both bearing and elevation evenly — a sweep that
     lingered on one corner would otherwise drown out the rest of the room. */
  function chooseFrames(frames, limit) {
    if (frames.length <= limit) return frames.slice();
    var picked = [];
    var keyed = frames.map(function (f) {
      var M = worldToCamera(f.orient);
      var fx = -M[2][0], fy = -M[2][1], fz = -M[2][2];
      return {
        f: f,
        yaw: (Math.atan2(fx, fy) * 180 / Math.PI + 360) % 360,
        pitch: Math.asin(Math.max(-1, Math.min(1, fz))) * 180 / Math.PI
      };
    });
    /* Greedy farthest-point sampling on (yaw, pitch). */
    picked.push(keyed[0]);
    while (picked.length < limit) {
      var best = null, bestD = -1;
      for (var i = 0; i < keyed.length; i++) {
        var c = keyed[i];
        if (picked.indexOf(c) >= 0) continue;
        var dmin = Infinity;
        for (var j = 0; j < picked.length; j++) {
          var dy = Math.abs(((c.yaw - picked[j].yaw) % 360 + 540) % 360 - 180);
          var dp = c.pitch - picked[j].pitch;
          var d = dy * dy + dp * dp;
          if (d < dmin) dmin = d;
        }
        if (dmin > bestD) { bestD = dmin; best = c; }
      }
      if (!best) break;
      picked.push(best);
    }
    return picked.map(function (p) { return p.f; });
  }

  function toDataUrl(imageData, quality) {
    var c = document.createElement('canvas');
    c.width = imageData.width; c.height = imageData.height;
    c.getContext('2d').putImageData(imageData, 0, 0);
    return c.toDataURL('image/jpeg', quality || 0.88);
  }

  return {
    stitch: stitch,
    calibrateFov: calibrateFov,
    refineHeadings: refineHeadings,
    loadFrames: loadFrames,
    chooseFrames: chooseFrames,
    toDataUrl: toDataUrl,
    worldToCamera: worldToCamera,
    _prepare: prepare,
    _overlapError: overlapError
  };
})();
