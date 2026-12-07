# W3 D-FINE-M pretraining

W3 uses [D-FINE-M COCO](https://huggingface.co/ustc-community/dfine_m_coco/tree/4ab9f5e466432f4fcf9a9a023da6aa5ecc9c9829) as its Apache-2.0 initializer. Transformers 4.57.1 provides the detector and training loss. Training and export apply the same 640 px letterbox, fill 114 and ImageNet normalization. The ONNX graph exports 300 class-agnostic queries in pixel `xyxy` format. The locked evaluator applies the confidence and IoU thresholds.

Keep prepared datasets, checkpoints, exports and temporary files under `/media/storage/cache/taphoa-ml/opus_w3_detr_pretrained/`. Use a transient Colab workspace for GPU compute and pull completed checkpoints to that volume.

## Prepare

```sh
python -m ml.autoresearch.loop_controller verify-integrity
python -m ml.autoresearch.prepare_detr_pretraining stage-a --source "$IRANIAN_SNACK_DATA" --review "$REVIEW_JSON"
for cap in .20 .30 .40 .50 .60; do
  python -m ml.autoresearch.prepare_detr_pretraining phase3 --cap "$cap"
done
python -m ml.autoresearch.prepare_detr_pretraining photoreal
```

Stage A takes a review JSON containing `reviewed_image_sha256` for frames with reviewed product polygons and category identifiers. Preparation rejects unreviewed frames, discards background pixels and screens the original and resulting image plus object crops against the protected pHashes. It screens annotated brands against the withheld catalog and aliases. The audit binds every approved image to its digest. The GPU bundle contains only approved training pixels and boxes.

Phase 3 generates 600 scenes per occlusion cap with seen-SKU cutouts, procedural counters and modal boxes. It drops boxes below 25% visibility. Each `phase3.json` records how many scenes reached its occlusion band. The photoreal bundle uses the manifest-verified `photoreal_train` split.

## Train and export

Use Colab's CUDA PyTorch and companion torchvision with Transformers 4.57.1, SciPy, PyYAML, Pillow and NumPy. Sync the code, pinned initializer and prepared training bundles. Point `$PACKAGE` to the runtime bundle root.

```sh
python -m ml.autoresearch.train_detr_pretraining a \
  --stage-a "$PACKAGE/retail_pretrain/stage_a/stage_a.json" \
  --checkpoint "$PACKAGE/base/dfine_m_coco" --output "$RUN/a"
python -m ml.autoresearch.train_detr_pretraining b \
  --stage-a "$PACKAGE/retail_pretrain/stage_a/stage_a.json" \
  --phase3 "$PACKAGE"/phase3/*/phase3.json \
  --checkpoint "$RUN/a" --output "$RUN/D5_detr_retail_agnostic"
python -m ml.autoresearch.train_detr_pretraining c \
  --stage-a "$PACKAGE/retail_pretrain/stage_a/stage_a.json" \
  --phase3 "$PACKAGE"/phase3/*/phase3.json --photoreal "$PACKAGE/photoreal_train/photoreal.json" \
  --checkpoint "$RUN/D5_detr_retail_agnostic" --output "$RUN/c"
```

Stage A defaults to ten epochs. Stage B uses one epoch per bin, ascending by occlusion, with 20% Stage A replay. Stage C defaults to three epochs of photoreal and Phase 3 with 20% Stage A replay. Checkpoint receipts record data digests, parent digest, epoch mix and loss. Release `ar-w3-detr` after pulling the checkpoints.

On CPU, point `$RUN` at the recovered stage directories. Use an approved training image for `$PROBE`.

```sh
python -m ml.autoresearch.detr_detector_onnx "$RUN/D5_detr_retail_agnostic" \
  "$RUN/D5_detr_retail_agnostic/detector.onnx" --probe-image "$PROBE"
python -m ml.autoresearch.detr_detector_onnx "$RUN/c" "$RUN/c/detector.onnx" --probe-image "$PROBE"
python -m ml.autoresearch.evaluate_detr_pretraining --checkpoint "$RUN/c" \
  --detector "$RUN/c/detector.onnx" --embedder "$EMBEDDER_ONNX"
```

Export checks the graph and measures PyTorch/ONNX Runtime parity and detector-only CPU latency. Evaluation selects the confidence and IoU on `val_dev`, then replays the selected config through the locked evaluator. Unseen F1 comes from `unseen_index_test` after selection. Evaluation writes `inference_config.json`, `metrics.json` and `val_dev_sweep.json`.

## Data and license

The reviewed Stage A source is [Iranian Snack and Chips Detection](https://www.kaggle.com/datasets/halfbloodhamed/iranian-snack-and-chips-detection-yolo-format), with CC BY 4.0 recorded in its dataset metadata. [SKU-110K](https://huggingface.co/datasets/finedet/sku110k) lacks per-product brands and [RPC](https://huggingface.co/datasets/finedet/rpc) lacks mapped brand evidence in the cached checkout scenes. Both dataset distributions have noncommercial terms. W3 excludes both. Stage B uses the project's seen reference catalog and procedural backgrounds. Stage C also uses the locked manifest's training families. Apache-2.0 covers the initializer. Reference and photoreal training assets retain their source terms.

Keep the Stage B `model.safetensors`, `detector.onnx`, training and export receipts, and data card together as `pretrained_detectors/D5_detr_retail_agnostic/` under the W3 storage root. Link the requested shared pretrained-detector path to that directory when the artifacts exist.
