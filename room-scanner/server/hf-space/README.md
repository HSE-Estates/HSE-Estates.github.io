---
title: Room Scanner Assist
emoji: 📐
colorFrom: green
colorTo: gray
sdk: gradio
sdk_version: 5.9.1
app_file: app.py
pinned: false
---

# Optional detection assist

This Space is **not required**. The Room Scanner app measures rooms entirely in
the browser. This service only shortens the tapping by suggesting furniture from
a single frame, which the surveyor then confirms or deletes.

## Deploy it (free tier)

1. Create a new Space at <https://huggingface.co/new-space> — SDK **Gradio**,
   hardware **CPU basic (free)** or **ZeroGPU** (see below).
2. Upload `app.py` and `requirements.txt` from this folder, or push them with git:

```bash
git clone https://huggingface.co/spaces/<you>/room-scanner-assist
cp app.py requirements.txt room-scanner-assist/
cd room-scanner-assist && git add . && git commit -m "assist service" && git push
```

3. Wait for the build. The first request downloads the two models — expect
   40–90 seconds for that one call, then a few seconds each afterwards.
4. In the app: **Settings → Optional heavy processing**, paste
   `https://<you>-room-scanner-assist.hf.space`.

## The layout endpoint — what the app uses first

```
POST {space}/gradio_api/call/layout
data: [panoramaDataUrl, cameraHeight, forceBox]
```

The phone stitches its sweep into one 1024 x 512 equirectangular panorama, from
the camera angles it recorded, and sends that — about 64 KB. The Space runs
**HorizonNet** (Sun et al., CVPR 2019) on it and returns the finished room:
`points`, `openings`, `objects`, `area_sqm`, `ceiling_height_m`, `confidence`
and `diagnostics`.

HorizonNet predicts, for every column of the panorama, where the ceiling meets
the wall, where the floor meets the wall, and how likely that column is to be a
corner. It works the corners out from the **ceiling** line, which is why a sofa
against a wall does not pull the wall in.

### Four models vote

The authors publish four checkpoints of the same network, each trained on a
different set of rooms: ZInD and Matterport3D (real furnished homes),
Structured3D (synthetic, very large) and PanoContext + Stanford2D3D (small,
hand-labelled). All four run, each five ways round (flip and three rotations).
Wall lines are combined by **per-column median**, so one model misreading a
stretch of wall is outvoted rather than averaged in. How far they disagree on
the floor line comes back as `diagnostics.model_agreement` and lowers the
confidence when they do.

### Scale from the doors

The shape of the room is exact; its size is the camera height times a ratio,
and the camera height is a guess. An internal door is close to the same height
in every Irish and UK home (leaf 1981 mm). Its top edge and the floor line under
it give two angles whose tangents give the door's height in units of camera
height. No distance needed.

Doors are found by **OWLv2** (`google/owlv2-base-patch16-ensemble`, Apache 2.0),
an open-vocabulary detector asked for "a door", on eight ordinary photographs
rendered from the panorama. The result is `scale`:
`{camera_height_m, agreed, doors: [{bearing_deg, camera_height_m, score}]}`.
`agreed` needs two doors at least 30° apart within 3% of each other, and a
ceiling that comes out between 2.1 and 4.2 m. The app applies the scale itself
only when `agreed`; one door is offered as a tick-box.

Tried and rejected:

- **SegFormer's ADE20K "door" class** missed both doors in HorizonNet's own
  demo room (one read as wall, the balcony doors as window).
- **Depth Anything V2 Metric Indoor** as a second ruler. On the same room its
  camera height moved from 1.39 m to 2.36 m with the virtual lens alone, and its
  ceiling-to-floor proportion disagreed with HorizonNet's by half.

### Verified so far

| Check | Result |
|---|---|
| Stitching, exact angles | 0.36 grey levels from the true panorama (49 dB) |
| Lens guessed 70°, really 62° | solved back to 62° from the overlaps |
| Compass error ±2° per frame | corrected to 0.26° RMS |
| Full app pipeline, 48 frames, wobbly hand, wrong lens, compass drift | 2.2 s, 64 KB upload, 7–9 grey levels off in the bands the model reads |
| Corner → metres conversion, fed HorizonNet's own demo answer | 8 corners, every wall at 0/90/180/270°, 27.2 m², 3.08 m ceiling |
| Doors and windows across the panorama seam | come back whole |
| Door ruler, ray-traced room, camera 1.52 m, door seen at an angle | 1.522 m |
| Door ruler, real demo room (OWLv2 + HorizonNet's demo answer) | 4 readings, 1.22–1.25 m, all within 2%; implied ceiling 2.36–2.40 m |

The demo room has no tape-measured truth, so the last line shows the readings
agree and are plausible, not that they are right.

**Not yet verified: HorizonNet itself reading a stitched panorama**, the
four-model vote included. That has to run on the Space. The first real sweep is
that test.

### Code and weights

The four HorizonNet files the endpoint needs (`model.py`, `misc/post_proc.py`,
`misc/utils.py`, `misc/__init__.py`) are fetched at first use from the upstream
repository **pinned to commit `43b7fdea`**, so the model the app was built
against is the model it runs. Code licence: MIT.

Weights are the four `resnet50_rnn__*.pth` files in the authors' own Hugging
Face repository, `sunset1995/HorizonNet`, listed in `HN_WEIGHTS`. ZInD is first
and must load; any of the other three that fails is skipped.

**Licence point to settle before organisational use:** the authors state that by
downloading the weights you accept the terms of the dataset they were trained
on. ZInD, Matterport3D, Structured3D and Stanford2D3D are all released for
research and non-commercial use. Personal use is inside that. Whether an HSE
service tool is, is a question for whoever signs the tool off, not one the code
can answer. Trimming `HN_WEIGHTS` changes which ones run.

Every model is downloaded and loaded when the Space starts (`_preload`), not in
the first request — about 2 GB, so a fresh build takes a few minutes longer
before it shows Running. After that a sweep takes a few seconds.

## The reconstruct endpoint — the fallback

```
POST {space}/gradio_api/call/reconstruct
data: [framesJson, cameraHeight, fovDeg]
```

`framesJson` is `[{image, alpha, beta, gamma, screenAngle}]` — a downscaled
frame plus the phone orientation recorded at the instant it was taken. Returns a
finished room: `points`, `openings`, `objects`, `area_sqm`, `coverage`,
`confidence`, `diagnostics`.

### Why it works without structure-from-motion

The camera pose arrives with every frame, so it never has to be recovered.
Segmentation finds the wall-floor line, and the same trigonometry the browser
uses turns it into metres. Measured against a synthetic room, the service and
the browser agree to **zero error**.

### The ceiling is what makes it usable in a real room

Furniture does not merely bias a wall — it hides it. A sofa against a wall can
occlude that wall completely from one standing point, and nothing recovers what
was never in shot. Tested on a synthetic 4 x 3 m room:

| Room | Floor only | Floor + ceiling |
|---|---|---|
| Empty | +1.6% | +1.1% |
| Sofa | -27.5% | **+1.1%** |
| Sofa + wardrobe | -36.6% | **+1.1%** |
| Sofa + wardrobe + bed | -50.1% | **+1.1%** |

So the wall-**ceiling** junction is measured too, on the plane above the camera.
Nothing stands in front of a ceiling. The ceiling height is solved rather than
assumed: where a bearing shows both junctions they must report the same wall,
and the ratio gives the height — accurate to about 7 mm on ceilings from 2.2 m
to 3.05 m.

## What detect returns

```json
{
  "objects": [
    { "type": "bed_double", "confidence": 0.91,
      "bearing_deg": -12.4, "ground_v": 0.78, "relative_depth": 0.42,
      "box": { "xmin": 120.0, "ymin": 220.0, "xmax": 480.0, "ymax": 610.0 } }
  ],
  "depth_available": true,
  "image_size": [768, 1024]
}
```

Note what is **not** in there: no room coordinates, no wall positions, no
lengths. The Space sees one photograph and has no idea where the camera was or
how high it was held. Only the browser knows that, so only the browser converts a
bearing plus a ground-contact point into a floor position. That boundary is the
reason a wrong detection can mislabel a sofa but can never move a wall.

## CPU basic or ZeroGPU

`app.py` as shipped runs on **CPU basic**. To run it on **ZeroGPU** instead —
much faster, and free with quota — two changes are needed, and both are already
applied in the deployed copy:

```python
import spaces

@spaces.GPU
def detect(image_data_url, fov_deg=66.0):
    ...
```

Watch for these:

- `import spaces` **only resolves on ZeroGPU hardware**. On CPU basic the Space
  crashes on startup with `ModuleNotFoundError: No module named 'spaces'`. The
  decorator and the import have to come out again if you move it back to CPU.
- The decorated function must be called from the request path, not at import
  time, or the GPU is allocated for the whole session.
- Model loading still happens on first call, so the first request after a sleep
  is slow either way.

A measured round trip against a live ZeroGPU deployment of this file:
**5.8 seconds warm**, depth included.

## Free-tier realities

- Free CPU Spaces **sleep after ~48 h idle**. The first call after a sleep wakes
  it and can take a minute. The client says so rather than hanging silently.
- There is no GPU. Depth Anything V2 Small runs in roughly 2–4 s per 768 px
  frame on 2 vCPU; YOLOS-small in about 1–2 s. Do not send video.
- Free Spaces are public by default. Only ever send a frame you are content to
  have processed on someone else's hardware — which is why the client downscales
  to 768 px and sends one frame, not a stream.

## Swapping the models

`DETECTOR_ID` and `DEPTH_ID` at the top of `app.py` are the only coupling. A
GPU Space can take `IDEA-Research/grounding-dino-base` for open-vocabulary
detection, which handles wardrobes, radiators and shower trays that COCO has no
class for. Keep the return contract identical and the client needs no change.
