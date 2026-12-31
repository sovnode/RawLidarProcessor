# Windows changes to bring to the Mac

RawLidarProcessor was first built on the Mac. Since 2026-12-16 it is developed on Windows as well. This log
lists every change made on Windows, newest first, with what to do and test on the Mac. Tick an entry once it is
checked on the Mac and write the date and result under it.

Rules for Windows work (set by the user on 2026-12-17):
- Every feature added on Windows that the Mac version does not have gets a hover box (tooltip) that says what it
  does, what it is off or on by default, and what it costs in time or detail.
- Every change goes into this log in the same commit, with the files and a Mac test.

---

## 2026-12-31 · The floor is levelled on the floor that was walked on

**`rcs_export` must be built again on the Mac** (`tools/build_rcs_export.py`). Until then the app says after a run:
"Check the floor: rcs_export is an older build that can take a ceiling for the floor".

What was wrong: the export engine took the fullest 2 cm slice in the lower half of the cloud for the floor. When the map
leans, no slice holds the floor. On the first Raven scan, whose map leans 2.4 degrees, it chose a piece of the ceiling: the
tilt stayed in and Z = 0 lay about 2 m above the floor. An indoor Eagle scan had the same fault (Z = 0 about 2.5 m too high).

What it does now: the export engine is Ray2RCS at commit a4e9d76, which has a new floor finder (`app/FloorFinder.cs` there).
- Walls and ceilings first show which way is up. The floor may lean at most a quarter of a degree from that, so a ramp, a
  yard or two floors with a step between them do not tilt the map.
- `pipeline.walked_path` puts the scanner's path beside the cloud as `NAME.work/trj.txt`; only the floor under it counts.
- When no floor is clear the cloud keeps its own tilt and height, and the window says "Check the floor: ..." with the reason.
  `floor_note` and `floor_tilt_removed_deg` are in the report for every file written.
- Commit c79a3d9 (a floor finder in this repository, passed on with `--floor`) is taken out again: `floor.py` and `--floor` are gone.

Measured on seven scans, as degrees between the levelling and the floor's own slope in 2 m pieces:

| Scan | Before | c79a3d9 | Now |
|---|---|---|---|
| Raven, 5 minutes | 2.40 | 0.06 | 0.06 |
| Eagle, indoor, 1 | 0.90 | 0.36 | 0.10 |
| Eagle, indoor, 2 (short) | 0.26 | 0.63 | 0.16 |
| Eagle, 3-minute test scan (crosses sloping ground) | 0.90 | 0.86 | 0.50 |
| Eagle, 4.5-minute scan | 0.12 | 0.16 | 0.09 |
| Eagle, 9.5-minute scan | 0.24 | 0.14 | 0.18 |
| Eagle, 1.6-minute scan | 0.13 | 0.11 | 0.29 |

Windows only: `tools/build_rcs_export.py` publishes straight into `bin/`. Defender stops a fresh unsigned exe in
`build/native/` even from being copied.

Mac test:
1. Build `rcs_export` again and run `pytest tests/test_levelling.py` (14 tests, none skipped).
2. Process one capture. The window does not say "Check the floor", and in the cloud the floor lies at Z = 0.
- [ ] Checked on the Mac:

## 2026-12-30 · Raven scans, also straight from the scanner's SD card

**1. Raven support** (`rawlidarprocessor/pipeline.py`, `raven_app/eagle_cameras.py`, `raven_app/eagle_photos.py`)
- The scanner is told by the laser recording's topics (map settings: `FAST-LIVO2/config/raven.yaml` or `eagle.yaml`) and by
  the cameras in `calib.json` (`scanner_cameras`). Nothing to choose. Any other set of cameras stops with a clear message.
- The Raven has one camera, mounted on its side. Its photos are stored a quarter turn clockwise from the upright picture
  that `calib.json` describes: `RAVEN_ROTATIONS`, and `load_calibration` now takes 90 as well as 180.
- Its photo time stamps are right (2 ms measured, against 91 ms on the Eagle), so 0 is used where the photos do not tell.
- Points are kept up to 70 m, as for the Eagle (`MAP_RANGE_M`); `raven.yaml` itself does not say, and the engine's default is 32 m.
- The colour time window is 20 s for a Raven while the setting is at its default of 6 s (`RAVEN_TIME_WINDOW_S`). The hover box says so.

**2. Scans from the card** (`rawlidarprocessor/raven_card.py`, new; `gui.py`, `batch.py`, `pipeline.py`, `__main__.py`)
- The Raven's SD card is ext4, which neither Windows nor macOS reads. `raven_card.py` reads it without a driver or administrator
  rights, never writes to it, and uses the standard library only.
- The window looks every 3 s. With a card in a reader a row appears under the captures: which drive, how many scans, **Use scans…**
  (hover box: what it does, that Windows' offer to format must be refused, time and disk space). File menu: the same.
- Start copies the scan to `NAME.work/scan/` first. The card can then be taken out, and a later run uses that copy.
- A path on the card looks like `F:\data\NAME`. The command line takes that or the drive.
- A card taken out while the Raven was still on, and a recording that was never finished, are both said in plain words.

Measured on Windows (8 cores, 4 GB NVIDIA GPU), a 5-minute Raven scan of 47.1 M points, straight from the card to .e57 and .rcs:

| | 6 s window | 20 s window |
|---|---|---|
| Colour | 70 s | 120 s |
| Points coloured | 76% | 96% |
| In all | 187 s, from a folder | 244 s, with 15 s copying from the card |

Not compared with RayStudio yet.

Files: also `tests/test_raven_card.py` (new, on small made-up cards) and one message in `tests/test_rawlidarprocessor_gui.py`.

**To do on the Mac**
- [ ] Process a Raven capture folder. The colours should sit on the surfaces, and about 96% of the points should have one.
- [ ] An Eagle scan gives the same result as before.
- [ ] The card row and the File menu entry do not show on the Mac: `raven_card.cards()` returns nothing there. To port it, `Card` can open
  `/dev/rdiskN` the same way, but macOS asks for an administrator to read a raw disk.
- [ ] `pytest tests/test_raven_card.py`: the tests with a drive letter are skipped on the Mac.

## 2026-12-23 · Scans of any length are coloured on a 4 GB graphics card; the window fits a laptop screen

**1. Colouring in parts** (`raven_app/vulkan_engine.py`: `time_slices`, `colorize_scan`; `raven_app/eagle_cameras.py`)
- The 9.5-minute scan (97.0 M points) stopped at the colour step with `Vulkan error -2`: out of graphics memory. The
  colour program keeps the whole cloud there, 52 bytes a point, 5 GB for this scan.
- A photo only colours points scanned within 6 s of it, so a scan of more than 16 M points (`SLICE_POINTS`) is now
  coloured in parts, one job after another. Each part is loaded with the 12 s of points before and after it, and all
  parts share one origin and one start time. The progress line says `Colouring the points, part 2 of 8`.
- The colours are the same to the last bit: 0 of 23.3 M points differ on the 3-minute scan (2 parts) and 0 of
  17.3 M on the 1.6-minute scan, cut into 8 parts for the test.
- The job file and both colour programs are unchanged. Nothing has to be built again.

**2. The window** (`rawlidarprocessor/gui.py`)
- It needed 910 pixels plus the title bar. A 1080-line laptop screen at 125% has 816, so Start and Cancel were below the
  edge. It now opens as high as the sections need, at most as high as the screen, and always entirely on it.
- The sections are on a page that scrolls when there is no room for all of them (a batch list, large text). Show in
  Explorer / Finder, Cancel and Start are below that page and always in view.
- Output formats has three columns (was two), Files written may get as low as 70 pixels (was 130) and takes whatever height
  is left. The narrower margins inside the sections are for Windows only.
- The mouse wheel no longer changes a drop-down under the pointer; it scrolls the page.
- No new option, so no new hover box.

Files: also `tests/test_eagle_photos.py` (two tests, `long_scan`) and `tests/test_rawlidarprocessor_gui.py` (three).

Measured on Windows (8 cores, 64 GB of RAM, 4 GB NVIDIA GPU):

| | 3-minute scan, in one go | the same, 2 parts | 9.5-minute scan, 8 parts |
|---|---|---|---|
| Points in the map | 23.3 M | 23.3 M | 97.0 M |
| Colouring the points | 142 s | 157 s | 547 s |
| Peak graphics memory, whole card | 1.9 GB | 1.5 GB | 2.3 GB |
| Points with a colour | 99.98% | 99.98% | 99.98% |

- The points loaded twice cost time: about a tenth on a scan just over the limit.
- 9.5-minute scan with everything on, every point kept: 220 s for the map and 1,867 s for the rest (smoothing 1,053 s), 35
  minutes together; RayStudio took 89 on the same PC. 96,436,478 points written, peak memory 7.4 GB. The two figures
  are from two runs: the first stopped at the colour step, the second carried on from its map.

Mac test:
1. `python -m pytest tests/test_eagle_photos.py tests/test_rawlidarprocessor_gui.py`.
   `test_a_long_scan_gets_the_same_colours_in_parts` runs the Metal program and must not be skipped.
2. Process the 3.3-minute and the 9.5-minute test scans again. `color.colorize_seconds` should be at most a tenth higher
   than before, and `colored.ply` in the work folder the same file as before, byte for byte.
3. Open the window: nothing cut off, the three format columns line up, and it looks right with a batch list and when made
   as low as it goes.
- [x] Checked on the Mac: 2026-12-24, 8 cores, 16 GB of RAM.
  - Tests: all 32 passed; `test_a_long_scan_gets_the_same_colours_in_parts` ran the Metal program.
  - Colours: `colored.ply` from the version before and from this one is the same file, byte for byte, on the 3.3-minute scan
    (35.8 M points, 3 parts) and the 9.5-minute scan (97.0 M, 8 parts). With all clean-up on but no thinning, the RCS files
    are also the same as those of 2026-12-22, and the E57 files differ only in the two random IDs each file gets.
  - Time of the colour step, both versions run in turn on the same map, two rounds, other programs running:

    | | Version before | This version |
    |---|---|---|
    | 3.3-minute scan | 34.1 s, 30.4 s | 31.5 s, 34.2 s |
    | 9.5-minute scan | 97.0 s, 97.4 s | 101.4 s, 101.0 s |

    So 2% and 4% longer on average. The full runs of the day took longer than on 2026-12-22 (193 and 597 s against 147 and 465 s)
    because the computer was busy: the map and the clean-up, which did not change, were slower too.
  - Window: native look, nothing cut off, the three format columns line up, and the buttons stay in view as low as it goes.
    One difference: when a batch list appears, the window used to grow by about 100 pixels; now it keeps its height and the page
    scrolls, also on a screen with room to spare.

## 2026-12-22 · Better colours and surfaces, 70 m range, much faster (made on the Mac, to check on Windows)

The three scans that were also processed with RayStudio showed where this app was weaker: 9 to 12% of the points had
no colour, colours were less crisp, surfaces close up were thinner in points, and people walking by left traces. All
four are fixed, and a whole run takes a quarter to a third of the time. Colouring takes longer, because it measures the
camera clocks and the brightness of the photos first. No setting has to change, and saved settings keep working.

**1. Colours** (`raven_app/eagle_photos.py`, `eagle_cameras.py`, `vulkan_engine.py`, both colorizers)
- The scanner stamps its photos too early, by whole camera frames of 91 ms: usually one, on some recordings none or
  two for one camera. At walking pace that shifts colours by 10 to 20 cm. The delay is now measured per camera from
  the photos themselves (`report.color.camera_clock_ms`).
- The four cameras expose independently. Each photo gets a brightness correction from what it shares with others.
- New job kind `RVS1..6`: photos taken close to the moment of the laser hit count most (nobody has walked in between),
  steady photos count more than blurred ones, burnt-out pixels and glare (one channel near the top, another at zero)
  are used last, and a point that every photo seems to hide only because its surface slopes gets a second chance
  instead of staying grey.
- **The person with the scanner is kept out of the colours.** They are in most photos, but the laser drops everything
  nearer than about 0.8 m, so hair and clothes ended up as dark dots on the walls behind. Each photo is now judged in
  32 x 24 cells (`eagle_photos.compare_photos`). A cell is not trusted when next to no laser returns came from there
  within a second of the photo, or when over 35% of the points in it look different in the other photos. The same
  test catches passers-by and the surroundings of glare. Such cells still colour what nothing else saw. In the job
  file they follow each photo's rank and time scale as 24 `uint32` (one per row, bit = column), and the camera block
  of the Vulkan program grew from 816 to 912 bytes. `report.color.photo_area_covered` is the share of the photos'
  area that is not trusted.
- **The committed `.spv` files are compiled from the new shaders** with `tools/compile_shaders.py`, which uses the
  compiler inside PyQt6's Qt, so no Vulkan SDK is needed. The old shaders compiled this way gave the committed files
  back, instruction for instruction. `tests/test_vulkan_shaders.py` (Mac only) fails when they fall behind the sources.
- Photos are read with `np.fromfile` and `cv2.imdecode`, because `cv2.imread` cannot open folders with an umlaut on
  Windows. `requirements.txt` now asks for SciPy 1.12 or later.
- The Windows shaders were run on the Mac's GPU, translated to Metal by the same Qt library: the colorizer tests pass,
  and on a real scan of 17 M points 99.994% of the colours were within one level (of 255) of the Mac program's.
  What is untested is the Vulkan program around them (`native/vulkan_colorizer/src/main.cpp`). For that,
  `test_the_whole_colour_step` in `tests/test_eagle_photos.py` colours a made-up room with the real program, whichever
  the computer has, and compares the result with the colours the room was given.

**2. Clean-up** (`native/cloud_refine/main.cpp`, new; `rawlidarprocessor/refine.py` now only calls it)
- One C++ program without libraries does the steam, moving-things and noise filters, smoothing and thinning. Steam
  and light noise remove the same points as before; standard and strong noise the same strays and nearly the same clumps.
- **Moving things** (new, off by default, `--moving-filter standard`, hover box): removes people who walked by. A spot
  is cleared when laser beams ended there at one time and went straight through at another. Within 10 m of the scanner.
  Small groups of such spots also turn up on fixed things, so they only count when at least 10,000 beams would have ended
  in them, had the thing still been there.
- **Smoothing** is new. Every point goes onto surfaces fitted to all measured points around it at four sizes (2.5 to
  14 cm radius), and the largest that agrees with the smaller ones is used. On simulated scans of known shapes the
  error that is left is about half of the old version's or less on walls, edges, 2 cm steps and pipes from 6 cm across, a
  twentieth on 2.5 cm panels, and the same on 3 cm pipes and cables. Standard moves points up to 2.5 cm (before: 2 cm).
- **Loose points** (with the noise filter and standard or strong smoothing): what lies over 2.5 cm from its surface, with
  almost nothing within 2.5 cm but over 200 times as much in the 15 cm block around it, is dropped (on a wall it is 11
  times, on a 5 mm cable in front of one about 100). Most were measured from far away. On three scans that was 0.25 to
  0.27% of the points; RayStudio's clouds had something in the same spot for a fifth of them.
- Thinning has a new size, 0.3 cm. After smoothing it uses the same cubes as before smoothing: with others, points shared
  cubes and left gaps, up to a fifth of the points in a test on flat walls.

**3. Map** (`FAST-LIVO2/`, `native/main.cpp`, `native/native_runtime.h`, `raven_app/bag_io.py`)
- The saved map reaches 70 m instead of 32 m (`pcd_save: max_range` in `eagle.yaml`). The estimator still uses 32 m, so
  the path is the same to the last digit.
- Scans are read without building one Python object per point, short loops use `parallel_loop.h` instead of OpenMP, and
  the map goes to disk scan by scan (`all_raw_points.pcd.part` until it is complete) instead of staying in memory.

**4. Loop closure** (`raven_app/slam_refinement*.py`, `pipeline.close_loops`): drift is measured first, which takes
seconds. The long refinement runs only when there is drift to correct (`"status": "no_drift"` otherwise).

**5. Disk space** (`pipeline.py`: `check_space`, `export`): results are larger now, and a full disk used to show only at
the very end. A run that cannot fit now stops early and says how much room it needs: before it starts when not even a low
guess from the size of the recording fits, and otherwise as soon as the map is built and the number of points is known. On
four real runs that second figure was 4 to 10% below what they used, so it does not stop a run that would fit. When
writing a file fails or is cancelled, the half-written file is deleted. Tests in `tests/test_rawlidarprocessor_batch.py`.

**6. Several scans at once** (`batch.py`): the memory a scan needs is now judged from the size of its recording (3 GB, and
2 GB for every GB in the `LIDAR_*.bag` files). One that does not fit beside those already running waits, and a shorter one
may go first. On a computer with 16 GB, two 4.5-minute scans still run side by side and a 9.5-minute scan runs alone; with
64 GB nothing changes.

Other files: `settings.py`, `__main__.py`, `gui.py`, `pipeline.py`, `native/CMakeLists.txt`, `tools/build_mac.sh`,
`tools/build_windows.ps1` (builds `cloud_refine`, 8 smoke checks instead of 7), `tests/`.

Measured on the Mac (8 cores, 16 GB of RAM), everything on (loop closure, steam and moving-things standard, noise
light, smoothing standard), every point kept, E57 + RCS, while other programs used one to two of the eight cores:

| | 1.6-minute scan | 3.3-minute scan | 9.5-minute scan |
|---|---|---|---|
| Points in the map | 17.3 M | 35.8 M | 97.0 M |
| Map | 14 s | 20 s | 44 s |
| Loop closure (measures the drift, finds none) | 2 s | 4 s | 12 s |
| Colour | 21 s | 42 s | 121 s |
| Clean-up, mostly smoothing | 30 s | 60 s | 235 s |
| E57 and RCS | 10 s | 20 s | 49 s |
| Whole run | 78 s | 148 s | 465 s |
| Whole run, other programs using 3 to 4 cores | 130 s | 204 s | 634 s |
| Version before, one point per 2 cm | 230 s | 668 s | 1757 s |
| Peak memory | 5.1 GB | 5.0 GB | 7.1 GB |
| Points with a colour | 99.96% | 99.97% | 99.98% |

Windows test:
1. Run `tools\build_windows.ps1`. New program `cloud_refine.exe`; the smoke test has 8 checks. It is the first time
   Visual Studio compiles `cloud_refine`, `parallel_loop.h` and the RVS part of `vulkan_colorizer`. An older `.venv` may
   need `pip install -r requirements.txt` again (SciPy 1.12).
2. `python -m pytest tests/test_rawlidarprocessor_refine.py tests/test_rawlidarprocessor_gui.py
   tests/test_rawlidarprocessor_batch.py tests/test_eagle_livox.py tests/test_eagle_photos.py
   tests/test_refinement_convergence_fallback.py`. None of `test_the_whole_colour_step` may be skipped: a skip means that the
   Vulkan program was not found or found no graphics chip.
3. Process the 3-minute test scan without options. Expect `color.colored_fraction` above 0.99 (it was 0.89), four
   `measured` cameras in `color.camera_clock_found`, and sharper colours: compare a sign or a door frame with the old cloud.
4. Process it again with `--loop-closure --moving-filter standard --noise-filter light --smooth standard`. The report's
   `refine` part lists `moving_points`; `loop_closure.status` is `no_drift` after a few seconds.
5. Open the window: Options has a new choice, Moving things, with a hover box; four rows of two choices; no label cut off.
6. Watch the memory while the map is built: it should stay under 2 GB, however long the scan is.
- [x] Checked on Windows: 2026-12-23, Windows 11, 8-core laptop, 64 GB of RAM, 4 GB NVIDIA GPU.
  - Build: 8 of 8 smoke checks. Tests: all passed, `test_the_whole_colour_step` ran on the Vulkan program.
  - 3-minute scan without options: 23,317,820 points as on the Mac, 99.98% with a colour (89% before), four clocks
    `measured`, and a sign and door frames sharper than in the old cloud. 349 s; the version of 12-16 took 308 s.
  - All clean-up options: `no_drift`, and `moving_points` in the report. Peak memory of the map step 747 MB on the 9.5-minute scan.
  - The 9.5-minute scan did not get through the colour step, and the window was too high for the laptop's screen. Both are
    fixed in the entry of 2026-12-23.

## 2026-12-22 · Steam filter (made on the Mac, to check on Windows)

What: a new clean-up option, off by default, that runs before the noise filter. For the 30 cm block around each
point it takes the mean laser intensity and the largest number of separate seconds in which any 10 cm cube there
was hit. The point goes when the mean is under 6 (of 255) and that number is at most 3 (gentle) or 5 (standard).
Intensity and time come from the map the cloud was coloured from (`pcd/all_raw_points.pcd`, `scan_ranges.csv`);
if the two do not match point for point the run stops with a message.

Files: `refine.py` (`drop_steam`), `settings.py` (`steam_filter`), `pipeline.py`, `__main__.py` (`--steam-filter
LEVEL`), `gui.py` (row with hover box), `tests/test_rawlidarprocessor_refine.py`.

Measured on the Mac, 9.5-minute scan with a steam plume over a yard, 97 M points:
- Standard removed 99% of the plume, gentle 93%. Trees and wires behind the fence lost 6.0% and 2.5%, the building
  under 0.1%. The noise filter alone took 41% (light), 75% (standard) and 97% (strong) of the plume, and strong
  took 31% of the trees and wires near it.
- Tuned on this one plume. Two scans without a known plume lost 0.5% and 0.1% of their points at standard.
- Exported with `--steam-filter standard --noise-filter light --thin 2 --smooth standard` against the same run without
  the steam filter: plume points -99.5%, trees and wires -8.3%, building -0.14%, yard -0.21%, far walls -0.33%.
  A small wisp low over the yard stayed.
- The filter took 23 s; the whole run peaked at 8.8 GB.

Windows test:
1. `python -m pytest tests/test_rawlidarprocessor_refine.py tests/test_rawlidarprocessor_gui.py`
2. Open the window: Options now shows two choices per row, so the window is shorter than before. Steam filter has
   a hover box, and no label is cut off.
3. Run a capture with `--steam-filter standard`; the report's `refine` part lists `steam_points`. This also checks
   that the Vulkan colour step keeps the points in map order.
- [x] Checked on Windows: 2026-12-23. Tests passed, hover box there and nothing cut off. `steam_points` 91,038 on the
  1.6-minute scan and 225,308 on the 9.5-minute scan at standard; colours are in map order.

## 2026-12-22 · Noise filter and smoothing levels (made on the Mac, to check on Windows)

What:
- **Noise filter** (new, off by default): light, standard, strong. Counts the points in the 15 cm block around
  each point and drops those with fewer than 2, 5 or 15 others; standard and strong also drop free-floating
  clumps under 50 or 500 points. Runs before thinning. Light follows RayStudio, which dropped every point with
  no neighbour within 10 cm.
- **Smoothing** is now a level instead of a tick: gentle (what the tick did, unchanged), standard, strong.
  Standard and strong fit second-order surfaces to averaged support points, so pipes keep their radius.
  A saved tick becomes gentle; `--smooth` without a level still means gentle.

Files: `refine.py`, `settings.py` (`noise_filter`, `smooth` is now text), `pipeline.py`, `__main__.py`
(`--noise-filter LEVEL`, `--smooth [LEVEL]`), `gui.py` (three rows with hover boxes), `tests/test_rawlidarprocessor_refine.py`.

Measured on the Mac:
(8 cores, 16 GB of RAM)
- 3-minute scan, 23.2 M points: light, standard and strong noise filter remove 0.4%, 0.9% and 2.5% of the points.
- Surface noise there (sigma over 48 neighbours, every cloud thinned to 1 cm, median): 10.5 mm raw, 5.3 mm with
  `--noise-filter light --thin 1 --smooth standard`; RayStudio goes from 11.0 to 6.8 mm.
- Clean-up time: 63 s for that run, 101 s for light + standard on 49 M points without thinning. Peak memory 5.7 GB.
- Simulated pipes with 8 mm noise: standard keeps the radius within 2 mm from 10 cm diameter up, strong within 4 mm.
  At 6 cm diameter the radius shrinks by 7 mm (standard) and 17 mm (strong).

Windows test:
1. `python -m pytest tests/test_rawlidarprocessor_refine.py tests/test_rawlidarprocessor_gui.py`
2. Open the window: Options has Noise filter, Thinning and Smoothing rows, each with a hover box, and the window
   still fits the screen (it is two rows taller).
3. Run a capture with `--noise-filter light --thin 1 --smooth standard` and compare with the figures above.
- [x] Checked on Windows: 2026-12-23. Tests passed, hover boxes there. The window did not fit a laptop screen; it does since the
  entry of 2026-12-23. 3-minute scan with `--noise-filter light --thin 1 --smooth standard`: 23.3 M points, 0.5% removed as stray,
  12.4 M written, clean-up 91 s. Surface noise was not measured again.

## 2026-12-17 · Thinning and smoothing (new feature, off by default)

What: two RayStudio-style clean-up options, run between colouring and export (inside the "Writing point clouds"
stage, so the four stage boxes are unchanged).
- **Thinning** keeps one measured point per cube of 0.5, 1, 2, 3 or 5 cm (the one nearest the cube's centre).
  Points are not averaged, so colours are unchanged. Default: off (keep every point).
- **Smoothing** fits planes over about 10 cm on a 2.5 cm support cloud and moves each point onto its nearby
  planes, only where they are flat, by at most 2 cm. Default: off.

Files: `rawlidarprocessor/refine.py` (new), `settings.py` (`thin_spacing_cm`, `smooth`, `THIN_CHOICES_CM`),
`pipeline.py` (`run()` calls `refine.refine()` into `work/refined.ply` when either is on; report key `refine`),
`__main__.py` (`--thin CM`, `--smooth`), `gui.py` (Thinning row in Options with a hover box on the drop-down, its
label and the check box), `tests/test_rawlidarprocessor_refine.py` (new). Uses numpy and scipy (`cKDTree`),
both already in requirements.

Measured on Windows (two test captures):
- 510 capture, 49.0 M points: 1 cm keeps 37.3 M, 2 cm keeps 22.6 M (RayStudio's cloud: 17.9 M). Thinning 33 s.
  Smoothing 37 M points 170 s. Surface noise (sigma over 48 neighbours) p25 / median 8.4 / 12.0 mm before,
  3.4 / 8.3 mm after; RayStudio's own cloud 1.3 / 3.6 mm.
- 036 capture with `--thin 2 --smooth`: 23.2 M to 9.4 M points, refine 64 s, whole run 192 s with the map
  reused; RCS 485 MB to 200 MB.
- Slices before and after: `test-runs/smooth-slice.png` (a wall) and `smooth-slice-busy.png` (round equipment)
  in the Windows test folder; walls thinner, curves and small parts kept.

Mac test:
1. `python -m pytest tests/test_rawlidarprocessor_refine.py tests/test_rawlidarprocessor_gui.py`
2. Open the window: the Options section shows "Thinning: Off: keep every point" and an unticked
   "Smooth flat surfaces"; hovering either shows its box. Settings from before the change load with both off.
3. Run a capture with `--thin 2 --smooth` and compare point count, time and the report's `refine` block with
   the figures above. Smoothing is CPU-only (scipy uses all cores); expect it to be faster on Apple silicon.
- [x] Checked on the Mac: 2026-12-24, with the options as they are now (levels instead of a tick, clean-up in C++).
  Tests passed; both off by default and with a settings file from before; hover boxes there. `--thin 2 --smooth standard` on the
  3.3-minute scan: 35.8 M to 7.4 M points, clean-up 27.5 s, RCS 164 MB. The two scans measured above were not run again.

## 2026-12-17 · Windows window drawn like the Mac (Windows only)

What: on Windows and Linux the app uses Qt's Fusion style with a macOS-like palette and style sheet, so it looks
like the Mac window. `gui.mac_form()` lays the Options and Settings forms out the way macOS does. Both are skipped
on macOS (`sys.platform == 'darwin'`).

Files: `rawlidarprocessor/mac_look.py`, `rawlidarprocessor/theme/*.svg`, `gui.py` (`mac_form`, `main()`).
Commit dbad429.

Mac test: open the window and check it looks exactly as before (native Aqua, no Fusion).
- [x] Checked on the Mac: 2026-12-24. Native macOS style, no Fusion.

## 2026-12-17 · Launchers on the Windows PC (Windows only, nothing to port)

The Field Capture Dashboard button and the desktop shortcut run `.venv\Scripts\pythonw.exe -m rawlidarprocessor`.
`lidarcamera360.py gui` opens upstream's LidarCamera360 window, not this app. On the Mac, check that the app's
launcher also runs `-m rawlidarprocessor`.
- [x] Checked on the Mac: 2026-12-24. The app made by `tools/make_mac_app.py` runs `-m rawlidarprocessor`.

## 2026-12-16 · First Windows build (8523c76)

Changes that also run on the Mac:
- `raven_app/vulkan_engine.py` `get_vulkan_bin()` now looks in `bin/` before `build/`. On the Mac this means a
  packaged `bin/vulkan_colorizer` wins over a fresh build in `build/`; after rebuilding, copy it to `bin/` or the
  old one is used.
- `raven_app/eagle_cameras.py` and `native/prepare_sources.py` read and write text as UTF-8 explicitly (no change
  on the Mac, where UTF-8 is already the default).
- `native/vulkan_colorizer/CMakeLists.txt`: option `RAVEN_VULKAN_PREBUILT_SHADERS` (default OFF, so the Mac build
  still compiles shaders with glslc).
- `tools/vcpkg-overlays/eigen3` pins Eigen 3.4.1 for vcpkg; the Mac build uses Homebrew, so no change.

Mac test: `tools/build_mac.sh` (or the usual build) still passes its smoke test; process one capture.
- [x] Checked on the Mac: 2026-12-24. `tools/build_mac.sh` passes its smoke test, and two scans were processed with that build.
  There is no `bin/` folder in the Mac checkout, so the fresh build is the one in use.
