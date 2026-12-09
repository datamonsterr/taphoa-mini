# Edge recognition results (issue #502, W1)

Date: 2026-12-09 · Plan: [`docs/plans/cv-edge-recognition.md`](../../docs/plans/cv-edge-recognition.md) ·
ADR: [0015](../../docs/adr/0015-cv-on-cloudflare-containers.md) · Card: [`models.json`](models.json)

**W7 update:** no detector beats YOLO11s-640 inside the 1.6 s compute budget, so vision stays at
76.63% F1. The Typesafe hybrid reaches **81.06% F1 / 92.17% Top-1** with the backend gate at
`system1_high` 0.60, which escalates 59% of baskets and cuts calls on clean baskets by 64%. See
"W7: detector upgrade and hybrid System-1".

**Published `edge-v1`** (HF `datamonsterr/taphoa-vn-recognition-models`, `edge/edge-v1/`, revision
`60807b0968a84ede87c444e4cb1b0684e5d66047`): YOLO11s-640 class-agnostic detector + SigLIP2-B/16
student at 192 px (768-D), distilled from the SO400M-384 champion. It meets the speed, size and
format gates and misses the accuracy gates by 3.4 pp F1 and 1.8 pp Top-1. See "Why 80% was not
reached" below.

## Gates (edge-v1)

R1 `val_dev` (44 scenes, 134 items), Gallery v3, locked `eval_harness.py` with
[`configs/edge-v1.json`](configs/edge-v1.json); CPU numbers from `edge_bench.py` (ORT 1.32 CPU,
4 intra-op threads, pinned to 4 physical cores of a Ryzen 5 2600 / AVX2, 5 warmups + 60 runs). The
host was shared with other agents (1-min load average 4.7-6.3) during all latency runs.

| Gate                                                  | Target          |                                                                        edge-v1 | Status                            |
| ----------------------------------------------------- | --------------- | -----------------------------------------------------------------------------: | --------------------------------- |
| Val F1 (R1 val_dev)                                   | >= 80.0%        |                                                                     **76.63%** | miss (-3.37 pp)                   |
| Top-1 / Top-5                                         | >= 91% / >= 97% |                                                            **89.19% / 98.20%** | Top-1 miss (-1.81 pp), Top-5 pass |
| Basket CPU p95 (1 detector pass + 5 crops, 4 threads) | <= 1.2 s        |                               **1.12 s** (p50 1.05 s; repeat runs 1.15-1.20 s) | pass, little headroom             |
| Model files total                                     | <= 600 MB       |                                                          **391 MB** (36 + 354) | pass                              |
| ONNX opset / external data                            | <= 17 / none    |                                                                      17 / none | pass                              |
| Rust/Python parity fixture                            | provided        | [`fixtures/edge-v1-reference.json`](fixtures/edge-v1-reference.json) (8 cases) | pass in W8                        |

Other edge-v1 metrics: box P/R 87.4% / 82.8%, exact count 81.8%, count MAE 0.25, unseen-index
Top-1 81.8% / F1 43.9%, unknown AUROC 0.887 (report-only). Peak RSS 824 MB, session load 0.9 s.
Full report: [`results/edge-v1_r1_val_dev.json`](results/edge-v1_r1_val_dev.json).

## Gallery v2 CI calibration (W8)

The edge CI gate used the SHA-256-verified `edge-v1` pair with ONNX Runtime 1.23.2 on four
physical Ryzen 5 2600 cores. It enrolled 230 Gallery v2 seen references and scored 48
multiclass checkout scenes (seed 42, 206 annotated items). The open-set detector evaluation
used 48 scenes (seed 43) and class-agnostic precision at IoU ≥ 0.50 (141 matched detections
out of 232 predictions).

| Metric               | Gallery v2 baseline |             CI gate |
| -------------------- | ------------------: | ------------------: |
| End-to-end F1        |            91.6479% |            ≥ 90.64% |
| Top-1 / Top-5        |         100% / 100% |       ≥ 99% / ≥ 99% |
| Open-set precision   |              60.78% |            ≥ 59.78% |
| Warm CPU basket p95  |          7,310.8 ms |          ≤ 1,200 ms |
| Combined model files |   409,615,277 bytes | ≤ 600,000,000 bytes |

The CI accuracy floors allow about one percentage point of tolerance. [CI threshold config](thresholds.yaml)

The baseline missed the latency budget with a one-minute host load average of about 24. The
calibrated rerun reproduced the accuracy and model size measurements. It failed only the
latency check with a p95 of 2,460.8 ms and a one-minute host load average of about 12 at completion.
A latency-only repeat used the same four threads, 20 scenes, and three warmups. It measured a
p95 of 2,364.7 ms with one-minute host load averages of 10.0 at the start and 12.2 at completion.

## Frontier

Same detector, harness and config for every edge row (only the embedder side changes); `val_dev`
is the dev split used for checkpoint choice, `locked_test` was not touched.

| Detector + embedder                                                                    |     Val F1 |     Top-1 / Top-5 |      CPU basket p50 / p95 |      Files |
| -------------------------------------------------------------------------------------- | ---------: | ----------------: | ------------------------: | ---------: |
| Champion iter_015: det_2way 800 + SO400M-384 (reference)                               |     81.40% |     92.9% / 98.2% | 27.9 s / 44.4 s (load 13) |   1,786 MB |
| YOLO11s-640 + SO400M-384 teacher (edge-v1 config; best swept config 80.0%)             |     79.09% |     92.0% / 98.2% |                    > 25 s |   1,672 MB |
| YOLO11s-640 + task-tuned B/16 @256 (`siglip256_phase3_lookalike_v2`, no KD; conf 0.40) |     76.92% |     90.8% / 94.5% |           1.73 s / 1.82 s |     391 MB |
| **edge-v1: YOLO11s-640 + KD student B/16 @192**                                        | **76.63%** | **89.2% / 98.2%** |       **1.05 s / 1.12 s** | **391 MB** |
| YOLO11s-640 + KD student B/16 @192, earlier checkpoint (v3 e1)                         |     75.97% |     88.2% / 95.5% |           1.05 s / 1.15 s |     391 MB |
| YOLO11s-640 + task-tuned B/16 @224 (no KD)                                             |     73.96% |     88.2% / 94.5% |           1.37 s / 1.47 s |     391 MB |
| YOLO11s-640 + task-tuned B/16 @192 (no KD)                                             |     71.88% |     86.7% / 94.3% |         ~1.05 s / ~1.15 s |     391 MB |
| YOLO11s-640 + task-tuned B/16 @176 (no KD)                                             |     71.37% |     84.9% / 95.3% |           0.90 s / 0.98 s |     391 MB |
| YOLO11s-640 + KD student B/32 @256 (generic SigLIP2 init)                              |     63.60% |     84.3% / 97.8% |           0.54 s / 0.61 s |     397 MB |

Best F1 at p95 <= 1.2 s: **76.63%** (edge-v1). Best F1 at p95 <= 2.0 s: **76.92%** (task-tuned
B/16 @256, Top-5 only 94.5%), i.e. no meaningful gain from spending the extra 0.7 s.

Detector-only comparison on `val_dev` (background threshold off, same pretrained embedder): det_2way
800 box P/R 84.6% / 85.8%; YOLO11s-640 83.0% / 83.6%; YOLO11m-800 (W2 "B") 87.0% / 85.1%.

## What was built

- **Detector** `yolo11s-640-w2a`: the W2 YOLO11s class-agnostic detector (fine-tuned at 800 px on
  1,960 Phase-3 cut-paste + 280 `photoreal_train` scenes) exported at 640 px with NMS inside the graph
  (class-agnostic, IoU 0.30, score >= 0.25, <= 100 rows). Output `[1, 100, 6]` = `x1, y1, x2, y2,
score, cls` in letterboxed input pixels, sorted by score, zero padding rows. A 640 px re-fine-tune was
  started but the GTX 1060 needed ~10 min/epoch, so GPU time went to the embedder.
- **Embedder** `siglip2-b16-192-kd-so400m`: SigLIP2-B/16 initialized from the task-tuned
  `siglip256_phase3_lookalike_v2` weights (recovered exactly from its ONNX), position embeddings
  resized to 12x12, then distilled from SO400M-384 on 26,928 cached teacher views: Gallery v3 seen-SKU
  references (canonical + augmented), W2 corpus GT crops, jittered scene boxes, background windows,
  external product photos and real RPC/SKU110K retail crops. Loss = cosine on a 768->1152 training
  head + relational KD (batch similarity KL + MSE) + gallery-anchored KD (teacher vs student similarity
  profile over the 85 seen-SKU centroids) + SKU cross-entropy, student-side augmentation, 2 + 5 epochs.
  Output is L2-normalized 768-D; letterbox fill 128, mean = std = 0.5, bicubic.
- No eval image or unseen-SKU reference was used for training. Teacher vectors: 22,895 + 4,033 views,
  CUDA ORT, `/media/storage/cache/taphoa-ml/edge_w1/kd/`.

## What did not work

- **Generic-init students.** SigLIP2-B/32 @256 from generic weights, feature + relational KD: GT-crop
  Top-1 plateaued at 64% (teacher 83%), F1 63.6%. Train teacher-cosine 0.89 vs holdout 0.82: the view
  set is too narrow (cut-paste of the same cutouts) to transfer the teacher's photoreal behaviour.
- **Asymmetric retrieval** (teacher-indexed gallery, 1152-D student queries): +3.7 pp for the weak
  B/32 student (66.2% vs 62.5%, sweep) but -3.6 pp for the B/16 @192 student (74.4% vs 78.0%, sweep).
  The symmetric 768-D student is better and keeps the planned contract.
- **G5 init** (task-tuned B/16 @384, rebuilt from its DoRA checkpoint): 79.1% GT-crop Top-1 at 384,
  but 48.5% at 224 and 5% at 160 after position-embedding resizing; not usable without long retraining.
- **INT8.** Dynamic INT8 (per-channel MatMul) is only ~10% faster on this AVX2 CPU (no VNNI), not
  worth the parity risk; FP16-stored weights were not needed (391 MB < 600 MB).
- **Offline ORT transformer fusion**: ~7% (ORT already fuses at load); not used, keeps a plain graph.
- `postproc_sweep.py` numbers run ~1-2 pp above locked-harness replays of the same config; only
  replayed harness numbers are reported above.

## Why 80% was not reached

1. **The detector alone costs 1.4-2.3 pp**: the teacher embedder drops from 81.40% (det_2way) to
   79.09% with YOLO11s-640 under the edge-v1 config (80.0% at its best swept config). Even a perfect
   copy of the teacher would sit at the 80% line; any student below teacher quality lands under it.
2. **Resolution is the speed/accuracy lever on this CPU.** ViT-B/16 costs ~0.18 s/crop at 192 px,
   ~0.24 s at 224 and ~0.32 s at 256 (4 threads, Zen+). The 1.2 s budget with 5 crops forces <= 192 px;
   the task-tuned B/16 loses 4.5 pp GT-crop Top-1 (5.0 pp F1) going 256 -> 192, and distillation
   recovers it only to the 256 px level (F1 76.6% vs 76.9%).
3. **Little photoreal training data.** Only the 35 `photoreal_train` families are real tap hoa scenes;
   KD views are mostly cut-paste of the same gallery cutouts.

Next steps, in expected value order: (a) re-measure on the real `standard-4` container (EPYC with
AVX-512/VNNI is likely >= 1.5x faster per core, which would allow B/16 @224-256 and/or static INT8);
(b) fine-tune YOLO11s at 640 on the W2 corpus plus RPC checkout scenes (the detector gap is 1.4 pp);
(c) more real crops for KD (unlabeled store photos) and a longer B/16 @224 run; (d) batch fewer crops
(baskets average under 5 items).

## W7: detector upgrade and hybrid System-1

Budget for W7: compute p95 <= 1.6 s on this host (1 detector pass + 5 crops, 4 threads) and
end-to-end p95 <= 2.1 s. All rows use R1 `val_dev`, Gallery v3, the locked harness and letterbox
crops, the same preprocessing as the backend. `locked_test` was not touched.

### Detector frontier (edge-v1 embedder, B/16 @192)

The YOLO11m weights are the W2 "B" detector. They were recovered exactly from its 800 px ONNX
into an ultralytics checkpoint (max abs output diff 0.0) and re-exported with in-graph NMS at
640/704/800. Sweep = best `postproc_sweep.py` config over conf, NMS and background, letterbox
only. Harness = locked replay of that config. CPU = `edge_bench.py` on cores 0-3 with ORT
spinning off and my training paused. Load average was 6-8 and the run-to-run spread was about
+-0.3 s.

| Detector (input)                | Sweep F1 | Harness F1 / Top-1 | Box P / R   | Detector p50 / p95 |   Compute p95 |
| ------------------------------- | -------: | -----------------: | ----------- | -----------------: | ------------: |
| **YOLO11s-640 (edge-v1, kept)** |   76.86% | **76.86% / 89.0%** | 90.1 / 81.3 |     152 / 232 ms\* |    ~1.1-1.2 s |
| D-FINE-M-640 (D5)               |   76.68% |     76.68% / 88.9% | 90.8 / 80.6 |       428 / 527 ms |        1.49 s |
| RF-DETR-M-448 (D6)              |   76.19% |     76.19% / 88.8% | 90.7 / 79.9 |       333 / 401 ms |        1.39 s |
| YOLO11m-800 (W2 B)              |   76.92% |     76.92% / 88.4% | 88.9 / 83.6 |       662 / 742 ms | 1.64 s (over) |
| YOLO11m-704 (B weights)         |   74.70% |                  - | 91.3 / 78.4 |       494 / 580 ms |        1.49 s |
| YOLO11m-640 (B weights)         |   74.13% |                  - | 88.0 / 82.1 |       422 / 581 ms |        1.55 s |

\* From the YOLO11s + B/16 @224 bench row. The edge-v1 pair measured 1.05 s / 1.12 s in W1.

No detector beats YOLO11s-640 by more than one item (0.06-0.3 pp) inside the budget, so the
detector is unchanged and there is no `edge-v2`. YOLO11m loses 2-3 pp when run below its 800 px
training size. The card config (`background_threshold` 0.45) scores 76.63%. Background 0.50
scores 76.86%, a one-item difference, so the config stays. The detector is not the bottleneck:
box recall is 80-84% for every candidate, and matched Top-1 is the 89% ceiling of the B/16 student.
A KD fine-tune of the student at 224 px (init edge-v1, compute ~1.43 s p95) was stopped after one
epoch. Its letterbox sweep reached 77.34%, +0.48 pp (under one item) over edge-v1's 76.86%,
which is below the 0.5 pp bar for a new embedder, so it was dropped.

### Hybrid System-1 (edge-v1 + Typesafe `jev`)

`ml/edge/system1_gate.py` runs `hybrid_jev_reranker.py --mode dual_head_scene_batch` (one call
per basket) on Gallery v3 `val_dev`. That was 44 live calls in total, with responses cached under
`/media/storage/cache/taphoa-ml/hybrid_vision_jev/edge_w7_test/`. The script then replays the
backend basket gate offline (`system1.rs::should_escalate` plus the relaxed-count mismatch in
`system1/scan.rs`). Escalated baskets take the hybrid answer and skipped baskets keep vision.
"Clean" baskets are the 25 of 44 where vision alone is exactly right.

| Mode                                         |         F1 |      Top-1 | Box P / R   | Calls / basket | Clean-basket call reduction |
| -------------------------------------------- | ---------: | ---------: | ----------- | -------------: | --------------------------: |
| Vision only (edge-v1)                        |     76.63% |     89.19% | 87.4 / 82.8 |              0 |                           - |
| Hybrid, every basket                         |     81.06% |     92.17% | 88.5 / 85.8 |           1.00 |                          0% |
| **Hybrid, backend gate `system1_high` 0.60** | **81.06%** | **92.17%** | -           |       **0.59** |                     **64%** |
| Hybrid, backend gate 0.72 (backend default)  |     81.06% |     92.17% | -           |           0.73 |                         44% |
| Hybrid, backend gate 0.50                    |     80.30% |     91.30% | -           |           0.48 |                         76% |

Typesafe latency per basket call: p50 420 ms, p95 565 ms. With the gate at 0.60 the hybrid
passes the internal F1 (>= 80%) and Top-1 (>= 91%) gates, while vision alone does not. A
`system1_high` anywhere in 0.57-0.85 keeps the full-hybrid F1. 0.60 is the lowest value with
margin, and it cuts calls by 41% overall and 64% on clean baskets (target >= 50%; 0.65 gives
52%). The hard-coded relaxed-count mismatch rule (det 0.25-0.50 or sim 0.35-0.48) escalates 7%
more baskets. Without it, the same gate scores 81.23% (Top-1 93.75%) with 68% clean-basket
reduction. Its 0.48 cutoff came from the champion's scale and may deserve a card key later.

Card thresholds (`models.json` -> `embedder.thresholds`, read by `system1.rs` when
`embedder.id` matches): `system1_high` 0.60, `system1_margin` 0.10 (= backend `MIN_MARGIN`),
`match` 0.75, `margin` 0.05. The match pair follows `classify.rs` semantics: on the 111
localized vision crops, centroid cosine >= 0.75 with a 0.05 margin is right 96.9% of the time
and covers 57.7% of crops. At 0.70 precision drops to 92.2%, and at the backend default 0.80
coverage is only 40.5%. The backend scores against individual references rather than centroids,
so treat match/margin as a starting point. Full report:
[`results/edge-v1_system1_gate.json`](results/edge-v1_system1_gate.json); detector frontier:
[`results/w7_detector_frontier.json`](results/w7_detector_frontier.json).

## Reproduce

See [README.md](README.md). Training artefacts: `/media/storage/cache/taphoa-ml/edge_w1/`
(`student_s256_192_v3`, `student_s256_192_v4` = edge-v1 epoch 4, `student_b32_256_v1/v2`).

## Rust worker and image verification (W8)

Rust matched the committed Python references with minimum cosine **0.999975375** across eight
crops and minimum IoU **0.994657338** across all 15 detector boxes in three scenes. The
production Docker build verified both ONNX SHA-256 digests from the card's pinned revision.

Release builds used CPU ONNX Runtime 1.23.2, four ORT threads and Gallery v2 `vn_test_0015`
(five items). Times are loopback request wall-clock milliseconds. Cold means the first
request for each model in a fresh process. Warm is the median of ten five-item baskets.
The shared Ryzen 5 2600 host had a one-minute load average of about 24 during the smoke runs.

| Measurement                           |  Native worker |  Docker worker |
| ------------------------------------- | -------------: | -------------: |
| Start to authenticated capabilities   |         991 ms |        1364 ms |
| Lazy detector / embedder session load |  313 / 1191 ms |  283 / 1191 ms |
| Cold segment / embed-crops            | 1357 / 5673 ms | 1150 / 4492 ms |
| Warm segment / embed-crops            |  824 / 4808 ms |  567 / 3036 ms |
| Warm basket total                     |        5686 ms |        3677 ms |
| Peak process RSS (`VmHWM`)            |        754 MiB |        775 MiB |

The image was 939,660,752 bytes per `docker image inspect`. Authenticated `/v2/capabilities`
returned both pinned model identities and digests. `/v2/propose-embed` returned five boxes with
five normalized 768-dimensional vectors in 3995 ms wall time in Docker.
The API integration scan through the native worker returned HTTP 201, five detections and both
expected model IDs, backed by local Postgres/pgvector, Redis and RustFS.

### Controlled Rust/Python timing follow-up

The comparison sent the same five RGB crops from Gallery v2 `vn_test_0015` to the release
worker over bincode and to `eval_harness._embed` through Python ORT. Both processes used
the same four pinned physical cores (0–3), SHA-verified ONNX files, CPU provider, sequential
execution and all graph optimizations. Each embedding invocation used one five-crop batch.
The worker added three native ORT threads per session, reused both sessions, and did no
per-request model digest verification during the warm sample. The CPU arena and memory-pattern
settings used the ONNX Runtime defaults in both paths.

On the busy host, with spinning disabled and ORT 1.23.2 in both processes, warm median
embed-crops was 1799 ms over the Rust HTTP loopback and 1990 ms through Python. Rust spent
1789 ms inside ORT and 9 ms resizing, letterboxing and forming the tensor. The remaining
loopback and response work was about 1 ms. With spinning enabled, the medians were 1858 ms
in Rust and 1803 ms in Python. A separate cross-version run showed the same slowdown pattern
in ORT 1.32.0. The multi-second delay followed the loaded CPU during model inference.

The repeat confined concurrent ML work to logical CPUs 4, 5, 10 and 11, which share two
physical cores outside the benchmark. Immediately before the repeat, utilization on cores 0–3 over
five seconds was 9.29%, 5.48%, 7.32% and 3.60%. The one-minute system load during sampling was
9.7–12.1 with the other cores still in use. Each run used two warmups and five timed baskets.

| Pair | Rust embed-crops p50 | Python embed p50 | Rust segment p50 | Python detect p50 |
| ---: | -------------------: | ---------------: | ---------------: | ----------------: |
|    1 |              1006 ms |          1112 ms |           292 ms |            175 ms |
|    2 |               988 ms |           958 ms |           187 ms |            272 ms |
|    3 |               955 ms |           945 ms |           192 ms |            176 ms |

Rust resizing and forming the tensor took 8–9 ms per five-crop batch. All three Rust runs
met the 300 ms segment median target. Embedding matched Python within run-to-run variation
and remained above the 900 ms stretch target. One reserved-core spin-on repeat measured
935 ms in Rust and 1040 ms in Python, with the same five crops and runtime.

The Python benchmark now disables spinning by default to match the worker and accuracy gate.
Use `--spinning` for the original W1 policy. The current compute gate is **1600 ms p95** on
this Ryzen 2600 host. The **2100 ms end-to-end p95** budget still reserves 500 ms for
transport and database work. Cloudflare `standard-4` vCPUs are expected to be faster, and
the deployed end-to-end budget requires separate measurement.

The Gallery v2 CI latency stage passed on the reserved cores at **1528.7 ms p95** over
20 baskets after three warmups. The same stage measured 2453.4 ms p95 under contention.
The ignored release benchmark passed on the five-item scene with medians of 198 ms for
segmentation, 965 ms for crop and embed, and 1191 ms for the in-process basket.
