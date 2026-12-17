# Windows changes to bring to the Mac

RawLidarProcessor was first built on the Mac. Since 2026-12-16 it is developed on Windows as well. This log
lists every change made on Windows, newest first, with what to do and test on the Mac. Tick an entry once it is
checked on the Mac and write the date and result under it.

Rules for Windows work (set by the user on 2026-12-17):
- Every feature added on Windows that the Mac version does not have gets a hover box (tooltip) that says what it
  does, what it is off or on by default, and what it costs in time or detail.
- Every change goes into this log in the same commit, with the files and a Mac test.

---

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

Measured on Windows (ZBook, St Joseph captures):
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
- [ ] Checked on the Mac:

## 2026-12-17 · Windows window drawn like the Mac (Windows only)

What: on Windows and Linux the app uses Qt's Fusion style with a macOS-like palette and style sheet, so it looks
like the Mac window. `gui.mac_form()` lays the Options and Settings forms out the way macOS does. Both are skipped
on macOS (`sys.platform == 'darwin'`).

Files: `rawlidarprocessor/mac_look.py`, `rawlidarprocessor/theme/*.svg`, `gui.py` (`mac_form`, `main()`).
Commit dbad429.

Mac test: open the window and check it looks exactly as before (native Aqua, no Fusion).
- [ ] Checked on the Mac:

## 2026-12-17 · Launchers on the Windows PC (Windows only, nothing to port)

The Field Capture Dashboard button and the desktop shortcut run `.venv\Scripts\pythonw.exe -m rawlidarprocessor`.
`lidarcamera360.py gui` opens upstream's LidarCamera360 window, not this app. On the Mac, check that the app's
launcher also runs `-m rawlidarprocessor`.
- [ ] Checked on the Mac:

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
- [ ] Checked on the Mac:
