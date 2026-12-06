#!/usr/bin/env bash
# Build the emulator's camera input from the Hảo Hảo pack in the landing assets.
set -euo pipefail

out="${1:?usage: make-video-enroll-clip.sh <output.mp4>}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

# Hold each view for 1.5 s so the software-rendered detector can lock and take a still.
# Change brightness on the product before padding to keep the background white.
ffmpeg -hide_banner -loglevel error -y -loop 1 -framerate 15 \
  -i "$repo/apps/landing/img/hao-hao.jpg" -t 12 \
  -vf "scale=-2:330,eq=brightness='-0.24+0.065*floor(t/1.5)':eval=frame,pad=640:480:(ow-iw)/2:(oh-ih)/2:color=white,rotate=0.30*sin(floor(t/1.5)*2.0):fillcolor=white,format=yuv420p" \
  -an -c:v libx264 -preset fast -movflags +faststart "$out"
