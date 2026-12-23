#!/bin/bash
# Build the native SLAM engine for Apple Silicon.
# Needs: brew install cmake ninja eigen yaml-cpp libomp boost flann
# OpenCV and PCL are built minimal and static into build/mac-deps (no VTK, no Qt).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
DEPS="$ROOT/build/mac-deps"
SRC="$ROOT/build/deps-src"
BREW="$(brew --prefix)"
JOBS="$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || sysctl -n hw.ncpu)"
PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
COMMON=(-G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_ARCHITECTURES=arm64
        -DCMAKE_INSTALL_PREFIX="$DEPS" -DBUILD_SHARED_LIBS=OFF
        -DCMAKE_PREFIX_PATH="$DEPS" -DCMAKE_POLICY_VERSION_MINIMUM=3.5)
mkdir -p "$SRC" "$DEPS"

fetch() { # name url ref
  if [ ! -d "$SRC/$1" ]; then
    git clone -q "$2" "$SRC/$1"
    git -C "$SRC/$1" checkout -q "$3"
  fi
}
fetch Sophus https://github.com/strasdat/Sophus.git a621ff2e56c56c839a6c40418d42c3c254424b5c
fetch rpg_vikit https://github.com/xuankuzcr/rpg_vikit.git 6c886c8e5d83997806e00294826d528cea3581dd
[ -d "$SRC/opencv" ] || git clone -q --depth 1 --branch 4.13.0 https://github.com/opencv/opencv.git "$SRC/opencv"
[ -d "$SRC/pcl" ] || git clone -q --depth 1 --branch pcl-1.15.1 https://github.com/PointCloudLibrary/pcl.git "$SRC/pcl"

# Homebrew ships Eigen 5; PCL 1.15 and the legacy Sophus need the 3.x line.
[ -d "$SRC/eigen" ] || git clone -q --depth 1 --branch 3.4.0 https://gitlab.com/libeigen/eigen.git "$SRC/eigen"
if [ ! -f "$DEPS/share/eigen3/cmake/Eigen3Config.cmake" ]; then
  cmake -S "$SRC/eigen" -B "$ROOT/build/mac-eigen" "${COMMON[@]}" -DBUILD_TESTING=OFF -DEIGEN_BUILD_DOC=OFF >/dev/null
  cmake --install "$ROOT/build/mac-eigen" >/dev/null
fi

if [ ! -f "$DEPS/lib/cmake/opencv4/OpenCVConfig.cmake" ]; then
  cmake -S "$SRC/opencv" -B "$ROOT/build/mac-opencv" "${COMMON[@]}" \
    -DBUILD_LIST=core,imgproc,imgcodecs,calib3d,features2d,flann,video,highgui \
    -DBUILD_TESTS=OFF -DBUILD_PERF_TESTS=OFF -DBUILD_EXAMPLES=OFF -DBUILD_opencv_apps=OFF \
    -DBUILD_JAVA=OFF -DBUILD_opencv_python3=OFF -DBUILD_opencv_python2=OFF \
    -DWITH_FFMPEG=OFF -DWITH_AVFOUNDATION=OFF -DWITH_COCOA=OFF -DWITH_OPENEXR=OFF \
    -DWITH_TIFF=OFF -DWITH_WEBP=OFF -DWITH_OPENJPEG=OFF -DWITH_JASPER=OFF -DWITH_AVIF=OFF \
    -DWITH_JPEGXL=OFF -DWITH_ITT=OFF -DWITH_IPP=OFF -DWITH_OPENCL=OFF -DWITH_PROTOBUF=OFF -DWITH_ADE=OFF \
    -DWITH_EIGEN=OFF -DWITH_LAPACK=ON -DBUILD_JPEG=ON -DBUILD_PNG=ON -DBUILD_ZLIB=ON \
    -DOPENCV_GENERATE_PKGCONFIG=OFF
  cmake --build "$ROOT/build/mac-opencv" -j "$JOBS"
  cmake --install "$ROOT/build/mac-opencv" >/dev/null
fi

if ! ls "$DEPS"/share/pcl-*/PCLConfig.cmake >/dev/null 2>&1; then
  cmake -S "$SRC/pcl" -B "$ROOT/build/mac-pcl" "${COMMON[@]}" \
    -DPCL_SHARED_LIBS=OFF -DPCL_ONLY_CORE_POINT_TYPES=ON \
    -DBUILD_common=ON -DBUILD_io=ON -DBUILD_filters=ON -DBUILD_kdtree=ON \
    -DBUILD_octree=ON -DBUILD_search=ON -DBUILD_sample_consensus=ON \
    -DBUILD_features=OFF -DBUILD_keypoints=OFF -DBUILD_registration=OFF -DBUILD_segmentation=OFF \
    -DBUILD_surface=OFF -DBUILD_visualization=OFF -DBUILD_recognition=OFF -DBUILD_tracking=OFF \
    -DBUILD_stereo=OFF -DBUILD_ml=OFF -DBUILD_people=OFF -DBUILD_outofcore=OFF \
    -DBUILD_simulation=OFF -DBUILD_geometry=OFF -DBUILD_2d=OFF -DBUILD_apps=OFF \
    -DBUILD_tools=OFF -DBUILD_examples=OFF -DBUILD_global_tests=OFF -DBUILD_benchmarks=OFF \
    -DWITH_VTK=OFF -DWITH_QT=OFF -DWITH_OPENGL=OFF -DWITH_PCAP=OFF -DWITH_LIBUSB=OFF \
    -DWITH_PNG=OFF -DWITH_QHULL=OFF -DWITH_OPENNI=OFF -DWITH_OPENNI2=OFF -DWITH_ENSENSO=OFF \
    -DWITH_DAVIDSDK=OFF -DWITH_DSSDK=OFF -DWITH_RSSDK=OFF -DWITH_RSSDK2=OFF -DWITH_CUDA=OFF \
    -DWITH_OPENMP=OFF -DPCL_ENABLE_SSE=OFF -DPCL_ENABLE_MARCHNATIVE=OFF
  cmake --build "$ROOT/build/mac-pcl" -j "$JOBS"
  cmake --install "$ROOT/build/mac-pcl" >/dev/null
fi

cmake -S native -B build/native -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_ARCHITECTURES=arm64 \
  -DCMAKE_PREFIX_PATH="$DEPS;$BREW" -DOpenMP_ROOT="$BREW/opt/libomp" \
  -DPython3_EXECUTABLE="$PYTHON" \
  -DRAVEN_BUILD_VULKAN=OFF -DRAVEN_BUILD_MOLA="${RAVEN_BUILD_MOLA:-OFF}" \
  -DCMAKE_POLICY_VERSION_MINIMUM=3.5
cmake --build build/native -j "$JOBS"
swiftc -O native/metal_colorizer/main.swift -o build/native/metal_colorizer -framework Metal -framework MetalKit
build/native/metal_colorizer --probe
ls -la build/native/fastlivo2
build/native/fastlivo2 --version
build/native/cloud_refine --version
