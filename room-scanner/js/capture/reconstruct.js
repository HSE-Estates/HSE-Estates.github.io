/* ---------------------------------------------------------------------------
   Automatic reconstruction.

   Sends a sweep — frames plus the camera pose recorded with each one — to the
   Hugging Face Space, and turns what comes back into a room. No tapping.

   The pose is what makes this work without structure-from-motion. The Space
   segments the floor in each frame, back-projects the wall-floor line through
   the pose we supplied, and returns a finished outline. The client's job is to
   choose which frames to send, keep the upload small, and coerce the answer
   onto the schema so nothing malformed can reach the model.
   --------------------------------------------------------------------------- */
window.RS = window.RS || {};

RS.Reconstruct = (function () {
  'use strict';

  var S = RS.Schema, G = RS.Geom;

  var MAX_FRAMES = 18;      // enough to cover a full turn; keeps the upload sane
  var FRAME_PX = 512;       // segmentation gains nothing from more than this

  /* Pick frames spread evenly around the turn rather than evenly in time.
     Someone who lingers on one wall and rushes another would otherwise send
     fifteen pictures of the same corner. */
  function chooseFrames(frames, limit) {
    if (frames.length <= limit) return frames.slice();

    var byYaw = frames.map(function (f, i) { return { f: f, i: i, yaw: f.yaw }; });
    var picked = [];
    var step = 360 / limit;
    for (var k = 0; k < limit; k++) {
      var target = (byYaw[0].yaw + k * step) % 360;
      var best = null, bestD = 1e9;
      byYaw.forEach(function (c) {
        if (picked.indexOf(c.f) >= 0) return;
        var d = Math.abs(((c.yaw - target) % 360 + 540) % 360 - 180);
        if (d < bestD) { bestD = d; best = c; }
      });
      if (best) picked.push(best.f);
    }
    return picked;
  }

  /* Downscale a captured frame and pair it with its pose. */
  function encodeFrame(frame) {
    return new Promise(function (resolve) {
      var img = new Image();
      img.onload = function () {
        try {
          var k = Math.min(1, FRAME_PX / Math.max(img.naturalWidth, img.naturalHeight));
          var canvas = document.createElement('canvas');
          canvas.width = Math.max(1, Math.round(img.naturalWidth * k));
          canvas.height = Math.max(1, Math.round(img.naturalHeight * k));
          canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
          resolve({
            image: canvas.toDataURL('image/jpeg', 0.78),
            alpha: frame.orient.euler.alpha,
            beta: frame.orient.euler.beta,
            gamma: frame.orient.euler.gamma,
            screenAngle: frame.orient.screenAngle || 0
          });
        } catch (e) { resolve(null); }
      };
      img.onerror = function () { resolve(null); };
      img.src = frame.url;
    });
  }

  /* Gradio's queue protocol, as used elsewhere in the app. Reconstruction is
     slower than detection, so this waits longer before giving up. */
  function callSpace(fnName, data, timeoutMs) {
    var base = String(RS.Store.getSettings().spaceUrl || '').replace(/\/+$/, '');
    if (!base) return Promise.reject(new Error('No Space URL is set. Add one in Settings.'));
    var url = base + '/gradio_api/call/' + fnName;

    var guard = new Promise(function (_, reject) {
      setTimeout(function () {
        reject(new Error('The Space did not answer within ' + Math.round(timeoutMs / 1000) +
          ' seconds. If it was asleep it may still be waking — try again in a minute.'));
      }, timeoutMs);
    });

    var work = fetch(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ data: data })
    }).then(function (r) {
      if (!r.ok) {
        throw new Error('The Space rejected the request (' + r.status +
          '). Check the URL in Settings, and that the Space is Running.');
      }
      return r.json();
    }).then(function (j) {
      var id = j.event_id || j.hash;
      if (!id) throw new Error('The Space returned no job id.');
      return fetch(url + '/' + id);
    }).then(function (r) { return r.text(); })
      .then(function (text) {
        var lines = text.split('\n');
        var last = null;
        for (var i = 0; i < lines.length; i++) {
          if (lines[i].indexOf('data: ') === 0) {
            try { last = JSON.parse(lines[i].slice(6)); } catch (e) { /* partial */ }
          }
        }
        if (last == null) throw new Error('The Space returned no result.');
        return Array.isArray(last) ? last[0] : last;
      });

    return Promise.race([work, guard]);
  }

  /* Run the whole thing. onProgress gets short status strings for the UI. */
  function run(frames, opts, onProgress) {
    function say(msg) { if (onProgress) onProgress(msg); }

    if (!frames || !frames.length) {
      return Promise.reject(new Error('Record a sweep first.'));
    }
    if (!RS.AI.spaceEnabled()) {
      return Promise.reject(new Error('No Space is configured. Add its address in Settings.'));
    }

    var chosen = chooseFrames(frames, MAX_FRAMES);
    say('Preparing ' + chosen.length + ' frames…');

    return Promise.all(chosen.map(encodeFrame)).then(function (encoded) {
      var payload = encoded.filter(Boolean);
      if (!payload.length) throw new Error('None of the frames could be read.');

      var bytes = payload.reduce(function (t, f) { return t + f.image.length; }, 0);
      say('Sending ' + payload.length + ' frames (' + Math.round(bytes / 1024) + ' KB)…');

      return callSpace('reconstruct',
        [JSON.stringify(payload), opts.cameraHeight, opts.fovDeg], 240000);
    }).then(function (res) {
      if (!res || res.ok === false) {
        var err = new Error((res && res.error) || 'Reconstruction failed.');
        err.diagnostics = res && res.diagnostics;
        throw err;
      }
      say('Building the plan…');
      return res;
    });
  }

  /* -- The panorama path ----------------------------------------------------
     Preferred over run() above. The sweep becomes one 360° panorama, built from
     the recorded camera angles; the lens and the compass headings are corrected
     from the pictures themselves; and the Space's layout model reads the room
     off it. One upload of ~150 KB instead of eighteen frames. */
  var PANO_FRAMES = 48;     // plenty to cover a turn; keeps memory under ~50 MB
  var PANO_FRAME_W = 360;   // tested: stitches a 1024 x 512 panorama to 49 dB

  function pause() { return new Promise(function (r) { setTimeout(r, 30); }); }

  function runLayout(frames, opts, onProgress) {
    function say(msg) { if (onProgress) onProgress(msg); }
    var P = RS.Panorama;
    var report = {};

    if (!frames || !frames.length) return Promise.reject(new Error('Record a sweep first.'));
    if (!RS.AI.spaceEnabled()) {
      return Promise.reject(new Error('No Space is configured. Add its address in Settings.'));
    }

    var chosen = P.chooseFrames(frames, PANO_FRAMES);
    say('Reading ' + chosen.length + ' frames…');

    return P.loadFrames(chosen, PANO_FRAME_W).then(function (loaded) {
      if (loaded.length < 6) throw new Error('Too few frames could be read to build a panorama.');
      say('Checking the lens…');
      return pause().then(function () {
        /* The phone does not report its field of view. The right value is the
           one at which overlapping frames agree. */
        var cal = P.calibrateFov(loaded, opts.fovDeg);
        report.fovDeg = cal ? cal.fov : opts.fovDeg;
        report.fovSolved = !!cal;
        say('Straightening the compass…');
        return pause().then(function () {
          var ref = P.refineHeadings(loaded, report.fovDeg);
          var offs = ref.offsets.slice().sort(function (a, b) { return a - b; });
          report.headingCorrectionDeg = offs.length ? +(offs[offs.length - 1] - offs[0]).toFixed(1) : 0;
          say('Stitching the panorama…');
          return pause().then(function () {
            var st = P.stitch(ref.frames, report.fovDeg, 1024, 512);
            report.floorBand = st.floorBand;
            report.ceilingBand = st.ceilingBand;
            report.coverage = st.coverage;
            report.panorama = P.toDataUrl(st.image, 0.88);
            if (st.floorBand < 0.55 || st.ceilingBand < 0.55) {
              var which = st.floorBand < st.ceilingBand ? 'floor' : 'ceiling';
              var err = new Error('The sweep only saw ' +
                Math.round(Math.min(st.floorBand, st.ceilingBand) * 100) +
                '% of where the walls meet the ' + which + '. Turn round once more, aiming a ' +
                'little ' + (which === 'floor' ? 'lower' : 'higher') + '.');
              err.report = report;
              throw err;
            }
            say('Reading the room (' + Math.round(report.panorama.length / 1024) + ' KB)…');
            return callSpace('layout', [report.panorama, opts.cameraHeight, false], 180000);
          });
        });
      });
    }).then(function (res) {
      if (!res || res.ok === false) {
        var err = new Error((res && res.error) || 'The layout model returned nothing.');
        err.report = report;
        throw err;
      }
      res.report = report;
      return res;
    });
  }

  /* Prefer the panorama path; fall back to per-frame segmentation if the Space
     is an older deployment without the layout endpoint. */
  function runBest(frames, opts, onProgress) {
    return runLayout(frames, opts, onProgress).catch(function (e) {
      var msg = String(e && e.message || '');
      var missing = /\b404\b|not found|No such|rejected the request/i.test(msg);
      if (!missing) throw e;
      if (onProgress) onProgress('The Space has no layout model yet — using the older method…');
      return run(frames, opts, onProgress);
    });
  }

  /* Space result -> a room on the schema. Every number is re-validated here;
     nothing from the network is trusted straight into the model. */
  function toRoom(res, name, type, opts) {
    var room = S.newRoom(name || 'Scanned room', type || 'other');
    room.capture.method = 'detected';
    room.capture.cameraHeight = opts.cameraHeight;
    room.capture.fovDeg = opts.fovDeg;
    room.capture.capturedAt = Date.now();

    var pts = (res.points || []).filter(function (p) {
      return Array.isArray(p) && isFinite(p[0]) && isFinite(p[1]);
    });
    if (pts.length < 3) throw new Error('The result had no usable outline.');

    var conf = Math.max(0.15, Math.min(0.75, Number(res.confidence) || 0.4));
    pts.forEach(function (p) { room.points.push(S.newPoint(p[0], p[1], conf)); });
    S.syncWalls(room);

    /* Openings arrive as bearing spans from the standing position, which is the
       plan origin. Intersecting a bearing with the outline puts each one on the
       right wall at the right place — the same route a tapped jamb takes. */
    (res.openings || []).forEach(function (o) {
      if (!S.OPENING_TYPES[o.type]) return;
      var a = bearingVector(o.bearing_from);
      var b = bearingVector(o.bearing_to);
      if (!a || !b) return;
      var span = RS.Raycast.openingFromBearings(room, a, b);
      if (!span) return;
      var wallLen = S.wallLength(room, span.wallIndex);
      var width = G.clamp(span.width, 0.4, Math.max(0.4, wallLen - 0.05));
      var op = S.newOpening(o.type, span.wallIndex,
        G.clamp(span.offset, width / 2, Math.max(width / 2, wallLen - width / 2)));
      op.width = width;
      op.confidence = Math.max(0.15, Math.min(0.6, Number(o.confidence) || 0.35));
      room.openings.push(op);
    });

    (res.objects || []).forEach(function (o) {
      if (!S.OBJECTS[o.type]) return;
      if (!isFinite(o.x) || !isFinite(o.y)) return;
      var ob = S.newObject(o.type, o.x, o.y, 0);
      ob.confidence = Math.max(0.15, Math.min(0.5, Number(o.confidence) || 0.3));
      if (!S.pointInPolygon(ob, room.points)) return;   // outside the room it found
      var snap = G.snapObjectToWall(room, ob, 0.7);
      if (snap) { ob.x = snap.x; ob.y = snap.y; ob.rot = snap.rot; }
      room.objects.push(ob);
    });

    return room;
  }

  /* Camera height is a pure scale factor: every distance in a layout result is
     the height times something the model measured. Rescale the result BEFORE
     it becomes a room, so openings — which arrive as bearings — are placed on
     the rescaled walls rather than stretched with them. */
  function scaleResult(res, factor) {
    var out = {};
    Object.keys(res).forEach(function (k) { out[k] = res[k]; });
    out.points = (res.points || []).map(function (p) {
      return Array.isArray(p) ? [p[0] * factor, p[1] * factor] : p;
    });
    out.objects = (res.objects || []).map(function (o) {
      return Object.assign({}, o, { x: o.x * factor, y: o.y * factor });
    });
    if (typeof res.ceiling_height_m === 'number') out.ceiling_height_m = res.ceiling_height_m * factor;
    if (typeof res.area_sqm === 'number') out.area_sqm = res.area_sqm * factor * factor;
    return out;
  }

  /* The camera height the doors in the room imply, when the Space found any.
     Returns null unless the number is one a person could hold a phone at. */
  function doorScale(res) {
    var sc = res && res.scale;
    var h = sc && Number(sc.camera_height_m);
    if (!(h > 0.9 && h < 2.1)) return null;
    return {
      cameraHeight: h,
      agreed: !!sc.agreed,
      doors: Array.isArray(sc.doors) ? sc.doors.length : 0
    };
  }

  function bearingVector(deg) {
    if (!isFinite(deg)) return null;
    var t = deg * Math.PI / 180;
    /* Plan frame: x right, y down the page, bearing measured clockwise from up. */
    return { x: Math.sin(t), y: -Math.cos(t) };
  }

  return {
    run: run,
    callSpace: callSpace,
    runLayout: runLayout,
    runBest: runBest,
    toRoom: toRoom,
    scaleResult: scaleResult,
    doorScale: doorScale,
    chooseFrames: chooseFrames,
    MAX_FRAMES: MAX_FRAMES
  };
})();
