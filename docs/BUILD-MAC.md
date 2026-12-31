# Building RawLidarProcessor on a Mac (Apple Silicon)

This is the build as it works today on an 8-core Apple Silicon Mac. A 3-minute Eagle Max scan went
from capture folder to coloured E57 and RCS in about 90 s. Intel Macs are not supported:
`tools/build_mac.sh` builds for `arm64` only.

## What gets built

| Piece | Built by | Lands in |
|---|---|---|
| Python environment (Python 3.12) | `uv` | `.venv/` |
| `fastlivo2`: FAST-LIVO2 SLAM engine (GPL-2.0, separate program) | `tools/build_mac.sh` | `build/native/fastlivo2` |
| `cloud_refine`: clean-up of the coloured cloud (C++, no libraries) | `tools/build_mac.sh` | `build/native/cloud_refine` |
| `metal_colorizer`: Metal port of upstream's Vulkan colorizer | `tools/build_mac.sh` (`swiftc`) | `build/native/metal_colorizer` |
| `rcs_export`: Ray2RCS engine, writes E57, RCS, LAS, PLY, PCD, PTS and XYZ | `tools/build_rcs_export.py` (.NET) | `build/native/rcs_export` |

`rawlidarprocessor/pipeline.py` `tool()` finds `fastlivo2`, `cloud_refine` and `rcs_export` in
`bin/` or `build/native/`. `raven_app/vulkan_engine.py` `get_vulkan_bin()` picks `metal_colorizer` on macOS.

## 1. Prerequisites

- Xcode Command Line Tools (`xcode-select --install`), for `clang`, `swiftc` and `git`.
- Homebrew packages:

  ```bash
  brew install cmake ninja eigen yaml-cpp libomp boost flann libusb uv dotnet
  ```

  `tools/build_mac.sh` needs `cmake ninja eigen yaml-cpp libomp boost flann`. `uv` makes the
  Python environment, and `dotnet` (SDK 10 or newer) builds `rcs_export`. `libusb` is not
  needed: the script builds PCL with `-DWITH_LIBUSB=OFF`.
  Homebrew's Eigen is version 5, which PCL 1.15 and the legacy Sophus cannot use. The script
  builds its own Eigen 3.4.0 for them (below).

## 2. Python environment

```bash
cd LidarCamera360            # the repository root
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt PyQt6 pytest
```

`tools/build_mac.sh` passes `.venv/bin/python` to CMake (`PYTHON` overrides it), which runs
`native/prepare_sources.py` with it, so make the environment first.

## 3. Native tools

```bash
tools/build_mac.sh
```

What it does (`set -euo pipefail`, so it stops at the first error; re-running skips finished parts):

1. Clones, once, into `build/deps-src/`: Sophus `a621ff2e...`, rpg_vikit `6c886c8e...`,
   OpenCV 4.13.0, PCL 1.15.1 and Eigen 3.4.0.
2. Builds Eigen 3.4.0, a minimal static OpenCV (no FFmpeg, no GUI back ends) and a minimal static
   PCL (no VTK, no Qt) into `build/mac-deps/`, each only if it is not there yet. The first run
   takes a while, mostly for OpenCV and PCL.
3. Configures `native/` with Ninja (`-DRAVEN_BUILD_VULKAN=OFF`, MOLA off unless
   `RAVEN_BUILD_MOLA=ON`) and builds `build/native/fastlivo2` and `build/native/cloud_refine`.
4. Compiles `native/metal_colorizer/main.swift` to `build/native/metal_colorizer`.
5. Prints a check. The expected end of the output is:

   ```
   Metal device: (the name of the Mac's graphics chip)
   -rwxr-xr-x  ...  build/native/fastlivo2
   fastlivo2 native 0.4.0
   cloud_refine 1.0
   ```

## 4. rcs_export

```bash
.venv/bin/python tools/build_rcs_export.py
```

This clones `https://github.com/sovnode/Ray2RCS` into `build/deps-src/Ray2RCS`, checks out the
pinned commit `a4e9d768...` (v1.2.1 and the new floor levelling), and publishes a self-contained single-file `osx-arm64`
program, so running it needs no .NET. Expected last line:

```
rcs_export (Ray2RCS engine 1.2.1) -> .../build/native/rcs_export
```

## 5. Check

```bash
.venv/bin/python -m rawlidarprocessor --version          # RawLidarProcessor 0.1.0
.venv/bin/python lidarcamera360.py --headless doctor     # "native_exit_code": 0, "vulkan_colorizer": {"ready": true, "detail": "Metal device: ..."}
```

In the doctor output `"spirula_ready": false` is normal, because RawLidarProcessor does not use
Spirula. (macOS may print `objc[...] Class AVF... is implemented in both` warnings, because
OpenCV's and PyAV's wheels both bundle FFmpeg. They have been harmless so far.)

## 6. Run

Command line:

```bash
.venv/bin/python -m rawlidarprocessor CAPTURE_FOLDER OUTPUT_FOLDER
.venv/bin/python -m rawlidarprocessor --help        # --formats e57,rcs,las,ply,pcd,pts,xyz, --units, --origin, --loop-closure, ...
```

The command line never changes the saved settings. The window:

```bash
.venv/bin/python -m rawlidarprocessor
```

Settings are saved in `~/Library/Application Support/RawLidarProcessor/settings.json`. What a
run writes, and what the report contains, is described in section 5 of
[BUILD-WINDOWS.md](BUILD-WINDOWS.md#5-verify-on-a-real-capture). It is the same on both systems.

## 7. Launcher

```bash
.venv/bin/python tools/make_mac_app.py            # creates ~/Applications/RawLidarProcessor.app
.venv/bin/python tools/make_mac_app.py DESTINATION
```

The `.app` is a launcher, not a packaged app. It runs `.venv/bin/python -m rawlidarprocessor`
from this checkout, so it always runs the current code. Run it again if the repository moves.

## Tests

```bash
.venv/bin/python -m pytest tests/test_rawlidarprocessor_gui.py tests/test_metal_colorizer.py -q
```
