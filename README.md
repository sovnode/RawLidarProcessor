# RawLidarProcessor

RawLidarProcessor is a desktop app and command-line tool that turns a raw **3DMakerPro Eagle Max**
or **Raven** capture folder into coloured point clouds, without the vendor's RayStudio. A capture folder is
what the scanner records: `LIDAR_*.bag`, `IMAGE_*.bag` and `calibration/calib.json`.

It runs in three steps:

1. **SLAM:** the native FAST-LIVO2 engine (`fastlivo2`, a separate GPL-2.0 program) builds the map
   from the LiDAR and IMU. Loop closure is optional.
2. **Colour:** each point takes its colour from the scanner's built-in fisheye cameras (four on the Eagle Max, one on the Raven), only
   from frames taken near the time the point was scanned. The delay of each camera's clock and the
   brightness of each photo are measured from the photos first, and so are the parts of a photo
   where someone stands in the way, usually the person carrying the scanner: those are not used
   where another photo saw the same spot. This runs on the GPU: Metal (`metal_colorizer`) on a Mac,
   Vulkan (`vulkan_colorizer`) on Windows.
3. **Export:** `rcs_export`, a headless build of the Ray2RCS engine (MIT), writes the chosen
   formats.

**Output formats:** E57 and RCS (Autodesk ReCap / AutoCAD) by default. LAS, PLY, PCD, PTS and XYZ
can be turned on. Every run also writes `NAME.report.json` (point count, share of points
coloured, times, files written). Its working files (map, camera frames, coloured cloud) stay in
`NAME.work/` for a fast re-export.

**Defaults** (saved per user and changed in the window; the command line overrides them for one
run): E57 + RCS, metres, origin at the lower-left corner, floor levelled, walls squared, normals
on, loop closure off, no clean-up, 6 s colour time window (20 s for a Raven), all CPU cores, working files kept.

| Platform | Status |
|---|---|
| macOS, Apple Silicon | Working. A 3-minute scan was processed in about 90 s on an 8-core Mac with 16 GB of RAM. |
| Windows 10/11 x64 | Working. Built from source on Windows 11 (Visual Studio 2026, no Vulkan SDK needed). On an 8-core laptop with a 4 GB NVIDIA GPU a 3-minute scan was processed in about 6 min, and the 9.5-minute, 97-million-point scan with all clean-up in about 35 min, against 89 min in RayStudio on the same PC. |

### Straight from a Raven's SD card (Windows)

The Raven formats its SD card as ext4, which Windows cannot read: it offers to format the card, which would erase
the scans, so choose **Cancel**. RawLidarProcessor reads the card itself. Put it in a card reader, and the window shows the card
with **Use scans…** beside it. Pick the scans and the output folder, then click Start. The scan is copied
to the working files first (about 20 seconds for a 5-minute scan), after which the card can be taken out. Nothing on the card is
changed, and no driver or administrator rights are needed.

On the command line, give the card's drive for every scan on it, or one scan as `F:\data\NAME`.

The Raven has one camera instead of four, so a surface is often photographed later than it is scanned. That is why its
colour time window is 20 s unless it is changed: on a 5-minute scan that coloured 96% of the points, against 76% with 6 s.

### Several captures at once

In the window, choose or drop a folder that holds several capture folders, drop several capture
folders, or click **Add…** to add more. They appear as a list showing each capture's status,
stage and time. Folders that are not complete captures are marked and reported but not processed.
**Start** processes the whole list into the output folder, with the same file names as for a
single capture, plus a `batch-<date>-<time>.report.json` summary. **Cancel** stops every capture.
A capture that fails does not stop the others.

**More settings… → Several captures** chooses *Automatic* (the default: two at once on a computer
with at least 8 cores and 16 GB of RAM, otherwise one at a time), *One at a time*, or *Up to N at
once*. Only one capture uses the GPU for colouring at a time, and a long scan that does not fit in
the memory beside another one waits until it has room. On an 8-core Mac with 16 GB of RAM, a 3-minute
and a 4.5-minute scan took 3.9 minutes together instead of 4.9 minutes one after the other.

On the command line, give several capture folders, or a folder holding capture folders, before
the output folder:

```bash
.venv/bin/python -m rawlidarprocessor CAPTURES_FOLDER OUTPUT_FOLDER --jobs auto   # or --jobs 1, --jobs 2
```

### Cleaning up the cloud

Five options clean the coloured cloud before it is written. All are off by default, so the
output is every point as the scanner measured it.

| Option | Command line | What it does |
|---|---|---|
| Steam filter | `--steam-filter gentle`, `standard` | Removes steam plumes, and may help with smoke and dust: points whose surroundings return almost no laser light and were hit during a few seconds only. On one test plume gentle removed 93% and standard 99%. It can also remove the far ends of overhead wires, thin distant treetops, and other dim things passed only briefly. |
| Moving things | `--moving-filter standard` | Removes people who walked by, and things that moved during the scan: laser beams ended there at one time and went straight through at another. Works within 10 m of the scanner. Someone who stayed in one spot for the whole scan stays in the cloud. |
| Noise filter | `--noise-filter light`, `standard`, `strong` | Removes stray points hanging in the air. Light drops only points with next to nothing around them, as RayStudio does. With standard or strong smoothing, every level also drops loose points a few centimetres beside a densely scanned surface. Standard and strong also drop loose groups and small floating clumps; strong can remove real but sparsely scanned things, such as distant wires. |
| Thinning | `--thin CM` (0.3, 0.5, 1, 2, 3 or 5) | Keeps one measured point per cube of that size. |
| Smoothing | `--smooth gentle`, `standard`, `strong` | Moves each point onto the surface around it, and keeps edges, corners and both faces of thin panels. Gentle averages over up to 9 cm, standard over up to 28 cm where the surface allows it, strong over wide areas everywhere: it gives the flattest walls, but can soften steps of 2 cm or less. |

Leave smoothing off when the raw measurements matter, for example to check flatness or deflection.
Gentle moves points by up to 2 cm, standard by up to 2.5 cm, strong by up to 3 cm.

### Compared with RayStudio

RayStudio, the scanner vendor's own software, currently runs only on Windows. RawLidarProcessor
runs on macOS and Windows (see the status table above).

Three test scans went through both programs with comparable steps: map, loop closure, colour,
filtering, smoothing and normals. RawLidarProcessor ran with `--loop-closure --steam-filter standard
--moving-filter standard --noise-filter light --smooth standard`, kept every point, and also wrote
the E57 and RCS files:

| Time from capture folder to finished files | 1.6-minute scan | 3.3-minute scan | 9.5-minute scan |
|---|---|---|---|
| RayStudio (8-core Windows laptop, 64 GB of RAM) | 19 min | 34 min | 89 min |
| RawLidarProcessor (8-core Mac, 16 GB of RAM) | 1.3 min | 2.5 min | 7.7 min |
| | 14 times faster | 14 times faster | 11 times faster |

| Finished cloud, RayStudio / RawLidarProcessor | 1.6-minute scan | 3.3-minute scan | 9.5-minute scan |
|---|---|---|---|
| Points, millions | 6.3 / 17.1 | 12.8 / 35.6 | 35.8 / 96.4 |
| Points within 5 cm of a spot, up to 2 m from the walking path | 412 / 493 | 312 / 575 | 318 / 714 |
| The same, 2 to 4 m from it | 62 / 230 | 42 / 163 | 80 / 440 |
| Scatter of the points across a surface there | 4.6 / 1.6 mm | 4.4 / 2.8 mm | 4.6 / 2.6 mm |
| Stray points | 3.6% / 0.5% | 1.0% / 0.3% | 0.4% / 0.2% |
| Agreement of fine colour detail with the sharpest photos (1 = the same) | 0.49 / 0.61 | 0.58 / 0.74 | 0.44 / 0.70 |

In RawLidarProcessor's clouds 99.96 to 99.98% of the points have a colour. The two programs place
surfaces within about 1 cm of each other in a typical 5 m square. In one outdoor stretch of the
longest scan they are about 30 cm apart.

Read these numbers with care:

- The two programs ran on different computers, so the times compare complete setups. RayStudio
  processed each scan once. RawLidarProcessor was timed while other programs used between one and
  two of the eight cores; while they used three to four, the same scans took 2.2, 3.4 and 10.6 minutes.
- The measurements were made for this project, not by an independent party, on three scans from one
  scanner.
- RayStudio ran with its thinning setting "Performance"; another setting may keep more points. It also
  wrote a COLMAP export.
- The loop closure and clean-up options used here are off by default. Without them a run is shorter,
  and the points stay exactly as measured.

Colouring from an Insta360 X6 mounted on the scanner is planned, not built (see
[docs/INSTA360.md](docs/INSTA360.md)).

### Quick start

macOS (details in [docs/BUILD-MAC.md](docs/BUILD-MAC.md)):

```bash
brew install cmake ninja eigen yaml-cpp libomp boost flann libusb uv dotnet
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt PyQt6 pytest
tools/build_mac.sh
.venv/bin/python tools/build_rcs_export.py
.venv/bin/python -m rawlidarprocessor CAPTURE_FOLDER OUTPUT_FOLDER     # command line
.venv/bin/python -m rawlidarprocessor                                  # window
```

Windows (details, expected output and troubleshooting in [docs/BUILD-WINDOWS.md](docs/BUILD-WINDOWS.md)):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1 -CheckOnly
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1
.venv\Scripts\python.exe -m rawlidarprocessor CAPTURE_FOLDER OUTPUT_FOLDER
.venv\Scripts\python.exe -m rawlidarprocessor
```

### Documentation

- [docs/BUILD-MAC.md](docs/BUILD-MAC.md): building and running on a Mac
- [docs/BUILD-WINDOWS.md](docs/BUILD-WINDOWS.md): building on Windows, verifying on a capture, untested assumptions
- [docs/MAC-PORT-LOG.md](docs/MAC-PORT-LOG.md): changes made on Windows, to bring to and test on the Mac
- [docs/INSTA360.md](docs/INSTA360.md): plan for colouring from Insta360 X6 video
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md): licenses of FAST-LIVO2, Ray2RCS, .NET, PyQt6 and the rest

The RawLidarProcessor code is in `rawlidarprocessor/`, `raven_app/eagle_cameras.py`,
`native/metal_colorizer/`, `native/rcs_export/` and the build scripts in `tools/`. Everything else
comes from LidarCamera360.

---
## Upstream project

RawLidarProcessor is built on [LidarCamera360](https://github.com/Everton-Braz/LidarCamera360)
(MIT), which provides the SLAM integration, the Vulkan colorizer, the bag readers and the
calibration tools used here. See that project for its own documentation.
