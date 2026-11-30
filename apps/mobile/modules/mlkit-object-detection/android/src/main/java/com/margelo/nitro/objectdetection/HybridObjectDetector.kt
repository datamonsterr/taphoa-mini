package com.margelo.nitro.objectdetection

import android.graphics.ImageFormat
import android.graphics.Rect
import android.os.Looper
import androidx.annotation.Keep
import androidx.camera.core.ExperimentalGetImage
import com.facebook.proguard.annotations.DoNotStrip
import com.google.android.gms.tasks.Tasks
import com.google.mlkit.common.MlKitException
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.objects.ObjectDetection
import com.google.mlkit.vision.objects.defaults.ObjectDetectorOptions
import com.margelo.nitro.camera.HybridFrameSpec
import com.margelo.nitro.camera.public.NativeFrame
import com.margelo.nitro.core.NullType
import java.util.concurrent.ExecutionException

@Keep
@DoNotStrip
class HybridObjectDetector : HybridObjectDetectorSpec() {
  private val detector = ObjectDetection.getClient(
    ObjectDetectorOptions.Builder()
      .setDetectorMode(ObjectDetectorOptions.STREAM_MODE)
      .enableMultipleObjects()
      .build(),
  )
  private var closed = false

  @OptIn(ExperimentalGetImage::class)
  @Synchronized
  override fun detectObjects(frame: HybridFrameSpec): Array<DetectedObject> {
    if (closed) return emptyArray()
    check(Looper.myLooper() != Looper.getMainLooper()) { "detectObjects must run on the frame worklet thread" }
    check(frame.isValid) { "Frame is disposed" }
    val image = (frame as? NativeFrame)?.image
      ?: error("Expected a VisionCamera v5 NativeFrame")
    check(image.format == ImageFormat.YUV_420_888) { "Object detection requires pixelFormat: 'yuv'" }
    val mediaImage = image.image ?: error("Frame has no media image")
    val rotation = image.imageInfo.rotationDegrees
    // NativeFrame -> ImageProxy -> InputImage pattern adapted from Pedro Bueno's MIT
    // react-native-vision-camera-mlkit 2.0.1; see THIRD_PARTY_NOTICES.md.
    val input = InputImage.fromMediaImage(mediaImage, rotation)
    // No timeout: ML Kit must finish reading the image before JS disposes the frame.
    // Only this dedicated frame thread blocks; dropFramesWhileBusy prevents queues.
    val detections = try {
      Tasks.await(detector.process(input))
    } catch (error: ExecutionException) {
      // The unbundled model can still be downloading on first use.
      if ((error.cause as? MlKitException)?.errorCode == MlKitException.UNAVAILABLE) return emptyArray()
      throw error
    }
    return detections.map { detected ->
      val b = detected.boundingBox
      // ML Kit returns upright coordinates. Undo input rotation so the public
      // contract always uses the original frame's pixel dimensions.
      val raw = when (rotation) {
        90 -> Rect(b.top, image.height - b.right, b.bottom, image.height - b.left)
        180 -> Rect(
          image.width - b.right, image.height - b.bottom,
          image.width - b.left, image.height - b.top,
        )
        270 -> Rect(image.width - b.bottom, b.left, image.width - b.top, b.right)
        else -> b
      }
      DetectedObject(
        // Nitrogen represents `number | null` as a tagged nullable variant.
        trackingId = detected.trackingId?.let { Variant_NullType_Double.Second(it.toDouble()) }
          ?: Variant_NullType_Double.First(NullType.NULL),
        x = raw.left.toDouble(),
        y = raw.top.toDouble(),
        width = raw.width().toDouble(),
        height = raw.height().toDouble(),
      )
    }.toTypedArray()
  }

  @Synchronized
  override fun dispose() {
    if (!closed) {
      closed = true
      detector.close()
    }
    super.dispose()
  }
}
