#!/bin/bash
# OpenCV for the engine's image, without FFmpeg:  build-wheel.sh <OpenCV version> <output folder>
#
# The wheel on PyPI carries its own FFmpeg for reading video. The engine reads only still pictures with OpenCV and has
# Debian's ffmpeg for cameras, so that copy is unused, and its known vulnerabilities wait for OpenCV's next release.
# This builds the same OpenCV from its own source package with FFmpeg off. Runs as root in the image's base,
# python:3.13-slim-trixie. .github/workflows/opencv-wheel.yml runs it for amd64 and arm64 and publishes the wheels;
# the Dockerfile takes them from there by checksum.
set -euo pipefail
VERSION=$1 OUT=$2
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends build-essential git ca-certificates > /dev/null
export ENABLE_HEADLESS=1 CMAKE_BUILD_PARALLEL_LEVEL=${JOBS:-$(nproc)}
export CMAKE_ARGS="-DWITH_FFMPEG=OFF -DWITH_GSTREAMER=OFF -DWITH_V4L=OFF -DBUILD_TESTS=OFF -DBUILD_PERF_TESTS=OFF"
pip wheel --no-cache-dir --no-deps --no-binary opencv-python-headless -w "$OUT" "opencv-python-headless==$VERSION"

# The wheel must load, read and write pictures, and hold no FFmpeg.
pip install -q numpy "$OUT"/opencv_python_headless-"$VERSION"-*.whl
python - <<'PY'
import re
import cv2, numpy as np
info = cv2.getBuildInformation()
assert not re.search(r"FFMPEG:\s+YES", info), info
img = np.random.default_rng(1).integers(0, 255, (120, 160, 3), dtype=np.uint8)
for ext in (".png", ".jpg", ".webp"):
    ok, buf = cv2.imencode(ext, img)
    assert ok and cv2.imdecode(buf, cv2.IMREAD_COLOR).shape == img.shape, ext
print("OpenCV", cv2.__version__, "without FFmpeg works")
PY
if find "$(python -c 'import site; print(site.getsitepackages()[0])')" -name 'libavcodec*' | grep .; then
  echo "the wheel still carries FFmpeg" >&2; exit 1
fi
