# Edge recognition models (issue #502, W1)

CPU-only recognition pair for the Cloudflare Container tier (ADR 0015): a small class-agnostic
detector plus a ViT-B/16 student embedder distilled from the SO400M-384 champion. Results and the
frontier table live in [RESULTS.md](RESULTS.md); the backend contract is [models.json](models.json).

All scripts use `PY=~/.cache/taphoa-ml/venv-gpu-cu126/bin/python`. Large files live outside Git
(`/media/storage/cache/taphoa-ml/edge_w1/`) and on the HF model repo under `edge/<version>/`.

| Script                          | Purpose                                                                                                                                                                                            |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `../autoresearch/edge_bench.py` | CPU basket latency: ORT CPU, 4 intra-op threads, pinned to 4 physical cores, 1 detector pass + 5-crop batch, warmup then min/p50/p95, file sizes, peak RSS                                         |
| `kd_data.py`                    | Distillation views (Gallery v3 seen-SKU references, W2 corpus crops, noisy scene boxes, background windows, external product photos, real RPC/SKU110K crops) and cached teacher vectors (CUDA ORT) |
| `distill_student.py`            | Student training (feature + relational + gallery-anchored KD, SKU CE), ONNX export (opset 17, optional FP16-stored weights), dev proxy                                                             |
| `asym_eval.py`                  | Asymmetric eval (teacher-indexed gallery, student queries) through the locked harness                                                                                                              |
| `train_detector.py`             | YOLO11 class-agnostic fine-tune and ONNX export with in-graph NMS                                                                                                                                  |
| `publish.py`                    | Writes `models.json`, uploads to HF `edge/<version>/`, pins the revision, re-verifies SHA-256                                                                                                      |
| `make_fixture.py`               | Rust/Python parity fixture `fixtures/<version>-reference.json` (Gallery v2 crops by path + synthetic images)                                                                                       |
| `system1_gate.py`               | Calibrates the backend System-1 gate (`embedder.thresholds`) with Typesafe `dual_head_scene_batch` on `val_dev` (<= 44 calls, cached)                                                              |

No `val_dev`, `locked_test` or `unseen_index_test` image and no unseen-SKU reference is used for
training. `val_dev` is the dev split for checkpoint choice and post-processing (as in autoresearch);
`locked_test` stays sealed.

## Reproduce the R1 numbers (Gallery v3, internal)

```bash
$PY ml/autoresearch/eval_harness.py --detector <MODEL_DIR>/<detector>.onnx \
  --embedder <MODEL_DIR>/<embedder>.onnx --gallery ~/.cache/taphoa-ml/references_100_v3 \
  --config ml/edge/configs/<version>.json --include-index-test --output report.json
$PY ml/autoresearch/edge_bench.py --detector <det> --embedder <emb> --embedder-size <side> \
  --image ~/.cache/taphoa-ml/autoresearch_benchmark/images/banana/banana_002.jpg
```

## Gallery v2 eval usable in CI

The CI gate (`ml/gate/evaluate_gate.py`, no PyTorch) evaluates on the public v2 dataset archive.
The edge pair maps onto existing presets; only tensor names and sides are overridden:

```bash
python ml/gate/evaluate_gate.py \
  --detector <MODEL_DIR>/<detector>.onnx --detector-preset onnx-nms-640 \
  --embedder <MODEL_DIR>/<embedder>.onnx --embedder-preset siglip2-b16-224 \
  --contract-override-json "$(jq -c .extra.ci_gate_override ml/edge/models.json)" \
  --dataset v2 --tier smoke --output-json gate.json
```
