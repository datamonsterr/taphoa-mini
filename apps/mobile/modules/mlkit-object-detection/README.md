# ML Kit object detection

This local Nitro module uses Google ML Kit object detection 17.0.2 on Android.
Expo autolinks it via the mobile app's local dependency. The config plugin
ensures the Android camera permission is present when Expo generates the native
project. iOS and web have an empty detector.

The Kotlin detector accepts VisionCamera 5.2.4 YUV frames and keeps one ML Kit
`STREAM_MODE` client across a detection session. It enables multiple objects and
uses the default classification setting (off). Its internal boxes are raw frame
buffer pixels. It waits for ML Kit on the frame output's worklet thread so the
caller can dispose the frame immediately after the synchronous call. Configure
`dropFramesWhileBusy: true` so the camera drops frames while detection is busy.

Use `useObjectDetector(enabled)` and `getObjectDetectionFrameMetadata(frame)`
from `src/features/camera/vision/objectDetection` in mobile app code. Capture
`detectObjects` in a frame worklet. It returns `{ trackingId, box }[]` with boxes
in upright, unmirrored, normalized frame coordinates. For an overlay in a cover
preview, apply the preview's scale and crop separately. `NativeLivePreview`
can call the detector when `objectDetection` and `onObjects` are supplied and
code mode is off.

When changing the Nitro spec, run `pnpm run codegen` in this directory and commit
`nitrogen/generated`. See [Expo SDK 58](https://docs.expo.dev/versions/v58.0.0/),
[VisionCamera 5.2.4 frame output](https://github.com/margelo/react-native-vision-camera/blob/v5.2.4/docs/content/docs/frame-output.mdx),
and [ML Kit object tracking on Android](https://developers.google.com/ml-kit/vision/object-detection/android).
