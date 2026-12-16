# Plan: colouring from Insta360 X6 video

Status: **planned, not built.** The scanner and the camera are not mounted together yet, so
nothing here has been tried on a real rig. This file records what exists, what is missing, and
where the code would go.

Today RawLidarProcessor colours the SLAM map from the Eagle Max's four built-in cameras
(`raven_app/eagle_cameras.py`). The goal is a second colour source: an Insta360 X6 mounted on
the scanner and recording at the same time. It would give sharper, better-exposed colour, with
no Insta360 Studio step.

## What RawLidarProcessor needs from the camera side

1. **Frames at known times.** A set of images, each with its capture time on the camera's clock.
2. **A camera model for those frames.** Either the two raw fisheye lenses, each with its own
   intrinsics and lens-to-lens transform, or a stitched equirectangular image (one ideal
   spherical camera, but with stitching errors near the seams, where the two lenses' views
   differ by about 3 cm of parallax).
3. **Time sync to the LiDAR clock.** One offset (and possibly a drift) from camera time to the
   Eagle's LiDAR/IMU time.
4. **A camera-to-LiDAR mount calibration.** The rigid transform from the scanner body to each
   lens (or to the stitched sphere's centre), for the owner's own mount.

The colorizer (`vulkan_colorizer` / `metal_colorizer`) then works as it does for the Eagle
cameras. Each frame becomes a posed view (`raven_app/vulkan_engine.py` `colorize_views`, job
protocol RVC1-RVC3). Points take colour only from frames near their scan time
(`raven_app/time_gating.py`).

## What upstream LidarCamera360 already has

LidarCamera360 was written for a LiDAR plus an Insta360. Much of the Insta360 side exists and
runs without any Insta360 SDK, because it decodes `.insv` files with PyAV:

| Need | Upstream code | Notes |
|---|---|---|
| Frames at known times, raw fisheye | `raven_app/video.py` `extract_insv_frames` / `extract_video_frames`, `find_partner_insv`, `normalize_dual_insv_pair` | Decodes the dual-track `.insv` (both lenses, or the `_00_`/`_10_` pair) in process, picks sharp frames, keeps their timestamps. |
| Extra lens streams | `raven_app/auxiliary_insv.py` | Publishes one or both lens streams of another `.insv` as auxiliary cameras. |
| Camera telemetry | `raven_app/insv_telemetry.py` (`trailer_record`), `raven_app/workflow.py` `extract_insv_gyro`, `gyro_telemetry_source` | Reads the `.insv` trailer (gyro, exposure). An Insta360 Studio export has no trailer, so `gyro_telemetry_source` falls back to the original `.insv` of an untrimmed export. |
| Time sync | `raven_app/time_sync.py` `estimate_gyro_time_sync` | Correlates camera gyro against LiDAR IMU gyro, with confidence gates (overlap, correlation, peak margin). It refuses rather than guesses. |
| Mount calibration | `raven_app/rig_profile.py` (profile v2: scanner + bodies), `rig_bootstrap.py` (starting mount from a ruler measurement and an orientation preset, about ±15° and ±10 cm), `rig_handeye.py` (mount rotation and clock offset from motion alone), `photometric_rig.py` `refine_rig`, `rig_gates.py` (rejects implausible per-capture solutions) | `rig_bootstrap.CAMERA_CATALOGUE` has X3, X4, X5 and ONE RS starting intrinsics, plus `equirectangular_360` for stitched exports. There is no X6 entry, but `configs/rig_profile_eagle.json` is a calibrated **Eagle + X6** profile (thin-prism fisheye, 3840x3840 per lens) for upstream's own mount. |
| Stitched input | `raven_app/camera_models.py` (`EQUIRECTANGULAR`), `photometric_rig.equirectangular_dataset`, `workflow.py` (`video_mode == 'equirectangular'`) | Upstream also accepts a stitched equirectangular MP4 (for example an Insta360 Studio export) as one camera. The GPU colorizers' views are fisheye or perspective only (`dist_prism.w < -997` marks perspective), so the colour path for equirectangular frames was not traced here. |
| End to end | `python lidarcamera360.py workflow --bag ... --insv ... --output ... --method direct` | Upstream's whole pipeline: SLAM, sync, colour, deliverables. |

So for the raw-fisheye route, the missing piece is mostly wiring and calibration, not decoding.

## How 360 Shrink and Share gets stitched video without Insta360 Studio

The owner's other app, 360 Shrink and Share (`insta360.py`, `docs/MAC-PORT.md`,
`docs/WINDOWS-AND-MAC.md`, `tools/make_mac_insta360.py`, `tools/insta360_mac/ins_stitch.m` on
its `mac-port` branch), stitches `.insv` clips with Insta360's own SDKs. This is described here
in case the stitched route is wanted. No code is copied.

- **The SDK is never part of the repository or a package.** Insta360 hands it out under its
  developer agreement after registration, which asks for a name, e-mail address and camera serial
  number. That app has a `tools/sdk_privacy_scan.py` that checks the downloaded files for those
  details. Each user downloads the SDK and points the app at it.
- **Windows:** Insta360's desktop Media SDK (3.2.0 there; published for Windows and Ubuntu
  only). The app runs the SDK's sample program `MediaSDKTest.exe` as a separate process. It finds
  the program in the folder named by an environment variable (`V360_INSTA360_SDK`), then a path
  in its install settings, then a fixed folder under its data folder. It passes both lens files,
  the output path, an 8K output size and the stitch options (stitch type, stabilisation,
  lens-guard type, denoise and so on), and reads progress from the program's `process = NN%`
  lines. The SDK needs about 3 GB of free GPU memory at 8K, and it took about 2.9 times the clip
  length on a laptop with a 4 GB NVIDIA GPU.
- **macOS (Apple Silicon):** there is no desktop SDK. `tools/make_mac_insta360.py` takes the
  media framework `INSCoreMedia` (plus `SSZipArchive` and the AI-stitch Core ML model) out of the
  user's copy of Insta360's **iOS** SDK (1.11.3). It relabels the iOS binaries as Mac Catalyst
  with `vtool`, stores them as plain signed dylibs, and compiles a small command-line program,
  `ins-stitch`, against them for the `arm64-apple-ios16.0-macabi` target. `ins-stitch` drives
  the SDK's `INSExportSimplify` exporter (stitch type, stabilisation, size, bitrate, start/end
  trim). It prints `progress 0.xx`, then `done` or `error ...`. Some options exist only on
  Windows (deflicker, defringe, colour grading). The Mac output is always 10-bit H.265. Tested
  with one X6 clip.
- **Output on both:** a stitched 2:1 equirectangular MP4. Not raw lens frames, and without the
  `.insv` telemetry trailer.

## Two routes, and a recommendation

| | Raw fisheye (upstream's route) | Stitched equirectangular (SDK route) |
|---|---|---|
| Needs Insta360's SDK | no | yes, per user, per platform (Windows: Media SDK; Mac: iOS SDK through Mac Catalyst) |
| Geometry | exact per-lens model, no seams | stitching moves image content near the seams; the stitch blends by depth guesses, not by the LiDAR |
| Colorizer support | fisheye views already supported (12-parameter thin-prism model) | no equirectangular model in `vulkan_colorizer` / `metal_colorizer`. Reuse upstream's equirectangular handling (see above), add the model to both colorizers, or reproject each frame into perspective cube faces (both colorizers accept perspective views) |
| Timing | frame timestamps straight from the `.insv` | the stitch is a new file: its frame times must be mapped back (any `--start` trim shifts them), and gyro must come from the original `.insv` |
| Calibration | per-lens mount (upstream tools above) | one sphere centre plus rotation, plus the lens-to-sphere relation the SDK chose |
| Extra wins | | Insta360's stabilisation, denoise and colour; not needed for colouring |

**Recommendation:** start with the raw-fisheye route. It reuses upstream's decoding, sync and
calibration code, needs no SDK on either platform, and keeps the geometry exact. Keep the SDK
route for later, if the raw frames' colour or exposure turns out worse than the stitched output.

## Where it plugs into RawLidarProcessor

- `rawlidarprocessor/settings.py`: `COLOR_SOURCES = ('eagle', 'insta360')`. `'insta360'` is
  already reserved, and `settings['color_source']` is saved and restored.
- `rawlidarprocessor/pipeline.py` `run()`: refuses `color_source != 'eagle'` today with
  "Colouring from Insta360 video is not available yet". The colour stage (the
  `step('color', ...)` block) calls `raven_app.eagle_cameras.colorize(cloud_dir, ...)`. An
  Insta360 branch there would:
  1. take the `.insv` file(s), which are not in the Eagle capture folder, so they need a new
     setting or argument and a field in the window;
  2. extract frames with timestamps (`raven_app/video.py`);
  3. estimate the clock offset: gyro sync between `.insv` gyro and the Eagle IMU
     (`time_sync.estimate_gyro_time_sync`), refusing when its gates fail;
  4. load the mount from a rig profile (`rig_profile.load_profile`), made once per mount with
     the upstream tools;
  5. build posed views from the LIO trajectory, as `eagle_cameras.build_views` does, and run
     `colorize_views` with time gating;
  6. write `colored.ply` into the work folder and return the same report keys
     (`points`, `views`, `time_gated`, `colored_fraction`, ...), so export and the report do not change.
- A combined mode (Eagle cameras fill what the X6 does not see) would be a later step.

## Unknowns

- **The mount.** No bracket exists yet. Its position decides the occlusions (the operator and
  the scanner itself) and the calibration. Upstream's `configs/rig_profile_eagle.json` is for
  upstream's own mount and only serves as a starting point.
- **The Eagle's IMU for gyro sync.** `time_sync` was built for upstream's rigs. Whether the
  Eagle Max IMU topic correlates well with the X6 gyro, and whether the offset drifts over a
  long scan, is untested.
- **X6 `.insv` decoding.** Upstream lists an Eagle + X6 profile, so the X6's dual-track
  `.insv` presumably decodes. Not checked here, nor with the owner's camera settings
  (resolution, frame rate, single-file or `_00_`/`_10_` pairs).
- **X6 intrinsics.** No X6 entry in `rig_bootstrap.CAMERA_CATALOGUE`. Factory per-unit lens calibration
  inside the `.insv` trailer, if present, is not decoded.
- **Rolling shutter and motion blur** while walking. The time window and sharp-frame selection
  may need tuning.
- **SDK route only:** how SDK stitch frame times relate to the original `.insv` timestamps,
  whether the Windows Media SDK version current at that time supports the X6, and how fragile
  the Mac Catalyst workaround is with newer iOS SDKs. Licensing allows only per-user download,
  so the app can never bundle it.
- **Exposure matching** between the X6 and the Eagle cameras in a combined mode.
