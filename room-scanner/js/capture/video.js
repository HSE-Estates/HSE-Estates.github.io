/* Room Scanner — build a room from an ordinary video file.

   No motion sensors: any phone video of someone turning round once on the spot
   will do, recorded in the camera app and picked from the gallery. The frames
   go to the Space's video_pano endpoint, which works out every frame's angle
   and the lens from the pictures themselves and stitches a 360° panorama; the
   panorama then goes to the same layout endpoint the live sweep uses.

   Returns the same { result, options } shape as RS.Scan.autoBuild, so the
   "plan it built" screen is shared. */
window.RS = window.RS || {};

RS.VideoScan = (function () {
  'use strict';

  var FRAMES = 72;        // ~5° apart on a single turn; tested on real rooms
  var MAX_SIDE = 640;     // the Space works at this size anyway
  var QUALITY = 0.82;

  function say(fn, msg) { if (fn) fn(msg); }

  /* Seek a <video> and wait until that frame is ready to draw. */
  function seek(video, t) {
    return new Promise(function (resolve, reject) {
      var done = false;
      function ok() {
        if (done) return;
        done = true;
        video.removeEventListener('seeked', ok);
        resolve();
      }
      video.addEventListener('seeked', ok);
      setTimeout(function () {
        if (!done) { done = true; video.removeEventListener('seeked', ok); reject(new Error('seek timeout')); }
      }, 8000);
      video.currentTime = t;
    });
  }

  /* File -> array of JPEG data URLs, evenly spaced through the clip. */
  function extractFrames(file, onProgress) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(file);
      var video = document.createElement('video');
      video.muted = true;
      video.playsInline = true;
      video.preload = 'auto';
      video.src = url;

      function cleanup() {
        /* A hidden video left holding a decoder keeps a core busy. */
        try { video.pause(); video.removeAttribute('src'); video.load(); } catch (e) { /* ignore */ }
        URL.revokeObjectURL(url);
      }

      video.onerror = function () {
        cleanup();
        reject(new Error('This browser cannot play that video. iPhone HEVC (.mov) files play in ' +
          'Safari; elsewhere, record with "Most Compatible" set in Settings → Camera → Formats, ' +
          'or pick an .mp4.'));
      };

      video.onloadedmetadata = function () {
        var dur = video.duration;
        if (!isFinite(dur) || dur <= 0) {
          /* Some recordings report Infinity until the end has been read. */
          video.currentTime = 1e7;
          video.ontimeupdate = function () {
            video.ontimeupdate = null;
            dur = video.duration;
            go(dur);
          };
          return;
        }
        go(dur);
      };

      function go(dur) {
        if (!isFinite(dur) || dur < 2) {
          cleanup();
          reject(new Error('The video is too short. Record about 20–40 seconds turning slowly once round.'));
          return;
        }
        var vw = video.videoWidth, vh = video.videoHeight;
        var s = Math.min(1, MAX_SIDE / Math.max(vw, vh));
        var canvas = document.createElement('canvas');
        canvas.width = Math.round(vw * s);
        canvas.height = Math.round(vh * s);
        var ctx = canvas.getContext('2d');
        var n = FRAMES;
        var out = [];
        /* Skip the first and last fraction of a second: usually a thumb on the button. */
        var t0 = Math.min(0.4, dur * 0.02), t1 = Math.max(t0 + 0.5, dur - Math.min(0.4, dur * 0.02));
        var i = 0;
        (function next() {
          if (i >= n) { cleanup(); resolve({ frames: out, width: canvas.width, height: canvas.height, duration: dur }); return; }
          var t = t0 + (t1 - t0) * (i / (n - 1));
          seek(video, t).then(function () {
            ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
            out.push(canvas.toDataURL('image/jpeg', QUALITY));
            i++;
            if (i % 6 === 0) say(onProgress, 'Reading the video… ' + Math.round(100 * i / n) + '%');
            next();
          }).catch(function () { i++; next(); });
        })();
      }
    });
  }

  function callSpace(fnName, data, timeoutMs) {
    return RS.Reconstruct.callSpace(fnName, data, timeoutMs);
  }

  /* The whole route: file -> frames -> panorama -> room. */
  function build(file, cameraHeight, onProgress) {
    if (!RS.AI.spaceEnabled()) {
      return Promise.reject(new Error('No Space is configured. Add its address in Settings.'));
    }
    var report = {};
    say(onProgress, 'Reading the video…');
    return extractFrames(file, onProgress).then(function (x) {
      if (x.frames.length < 12) throw new Error('Too few frames could be read from the video.');
      var kb = Math.round(x.frames.reduce(function (t, f) { return t + f.length; }, 0) / 1024);
      say(onProgress, 'Working out the camera angles from ' + x.frames.length + ' frames (' + kb +
        ' KB). This takes about a minute…');
      return callSpace('video_pano', [JSON.stringify(x.frames)], 300000);
    }).then(function (st) {
      if (!st || st.ok === false) {
        var e1 = new Error((st && st.error) || 'The video could not be stitched.');
        if (st && st.panorama) e1.report = { panorama: st.panorama };
        throw e1;
      }
      report.panorama = st.panorama;
      report.fovDeg = st.fov_deg;
      report.fovSolved = true;
      report.turnedDeg = st.turned_deg;
      report.loopClosed = st.loop_closed;
      report.coverage = st.coverage;
      report.floorBand = st.floor_band;
      report.ceilingBand = st.ceiling_band;
      report.source = 'video';
      if (st.turned_deg < 300) {
        say(onProgress, 'The video only turned about ' + st.turned_deg + '° — reading what it saw…');
      }
      if (st.floor_band < 0.55) {
        var e2 = new Error('The video only showed ' + Math.round(st.floor_band * 100) +
          '% of the line where the walls meet the floor. Film again with the phone upright ' +
          '(portrait), tilted down a little, ideally on the 0.5× wide lens.');
        e2.report = report;
        throw e2;
      }
      say(onProgress, 'Reading the room from the panorama…');
      return callSpace('layout', [report.panorama, cameraHeight, false], 240000);
    }).then(function (res) {
      if (!res || res.ok === false) {
        var e3 = new Error((res && res.error) || 'The layout model returned nothing.');
        e3.report = report;
        throw e3;
      }
      res.report = report;
      /* The layout endpoint assumes a full turn; say how much the video really covered. */
      res.coverage = Math.min(1, (report.turnedDeg || 360) / 360) * (report.coverage || 1);
      return { result: res, options: { cameraHeight: cameraHeight, fovDeg: report.fovDeg || 66 } };
    });
  }

  return { build: build, extractFrames: extractFrames };
})();
