#!/usr/bin/env bash
# Build the emulator's camera input from the Hảo Hảo pack in the landing assets.
set -euo pipefail

out="${1:?usage: make-video-enroll-clip.sh <output.mp4>}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

# Hold each view long enough for ML Kit's stream to lock and for a still to finish. The crop
# stays centered while rotation and lighting vary between views. The decoder plays this on repeat.
ffmpeg -hide_banner -loglevel error -y -loop 1 -framerate 15 \
  -i "$repo/apps/landing/img/hao-hao.jpg" -t 8 \
  -vf "scale=-2:330,pad=640:480:(ow-iw)/2:(oh-ih)/2:color=white,rotate=0.38*sin(floor(t)*2.4):fillcolor=white,eq=brightness='-0.24+0.065*floor(t)':eval=frame,format=yuv420p" \
  -an -c:v libx264 -preset fast -movflags +faststart "$out"
