# Edge model card

`ml/edge/models.json` describes one detector and one embedder. API and `taphoa-infer` read
the same card from `EDGE_MODELS_CARD`. The container image sets
`EDGE_MODELS_CARD=/opt/models/models.json` and `MODEL_DIR=/opt/models`. Relative artifact paths
resolve against `MODEL_DIR`, which defaults to `models`. Use self-contained ONNX files and
64-character hexadecimal SHA-256 digests. Each process verifies an artifact before opening its
ONNX session, including after idle unload. Change the model ID when weights or preprocessing
change. The optional `hf_revision` records the pinned source revision.

```json
{
  "version": "1",
  "hf_revision": "pinned-source-revision",
  "detector": {
    "id": "basket-detector@1",
    "path": "detector.onnx",
    "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "input_side": 640,
    "letterbox_fill": [114, 114, 114],
    "mean": [0, 0, 0],
    "std": [1, 1, 1],
    "output_layout": "xyxy_score_cls",
    "conf": 0.5,
    "nms_iou": 0.3,
    "max_detections": 24
  },
  "embedder": {
    "id": "basket-embedder@1",
    "path": "embedder.onnx",
    "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "input_side": 224,
    "letterbox_fill": "mean",
    "mean": [0.5, 0.5, 0.5],
    "std": [0.5, 0.5, 0.5],
    "output_dim": 768
  }
}
```

The digests above are placeholders. Both exports accept one RGB float32 NCHW input. Resize
maintains aspect ratio using bilinear interpolation for the detector and Catmull–Rom bicubic
interpolation for the embedder. Preprocessing rounds resized dimensions to the nearest
even pixel on ties and centers the image using floor padding on the top and left. A fill is either three
RGB bytes or `"mean"` to round each mean channel to the nearest byte. Each channel uses
`(pixel / 255 − mean) / std`.

The detector's first output is float32 `[1, N, 6]` for `xyxy_score_cls` or `[1, N, 5]` for
`xyxy_score`. Coordinates are in letterboxed input pixels. Rust maps them back with the original
resize scale, then clips them to the photo and filters by confidence and the optional
`extra.min_box_side`. It suppresses overlaps across classes by IoU. Detector side, confidence,
IoU and maximum count default to 640, 0.50, 0.30 and 24 respectively. Side 800 works with an export
of that size. Edge detections use tight rectangular crops, with floor/ceil boundaries and no pixel mask. The embedder's first output is
float32 `[batch, output_dim]`. It accepts a dynamic batch and returns L2-normalized embeddings.

## Activation

Set `SEGMENTER=edge` and `EMBEDDER=edge` on the API and infer worker. Default API selections
remain MobileSAM and DINOv2. When a card is supplied to infer and SAM or DINOv2 files are absent,
infer selects the corresponding card model unless overridden by an explicit selector.
`EDGE_ORT_THREADS` defaults to 4. `MODEL_IDLE_UNLOAD_SECS` defaults to 900, and 0 keeps sessions
loaded after the first use. On a worker with only the card's weights, point segmentation and
receipt OCR return HTTP 501. The API uses its local model for unsupported worker operations when
configured. Legacy and edge routes use the existing bincode content types and schemas. The
authenticated `/v2/capabilities` lists embedder IDs, dimensions and SHA-256 digests. The edge
detector appears in the same list with `dim: 0` and `preprocessing: "xyxy-detector"`.

Search compares vectors within one model ID and store. The existing 384- and 768-dimensional
paths retain their HNSW indexes. Other dimensions up to 16,000, including 1152, use exact cosine
distance over that model's references and prototypes. The background index worker queues missing
or stale prototypes on startup and leases backfill jobs only for its configured model. Previous
vectors remain available if the API switches back. During re-index, scans return candidates only
for references already indexed with the active model. Checkout can continue through manual
catalog selection while coverage recovers. Use the normal match-threshold environment variables
to apply a card-specific calibration. The edge selector starts with SigLIP2's thresholds.

The tiny fixtures in `apps/backend/crates/recognition/tests/fixtures` exercise the complete
contract. Regenerate them with `generate_edge.py` in that directory using Python with `onnx` and
`numpy`. Set `ORT_DYLIB_PATH` to run the ONNX fixture tests. The scan integration test also uses
the Postgres, Redis and S3 environment from the backend integration job in `.github/workflows/ci.yml`.
