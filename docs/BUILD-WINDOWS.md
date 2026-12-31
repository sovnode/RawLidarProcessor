# Building RawLidarProcessor on Windows

Written for someone (or a Claude Code session) on a Windows 10/11 x64 PC with no other context.
Follow the steps in order. Each step says what you should see. **First run on Windows on
2026-12-16** (Windows 11, Visual Studio 2026, NVIDIA GPU): the build and all 7 smoke checks
passed, and the two test scans matched RayStudio's clouds to about 1.5 cm (median).
See "Without the Vulkan SDK" below for what that PC needed. Items in the "Untested on Windows"
list at the end that were not part of that run are still unchecked.

**Before you commit anything from this PC,** follow "No personal information in this repository" in
[CLAUDE.md](../CLAUDE.md): set the public git identity in this clone first.

## What gets built

RawLidarProcessor turns a 3DMakerPro Eagle Max capture folder (`LIDAR_*.bag`, `IMAGE_*.bag`,
`calibration/calib.json`) into coloured point clouds (E57 and RCS by default). It needs four things:

| Piece | What it is | Built from | Lands in |
|---|---|---|---|
| Python environment | Python 3.12 with `requirements.txt`, PyQt6, the desktop UI's widget packages (PyQt6-Fluent-Widgets, PyQt6-Frameless-Window) and pytest | `.venv` | `.venv\Scripts\python.exe` |
| `fastlivo2.exe` | FAST-LIVO2 SLAM engine (GPL-2.0, separate program) | `native/` (CMake, vcpkg) | `build\native\Release\`, copied to `bin\` |
| `vulkan_colorizer.exe` | GPU colouring from the scanner's four cameras | `native/vulkan_colorizer/` | `build\native\vulkan_colorizer\Release\`, copied to `bin\` (shaders to `bin\shaders\`) |
| `rcs_export.exe` | Ray2RCS engine, writes E57, RCS, LAS, PLY, PCD, PTS and XYZ | `native/rcs_export/` + Ray2RCS v1.2.1 (.NET) | `bin\` |

One script builds all four: `tools\build_windows.ps1`. It also copies the vcpkg DLLs into
`bin\`. Why `bin\`: `rawlidarprocessor/pipeline.py` `tool()` looks for helpers only in `bin\`
and `build\native\`, never in `build\native\Release\`, where Visual Studio puts
`fastlivo2.exe`. `raven_app/cli.py` `engine()`, which starts the SLAM engine, checks `bin\`
first. `raven_app/vulkan_engine.py` `get_vulkan_bin()` checks
`build\native\vulkan_colorizer\Release\` and then `bin\`.

The same script still has upstream LidarCamera360's packaging (`dist\LidarCamera360\`), behind
`-LidarCamera360Package`. RawLidarProcessor does not need it.

## 0. Get the code onto the PC

```powershell
git clone https://github.com/sovnode/RawLidarProcessor C:\src\RawLidarProcessor
```

The repository carries the history of its upstream project,
`https://github.com/Everton-Braz/LidarCamera360`, with the RawLidarProcessor commits on top.

Use a short path such as `C:\src\RawLidarProcessor`, because Windows path-length limits bite
in deep folders. The rest of this file assumes you are in the repository root:

```powershell
cd C:\src\RawLidarProcessor
git log --oneline -3      # the top commits are the RawLidarProcessor and Mac-port commits
```

## 1. Prerequisites

| Need | Why | Install (winget) |
|---|---|---|
| Windows 10/11 **x64** | everything is built for x64 | (ARM64 Windows is not supported) |
| Git | pinned sources, Ray2RCS | `winget install --id Git.Git -e` |
| CMake 3.24+ (a version that knows your Visual Studio generator) | native build | `winget install --id Kitware.CMake -e` |
| Visual Studio 2022 or 2026 with **Desktop development with C++** (MSVC x64 + Windows SDK) | compiler | `winget install --id Microsoft.VisualStudio.2022.BuildTools -e --override "--passive --wait --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"` |
| vcpkg, a **standalone clone** (not the copy inside Visual Studio) | PCL, OpenCV, yaml-cpp | `git clone https://github.com/microsoft/vcpkg C:\vcpkg` then `C:\vcpkg\bootstrap-vcpkg.bat -disableMetrics` then `[Environment]::SetEnvironmentVariable("VCPKG_ROOT", "C:\vcpkg", "User")` |
| Vulkan SDK (sets `VULKAN_SDK`, provides `glslc`) | builds the colorizer and its shaders | `winget install --id KhronosGroup.VulkanSDK -e` |
| A GPU driver with Vulkan (`C:\Windows\System32\vulkan-1.dll`) | runs the colorizer | the GPU vendor's current driver |
| .NET SDK 10 or newer | builds `rcs_export.exe` (the result runs without .NET) | `winget install --id Microsoft.DotNet.SDK.10 -e` |
| Python 3.12, 64-bit, from python.org (with the `py` launcher) | the app and the build helpers | `winget install --id Python.Python.3.12 -e` |
| Disk space | vcpkg's PCL/Boost/OpenCV build takes many GB (estimate: 20 GB), and each processed capture several GB (a 3-minute scan gave a 0.9 GB E57 and a 0.5 GB RCS) | |

Optional: turn on Windows long paths as administrator:
`New-ItemProperty -Path HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem -Name LongPathsEnabled -Value 1 -PropertyType DWORD -Force`.

**Open a new terminal after installing anything.** New `PATH`, `VULKAN_SDK` and `VCPKG_ROOT`
values only reach new terminals.

### Without the Vulkan SDK, and on PCs where Defender blocks new programs

Built and run this way on 2026-12-16 (Windows 11, Visual Studio 2026 Community, its own CMake
4.2.3, NVIDIA GPU): all 7 smoke checks passed with the engines built from source.

- **No Vulkan SDK needed.** When `VULKAN_SDK` is not set, the script takes the Vulkan headers from
  vcpkg (`vulkan-headers`), makes `build\vulkan-import\vulkan-1.lib` from the GPU driver's
  `System32\vulkan-1.dll` with `dumpbin` and `lib`, and configures with
  `-DRAVEN_VULKAN_PREBUILT_SHADERS=ON`, which uses the committed `shaders\*.spv` instead of glslc.
  When a shader's `.comp` changes, recompile its `.spv` and commit both: on a PC with the SDK with
  `tools\compile_shaders.ps1`, or on a Mac with `tools/compile_shaders.py`, which needs only PyQt6.
- **Eigen is pinned to 3.4.1** with the overlay port in `tools\vcpkg-overlays\eigen3` (vcpkg now
  ships Eigen 5, which breaks PCL 1.15 and the legacy Sophus, as on the Mac).
- **CMake:** with none on `PATH`, the script uses the one that ships with Visual Studio.
- **Defender's "block executables unless prevalent" rule**, where it is on, blocks every
  program compiled on the PC ("Access is denied", event 1121 in
  Microsoft-Windows-Windows Defender/Operational). Nothing built locally runs during the build
  any more (that is why the Vulkan loader and glslc are not built). To run the engines, a user
  with the rights adds one folder exclusion for `bin\` in Windows Security. `bin\` is the first
  place the pipeline, `cli.engine()` and `get_vulkan_bin()` look. Run pip as
  `.venv\Scripts\python.exe -m pip`, because the `pip.exe` launcher in a new `.venv` is blocked too.
- Python 3.12 can be the NuGet `python` package unpacked anywhere; pass `-Python <path>`.

## 2. Check prerequisites

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1 -CheckOnly
```

(`-ExecutionPolicy Bypass` applies to this one run only. Add `-VcpkgRoot C:\vcpkg` if
`VCPKG_ROOT` is not set. The script also finds `C:\vcpkg` by itself. Add `-Python <path to
python.exe>` if the `py` launcher is missing.)

Expected when everything is present (versions and paths vary):

```
=== Checking prerequisites
Git, CMake 4.x.y, Visual Studio 17 2022, vcpkg at C:\vcpkg, Vulkan SDK at C:\VulkanSDK\1.x.y.z, .NET SDK, Python 3.12 at C:\...\Python312\python.exe: OK
```

When something is missing, the script prints `Missing prerequisites (...)`, then one entry per
missing item with the command that installs it, and exits with code 1. A `WARNING:` line (no
Vulkan runtime, long paths off) does not stop the build.

The generator comes from the newest Visual Studio that has the C++ tools: VS 2022 gives
`Visual Studio 17 2022` and VS 2026 gives `Visual Studio 18 2026`. The script checks that
`cmake --help` lists that generator. Pass `-Generator "..."` to override.

## 3. Build

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1
```

The steps, in order, with what each prints:

1. `=== Checking prerequisites`: as in step 2.
2. `=== Pinned sources (Sophus, rpg_vikit) in build/deps-src`: clones once, then prints
   `Sophus a621ff2e...` and `rpg_vikit 6c886c8e...`. A different revision stops the script;
   the message says what to do.
3. `=== vcpkg packages (x64-windows) ...`: `vcpkg install pcl[core] opencv4[core,calib3d,jpeg,png] yaml-cpp --recurse`
   (the same package list upstream's script used). **The first run takes an hour or more.**
   Later runs print `... is already installed` for each package and take seconds.
4. `=== Python environment (.venv, Python 3.12)`: creates `.venv` once and installs
   `requirements.txt` + `PyQt6>=6.10` + `PyQt6-Fluent-Widgets>=1.7.0` + `PyQt6-Frameless-Window>=0.8.0`
   + `pytest` (the two widget packages are what the desktop window needs; without them
   `lidarcamera360.py gui` stops with `No module named 'qfluentwidgets'`). Prints
   `Python packages installed into C:\src\RawLidarProcessor\.venv\Scripts\python.exe`.
5. `=== Native build: fastlivo2, cloud_refine and vulkan_colorizer (Visual Studio 17 2022)`: CMake
   configure (`-DRAVEN_BUILD_VULKAN=ON -DRAVEN_BUILD_MOLA=OFF`, vcpkg toolchain), then MSBuild.
   While configuring, `native/prepare_sources.py` writes the adapted FAST-LIVO2 sources into
   `build\native\port\`. Expect MSBuild warnings. The step ends without `error` lines and the
   script checks that `build\native\Release\fastlivo2.exe`, `build\native\Release\cloud_refine.exe`
   and `build\native\vulkan_colorizer\Release\vulkan_colorizer.exe` exist.
   If `build\native` was configured with another generator or from another folder (for example a
   copied Mac build), the script deletes it and configures again (it holds generated files only).
6. `=== rcs_export (Ray2RCS engine, .NET, self-contained)`: runs `tools/build_rcs_export.py`.
   That clones `https://github.com/sovnode/Ray2RCS` at commit `a4e9d768...` (v1.2.1 and the new floor levelling) into
   `build\deps-src\Ray2RCS` and publishes `win-x64`. It ends with
   `rcs_export (Ray2RCS engine 1.2.1) -> C:\src\RawLidarProcessor\bin\rcs_export.exe`. It is written straight
   into `bin\`, because Defender can stop a fresh unsigned exe in another folder even from being copied.
7. `=== Copying the tools and their DLLs into bin/`: copies the other three programs and all DLLs
   (vcpkg's `installed\x64-windows\bin\*.dll`) into `bin\`, and the colorizer shaders into
   `bin\shaders\`. Prints how many files `bin\` holds.
8. `=== Smoke test`: see the next section.

The script stops at the first failure with the failing command and its exit code. Fix the cause
and run the same command again. Finished steps are skipped or are quick no-ops.

## 4. Smoke test (end of the build)

Expected (paths shortened, device name varies):

```
=== Smoke test
[ OK ] fastlivo2 (SLAM engine)
       ...\bin\fastlivo2.exe --version
       > fastlivo2 native 0.4.0
[ OK ] cloud_refine (clean-up)
       ...\bin\cloud_refine.exe --version
       > cloud_refine 1.0
[ OK ] vulkan_colorizer (GPU colour)
       ...\bin\vulkan_colorizer.exe --probe
       > Vulkan device: <your GPU>
[ OK ] rcs_export (E57/RCS writer)
       ...\bin\rcs_export.exe --version
       > rcs_export (Ray2RCS engine 1.2.1)
[ OK ] RawLidarProcessor package
       > RawLidarProcessor 0.1.0
[ OK ] Python modules (numpy, scipy, cv2, rosbags, yaml, av, open3d, PyQt6, qfluentwidgets, qframelesswindow)
       > imports ok
[ OK ] Where the pipeline finds the tools
       > pipeline.tool(fastlivo2) = C:\src\RawLidarProcessor\bin\fastlivo2.exe
       > pipeline.tool(rcs_export) = C:\src\RawLidarProcessor\bin\rcs_export.exe
       > cli.engine() = C:\src\RawLidarProcessor\bin\fastlivo2.exe
       > get_vulkan_bin() = C:\src\RawLidarProcessor\build\native\vulkan_colorizer\Release\vulkan_colorizer.exe
[ OK ] lidarcamera360 doctor
       > { ... "vulkan_colorizer": { ..., "ready": true, ... }, "native_exit_code": 0, ... }

Smoke test: all 8 checks passed. Tools are in C:\src\RawLidarProcessor\bin
```

In the doctor output `"spirula_ready": false` is normal, because RawLidarProcessor does not
use Spirula. Any `[FAIL]` makes the script exit with code 1. See Troubleshooting.

To repeat only the smoke test after a successful build:
`powershell -NoProfile -ExecutionPolicy Bypass -File tools\build_windows.ps1 -SkipVcpkgInstall`
(the other steps are quick when nothing changed).

## 5. Verify on a real capture

You need an Eagle Max capture folder copied from the scanner. Keep it and the output on a
local disk with free space, under plain ASCII paths without spaces for the first test
(see the untested list).

```powershell
.venv\Scripts\python.exe -m rawlidarprocessor D:\scans\CAPTURE D:\scans\out
```

Expected console lines, in order (the labels come from `pipeline.STAGE_LABELS`):

```
[Building the map (SLAM)] Reading the LiDAR bag
[Building the map (SLAM)] Map built
[Colouring from the cameras] Extracting camera frames
[Colouring from the cameras] Checking the camera clocks
[Colouring from the cameras] front camera: photos taken 116 ms after their time stamp (...)
   (one line per camera)
[Colouring from the cameras] Comparing the photos
[Colouring from the cameras] Colouring the points
[Colouring from the cameras] 100% of points coloured
[Writing point clouds] Analysing the cloud
...
[Writing point clouds] Done
```

followed by the report as JSON. The command exits 0. On error it prints `ERROR: ...` and exits 1.
Look in `D:\scans\out\CAPTURE.work\slam.log` (SLAM) or `export.log` (export) for details.

Results in `D:\scans\out`:

| File | What |
|---|---|
| `CAPTURE.e57`, `CAPTURE.rcs` | the coloured point clouds (default formats) |
| `CAPTURE.e57.transform.json`, `CAPTURE.rcs.transform.json` | the export's transform and statistics |
| `CAPTURE.report.json` | the same report the command printed |
| `CAPTURE.work\` | `slam\` (map, trajectory, `scan_ranges.csv`), `images\` (camera frames), `colored.ply`, `slam.log`, `export.log`, `report.json` (kept by default for fast re-export) |

What the report should contain, with the numbers the same capture gave on the Mac
(a 3-minute scan, an 8-core Mac) for comparison:

| Key | Meaning | Mac reference |
|---|---|---|
| `slam_seconds` | SLAM time (`null` when an earlier map in `CAPTURE.work` was reused) | 15.2 |
| `color.points` | points in the map | 23,317,820 |
| `color.views` | camera frames used (four cameras) | 2,421 |
| `color.time_gated` | `true`: points only take colour from frames near their scan time | true |
| `color.camera_clock_ms` | how much later than its time stamp each camera's photos were taken | front 116, right 221, back 115, left 100 |
| `color.camera_clock_found` | `measured`, or `usual offset` (one camera frame, 91 ms) when the photos did not show it | `measured` for all four |
| `color.photo_area_covered` | share of the photos' area that is used last: someone stands in the way there, or the laser got nothing back from there | 0.671 |
| `color.colored_fraction` | share of points that got a colour (uncoloured points are grey 180) | 0.9998 |
| `color.colorize_seconds` | GPU time | 26.9 |
| `outputs[]` | one entry per format: `format`, `path`, `bytes`, `points`, `seconds` | e57 0.91 GB, rcs 0.51 GB, 23.3 M points each |
| `total_seconds` | whole run | 91.9 |

With a different capture, `points`, `views`, the camera delays and the times change.
`colored_fraction` should still be above 0.95 for a normal indoor or outdoor walk, and every
`outputs[].points` should equal `color.points`.

**Check the colours by eye.** This is the most important Windows check (see the first untested
item). Open `CAPTURE.e57` in a point-cloud viewer such as CloudCompare, or `CAPTURE.rcs` in
Autodesk ReCap. Signs, doors and windows should have their own colours in the right places,
not mirrored, upside down or shifted onto neighbouring surfaces. Then draw LiDAR points over
one frame of each camera:

```powershell
.venv\Scripts\python.exe tools\overlay_check.py D:\scans\out\CAPTURE.work\slam D:\scans\out\CAPTURE.work D:\scans\CAPTURE\calibration\calib.json 100 overlay.jpg front:180,right:180
```

In `overlay.jpg` the dots should follow the edges in each camera image. That script works
without the GPU, so it checks the calibration and rotations and not the colorizer. If the
overlay is right but the cloud colours are wrong, the problem is in `vulkan_colorizer`.

**Open the window:**

```powershell
.venv\Scripts\python.exe -m rawlidarprocessor
```

The RawLidarProcessor window opens. Choose the same capture and an empty output folder, run it,
and check that progress moves through the four stages, that Cancel stops a run, and that the
"Show in Explorer" button opens the output folder. Settings are saved in
`%APPDATA%\RawLidarProcessor\settings.json`. The GUI tests run without scanner data:

```powershell
.venv\Scripts\python.exe -m pytest tests\test_rawlidarprocessor_gui.py -q
```

## 6. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `running scripts is disabled on this system` | Start the script as shown, with `powershell -NoProfile -ExecutionPolicy Bypass -File ...`. |
| A tool you just installed is reported missing | Open a new terminal (`PATH`, `VULKAN_SDK`, `VCPKG_ROOT` only reach new ones). Check with `where.exe cmake git dotnet py` and `echo $env:VULKAN_SDK`. |
| `py -3.12` not found, or `python` opens the Microsoft Store | Install Python 3.12 from python.org (winget id above). Or pass `-Python C:\Path\To\Python312\python.exe`. |
| `CMake that knows the generator 'Visual Studio 18 2026'` | CMake on `PATH` predates VS 2026: `winget upgrade --id Kitware.CMake -e`. Or install VS 2022 Build Tools and pass `-Generator "Visual Studio 17 2022"`. |
| `VCPKG_ROOT points at Visual Studio's bundled copy` | Visual Studio's Developer PowerShell sets `VCPKG_ROOT` to its own vcpkg, which has no classic mode. Use a standalone clone and pass `-VcpkgRoot C:\vcpkg`. |
| vcpkg fails building a port (path too long, out of disk, `error: building ... failed`) | Keep vcpkg at `C:\vcpkg`, free disk space, turn on long paths, and run the script again: vcpkg resumes. The failing port's log path is in the message. |
| vcpkg: `opencv4` has no feature `calib3d` | The vcpkg checkout is older or newer than the one upstream's list was written for. Run `C:\vcpkg\vcpkg.exe search opencv4 --x-full-desc` to see the features, edit `$VcpkgPackages` at the top of `tools\build_windows.ps1`, and note it here. |
| CMake configure: `Could NOT find Vulkan (missing: glslc)` | The Vulkan SDK is missing or `VULKAN_SDK` is not set in this terminal. |
| CMake configure: `Could NOT find OpenMP` | MSVC's OpenMP comes with the C++ workload. Repair Visual Studio with "Desktop development with C++". |
| Compiler errors in `build\native\port\...` (Eigen, Sophus) | Possibly a newer Eigen from vcpkg. The Mac build had to pin Eigen 3.4.0 because Eigen 5 breaks PCL 1.15 and the legacy Sophus (see `tools/build_mac.sh`). Check `C:\vcpkg\vcpkg.exe list eigen3`. If it is 5.x, pin `eigen3` 3.4.x (vcpkg versioning/overlay) and write down what worked. |
| `prepare_sources.py`: `Expected exactly one source match, found 0` | `FAST-LIVO2\src` differs from the repository (edited, or converted line endings in a way Python does not undo). `git status FAST-LIVO2` should be clean. |
| `tools/build_rcs_export.py`: `The .NET SDK is not installed` | `dotnet --list-sdks` must show 10.x or newer in this terminal. |
| `dotnet publish` errors about `/Users/...` paths, or `NETSDK1047` | Leftover `native\rcs_export\obj` from a Mac. The script removes it when it sees Mac paths. Otherwise delete `native\rcs_export\obj` and `native\rcs_export\bin` yourself. |
| `[FAIL] fastlivo2` with no output, exit code `-1073741515` (0xC0000135) | A DLL is missing next to `bin\fastlivo2.exe`. Run the script again (it copies vcpkg's DLLs). If `vcomp140.dll` or `msvcp140.dll` is missing, install the "Microsoft Visual C++ Redistributable x64" (`winget install --id Microsoft.VCRedist.2015+.x64 -e`). |
| `[FAIL] vulkan_colorizer` (`vkCreateInstance` or no device) | No Vulkan-capable GPU driver (common in VMs and remote sessions). Update the GPU driver, or run on a PC with a real GPU. |
| `[FAIL] vulkan_colorizer`, message about `shaders\*.spv` | The shaders are compiled by the CMake build into `build\native\vulkan_colorizer\shaders\` and copied next to the program. Rebuild. `tools\compile_shaders.ps1` (on a Mac `tools/compile_shaders.py`) recompiles the `.spv` files in the source tree. |
| `fastlivo2.exe is not built. See docs/BUILD-WINDOWS.md` when processing | `bin\fastlivo2.exe` is missing. Run the build script, which copies it there. |
| `SLAM failed. Details: ...\slam.log` | Read `slam.log`. If it says `Native engine missing`, see the line above. Python tracebacks there come from `lidarcamera360.py --headless slam`. |
| `GPU colorizer failed` | Run `bin\vulkan_colorizer.exe --probe`. Then look in `CAPTURE.work` for the colorizer's own output: run the same capture from a terminal to see it. |
| Colours mirrored or upside down for two of the four cameras | See the first untested item: the camera rotations. |

## 7. Untested on Windows: confirm or fix

Every item below was reasoned from the code, not run. For each one, note in this file what you saw.

1. **Eagle Max camera rotations.** `raven_app/eagle_cameras.py:19`
   `EAGLE_MAX_ROTATIONS = {'front': 180, 'right': 180}` (applied in `load_calibration`,
   lines 73-79) was found by overlaying LiDAR points on frames and checked only through the
   Metal colorizer (`native/metal_colorizer/main.swift`). The Metal port reads the same job
   files as `vulkan_colorizer`, so Vulkan should give the same colours, but no one has
   compared them. Do the colour and overlay checks in section 5. If front and right look
   wrong on Windows only, the difference is in the colorizer, not in the rotations.
2. **`CREATE_NO_WINDOW` in `pipeline._run`.** `rawlidarprocessor/pipeline.py:79` starts the
   helpers with `subprocess.CREATE_NO_WINDOW` and reads their output through a pipe. The SLAM
   child (`lidarcamera360.py --headless slam`, line 110) then starts `fastlivo2.exe` with
   `raven_app/subprocess_utils.py` `hidden_window_options()` and feeds it the bag through
   stdin. Confirm that no console windows flash up when the GUI runs, that SLAM progress
   reaches `slam.log`, and that Cancel stops `fastlivo2.exe` too: `process.kill()` ends
   the Python child, and `fastlivo2.exe` should then fail on its closed stdin. Check Task
   Manager after a Cancel.
3. **Helper lookup.** `rawlidarprocessor/pipeline.py:68-74` `tool()` looks in `bin\` and
   `build\native\` only. With Visual Studio's multi-config build, `fastlivo2.exe` is in
   `build\native\Release\`, so without the copy into `bin\` the run stops at once with
   `fastlivo2.exe is not built`. The build script does the copy. If you build by hand, copy
   too. (A permanent fix is to add `build/native/Release` to `tool()`.)
4. **Path handling in `rawlidarprocessor/pipeline.py`.** Paths are `pathlib` throughout, and
   the helpers get them as separate arguments, so backslashes and drive letters should work.
   Not tried: (a) spaces in the capture folder name (handled in `export()`, checked on the Mac only); (b) non-ASCII
   characters in the output path. `vulkan_colorizer` takes the job path from `argv`
   (`native/vulkan_colorizer/src/main.cpp:150-151`, `fs::u8path(argv[...])`), which on
   Windows is in the ANSI code page, not UTF-8; (c) paths over 260 characters inside
   `CAPTURE.work\images\` and `slam\`; (d) another drive for the output than for the capture.
5. **SLAM input over a pipe.** `raven_app/cli.py:623-636` streams the bag into
   `fastlivo2.exe --input -`. `native/main.cpp:58` switches stdin to binary mode
   (`_setmode`), as upstream's Windows build needs. Confirm that the SLAM point count
   (`color.points`) matches the Mac for the same capture.
6. **`fastlivo2.exe` output folder.** `native/main.cpp:52` builds `native::output_root` from
   `out.generic_string() + "/"` (forward slashes), and `prepare_sources.py` points every log
   file under it. That should be fine on Windows, but check that `CAPTURE.work\slam\pcd\all_raw_points.pcd`,
   `result\*.txt` and `scan_ranges.csv` appear.
7. **vcpkg package set.** The list (`pcl[core]`, `opencv4[core,calib3d,jpeg,png]`, `yaml-cpp`)
   is upstream's. Feature names and the Eigen version depend on the vcpkg checkout date (see
   Troubleshooting).
8. **Visual Studio 2026 / CMake.** Upstream's script defaulted to `Visual Studio 18 2026`, and
   `docs/BUILD.md` mentions VS 2022 as the alternative. This script picks the generator from the
   installed Visual Studio and checks that CMake knows it. Neither has been tried with the
   RawLidarProcessor changes.
9. **DLLs.** The script copies all of vcpkg's `installed\x64-windows\bin\*.dll` and the DLLs
   next to the built programs into `bin\`, and relies on the Visual C++ runtime (`vcomp140.dll`
   for OpenMP) being installed system-wide by Visual Studio or the VC++ redistributable.
10. **Python packages.** `requirements.txt` is unpinned (`>=`). On the Mac it resolved to
    numpy 2.5, scipy 1.18, opencv-python 5.1, open3d 0.20, rosbags 0.11, PyQt6 6.12. `open3d`
    must have a Python 3.12 Windows wheel for the version pip picks. `pyyaml` was missing
    from `requirements.txt` (the SLAM step imports it in `raven_app/workflow.py`
    `prepare_fastlivo_config`) and has been added.
11. **Text encodings.** `native/prepare_sources.py:44-47` and `raven_app/eagle_cameras.py:32,61`
    read files without `encoding=`. On Windows that means the ANSI code page unless UTF-8 mode is
    on. The build script sets `PYTHONUTF8=1` for the build, but not for later runs. The files
    involved (Sophus sources, `calib.json`, `frames.json`) are expected to be ASCII.
12. **Windows PowerShell 5.1.** The script was parsed with PowerShell 7.7 on macOS, and its
    helper functions were run there against the Mac build. It avoids PowerShell 7-only syntax,
    and passes Python code without double quotes (5.1 does not escape them for native programs).
    It has not run under 5.1 or on Windows at all.

13. **Batch processing.** `rawlidarprocessor/batch.py` runs each capture as a child process,
    stops a child and everything it started with `taskkill /T`, and reads the RAM size with
    `GlobalMemoryStatusEx` through `ctypes`. Run two captures together
    (`python -m rawlidarprocessor CAPTURES_FOLDER OUTPUT --jobs 2`), then Cancel a batch in the
    window and check Task Manager for leftover `python.exe`, `fastlivo2.exe`,
    `vulkan_colorizer.exe` and `rcs_export.exe`.

When everything here works, update the status line in `README.md` ("Windows build written but
not yet run") and this file's introduction.
