# Detector & Embedder Architecture, Fine-Tuning Techniques & ONNX Compatibility Study

> **Tracking Issue**: [#485](https://github.com/datamonsterr/taphoa-mini/issues/485) · **Parent Epic**: [#481](https://github.com/datamonsterr/taphoa-mini/issues/481) · **Target Downstream Notebook**: [#486](https://github.com/datamonsterr/taphoa-mini/issues/486)  
> **Scope**: Architecture selection, fine-tuning methodology, Rust `ort` ONNX compatibility contract, and Colab GPU (L4/T4) experiment blueprint for `taphoa-mini`'s 100-SKU Vietnamese _tạp hóa_ (convenience store) multi-item recognition pipeline.

---

## Executive Summary & Production Baseline Audit

### Current Production Stack (`apps/backend/crates/recognition/`)

Inspection of the production Rust recognition crate (`ort = "=2.0.0-rc.15"`, `libonnxruntime.so.1.23.2`, CPU default with optional CUDA EP) and committed evaluation artifacts (`apps/backend/eval/results/2026-11-02-*.md`, `docs/specs/recognition-latency.md`) reveals four concrete constraints that directly shape our ML design:

| Component                       | Current Production Artifact                                                                             | Measured Quality (GroceryStoreDataset, K=8)                                     | Measured CPU Latency (4 threads)                                  | Key Bottleneck / Limitation                                                                                                                |
| ------------------------------- | ------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| **Segmenter (auto multi-item)** | MobileSAM (`mobile_sam_image_encoder.onnx` + `sam_mask_decoder_multi.onnx`, coarse 4×4 + fine 8×8 grid) | Class-agnostic masks; no retail prior                                           | **1,600 ms** / 1600px photo (2,900 ms on 2 cores)                 | Consumes >50% of the 3s scan budget; over-segments packaging logos or merges adjacent items in dense piles                                 |
| **Embedder (default)**          | `dinov2-vits14-onnx@1/112` (384-d CLS, 88.5 MB, stretch)                                                | **35.9%** Top-1 (112px, K=3); **51.5%** Top-1 / **18.7%** packaged (224px, K=8) | **54.9 ms/crop** (112px), **164.2 ms/crop** (224px)               | Severe failure on packaged goods (18.7% Top-1) because self-supervised DINOv2 lacks OCR/brand-text sensitivity                             |
| **Embedder (retrieval v2)**     | `siglip2-b16-224-onnx@1/lb224` (768-d Pooled, 371.8 MB, letterbox)                                      | **76.2%** Top-1 / **67.3%** packaged / **92.8%** Top-5                          | **242.4 ms/crop** (p95: 258 / 723 / 1,193 ms for 1 / 3 / 5 crops) | Strong +48.6 pp jump on packaged goods, but still below the **90% A1 target**; weak on 50% occlusion (23.2% packaged) & look-alike margins |
| **Quantization (tested in B5)** | SigLIP2 Dynamic INT8                                                                                    | **57.1%** Top-1 (**-19.02 pp** drop)                                            | Faster, but **rejected**                                          | Activation outliers in ViT LayerNorm/MLP collapse cosine geometry under naive dynamic INT8                                                 |
| **Per-Store Adaptation**        | `PrototypeFitter` (`finetune.rs`)                                                                       | Per-SKU negative subtraction (`center - w * neg`) on 384-d or 768-d             | <1 ms                                                             | Cannot fix tangled global embedding space when look-alikes overlap before projection                                                       |

### Core Architectural Recommendation

1. **Replace MobileSAM automatic grid-prompting in multi-item checkout with a Class-Agnostic Product Detector (`nc=1: product`)** behind the already-stubbed `YoloSegmenter` trait (`apps/backend/crates/recognition/src/lib.rs`).
   - **Primary training & benchmark candidate**: **YOLO11s** (9.4M params, ~90 ms on 4 CPU threads) and **YOLO11n** (2.6M params, ~56 ms on 4 CPU threads) at `640×640`.
   - **Commercial licensing note**: Ultralytics YOLO11/YOLOv8 weights & code are **AGPL-3.0**. We benchmark **RT-DETRv2-S** (**Apache-2.0**, ResNet18vd backbone, NMS-free) alongside YOLO11n/s so `taphoa-mini` has a clean Apache-2.0 production path if avoiding an Ultralytics commercial license.
   - **Latency unlock**: Dropping detection from **1,600 ms → ~60–110 ms** frees **~1.5 s** per checkout scan—enough to run **224px SigLIP2 B/16 FP32** on 5–8 checkout items comfortably inside the 3.0 s budget. Keep `SamSegmenter` (`PointSegmenter`) strictly for interactive tap-to-enroll (`quick-enroll.md`).
2. **Fine-tune SigLIP2 B/16 (768-d pooled) using LoRA/DoRA + Sub-Center ArcFace + Multi-Similarity Loss with Brand-Family Hard-Negative Mining** (with DINOv2 ViT-S/14 224px as a lightweight 384-d secondary track).
   - **Why LoRA (`r=16, alpha=32`) + `merge_and_unload()`**: Preserves zero-shot open-set generalization for newly enrolled store SKUs not in the 100-SKU training set, prevents overfitting to synthetic backgrounds, and folds back into the standard SigLIP2 ONNX graph with **zero inference overhead** and **100% drop-in compatibility** with `embed.rs` (`ModelSpec::siglip2()`).
   - **Why Sub-Center ArcFace (`K=3`) + Multi-Similarity Loss**: Sub-centers naturally model front/back/side and single-pack/multipack views of each SKU without collapsing intra-class modes, while online MS mining with brand-family PK batches explicitly separates Vietnamese _tạp hóa_ look-alikes (e.g., Hảo Hảo flavors, Coca-Cola vs Zero, Sting Red vs Gold).

```mermaid
flowchart LR
    A["Checkout Photo (JPEG/PNG <=4096px)"] --> B["Class-Agnostic Detector\n(YOLO11s/n or RT-DETRv2-S)\n~60-110 ms CPU"]
    B --> C["Filter & NMS\n(bbox_iou, area, score)"]
    C --> D["Crop + 8% Pad + Letterbox 224px\n(crop.rs: normalize_with_stats)"]
    D --> E["LoRA-Merged SigLIP2 B/16\n(768-d Pooled, FP32 ONNX)\n~240 ms/crop (batch 8)"]
    E --> F["L2 Normalize + pgvector HNSW\n(embedding_768 + PrototypeFitter)"]
    F --> G["Matched / Ambiguous / Unknown\n(A1 Target: >=90% Top-1)"]
```

---

## Part 1 — Product Detector (Replacing/Complementing MobileSAM)

### 1.1 Paradigm Comparison: Class-Agnostic vs Closed-Set vs Hybrid

A Vietnamese _tạp hóa_ carries 300–1,500+ SKUs with frequent seasonal packaging refreshes, local brands, and store-specific items enrolled on the fly via mobile camera (`one-trip-enroll.md`, `quick-enroll.md`).

| Paradigm                                                 | Output Classes                  | Handles Newly Enrolled SKUs Without Retraining?                            | Small-Data Overfitting Risk                                                                                | Look-Alike Handling                                                                   | Production Fit (`Segmenter` Trait)                              |
| -------------------------------------------------------- | ------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| **Closed-Set 100-Class Detector**                        | 100 SKU IDs                     | **No** — blind to SKU #101; requires full detector retrain per new product | **High** — classification head memorizes synthetic backgrounds and struggles with 100 fine-grained classes | Poor — detection heads lack angular margin separation for flavor variants             | Breaks `Segmenter` contract (requires class-ID coupling to DB)  |
| **Class-Agnostic Detector (`nc=1: product`)**            | 1 (`product`)                   | **Yes (100% open-set)** — detects any retail item on counter/shelf         | **Low** — all 100 SKUs pool gradients into a single "retail objectness" concept                            | Delegated to specialized metric-learning embedder                                     | **Exact 1:1 fit** with `Segmenter` / `YoloSegmenter` (`lib.rs`) |
| **Hybrid (Class-Agnostic Detector + Few-Shot Embedder)** | 1 (`product`) → 768-d embedding | **Yes (100% open-set)**                                                    | **Low** — decouples localization from fine-grained identity                                                | **Optimal** — embedder uses 224px crops, multi-view enrollment, and `PrototypeFitter` | **Recommended production architecture**                         |

**Recommendation**: Deploy the **Hybrid (Class-Agnostic `nc=1` Detector + Fine-Tuned Embedder)** architecture. In our Colab experiments (`#486`), we will still run a **100-class YOLO11s ablation (`D4`)** purely as a diagnostic upper-bound / baseline comparison to quantify whether joint class supervision improves localization mAP or hurts recall on held-out (unseen) SKUs.

> **Practical Tip (Auxiliary Multi-Class Pretraining)**: If `D4` shows stronger box localization than `D2` (`nc=1`), you can train with 100 classes (or ~10 coarse retail packaging super-classes: _bottle, can, noodle_pack, sachet, box, pouch, snack_bag, tube, jar, small_item_) and collapse all class probabilities via `max_c P(c)` at inference time—preserving class-agnostic open-set output while preventing the box head from conflating background clutter with products.

### 1.2 Architecture Comparison

| Model                              |        Params (M) | GFLOPs (640px) | COCO `mAP50-95` | Est. CPU ONNX Latency (4 threads, 640px) | ONNX FP32 Size | Dense / Overlapping Piles                          | Small-Item Recall                 | License        | Role in `taphoa-mini`                             |
| ---------------------------------- | ----------------: | -------------: | --------------: | ---------------------------------------: | -------------: | -------------------------------------------------- | --------------------------------- | -------------- | ------------------------------------------------- |
| **MobileSAM** _(current baseline)_ | 9.7 (TinyViT+Dec) | ~40+ (grid×64) |     N/A (masks) |                **1,600 ms** _(measured)_ |         ~42 MB | Poor (merges touching boxes, splits printed logos) | Low (8×8 grid misses <80px items) | Apache-2.0     | **Keep for interactive `PointSegmenter` only**    |
| **YOLOv8n**                        |               3.2 |            8.7 |           37.3% |                                   ~80 ms |        12.8 MB | Moderate (NMS-sensitive)                           | Moderate                          | AGPL-3.0       | Baseline reference                                |
| **YOLOv8s**                        |              11.2 |           28.6 |           44.9% |                                  ~128 ms |        44.8 MB | Good                                               | Good                              | AGPL-3.0       | Baseline reference                                |
| **YOLO11n**                        |           **2.6** |        **6.5** |       **39.5%** |                               **~56 ms** |    **10.6 MB** | Good (C3k2 + C2PSA attention)                      | Good                              | AGPL-3.0       | **Fastest CPU candidate** (2-vCPU safe)           |
| **YOLO11s**                        |           **9.4** |       **21.5** |       **47.0%** |                               **~90 ms** |    **37.8 MB** | **Very Good** (C2PSA improves crowded scenes)      | **Very Good**                     | AGPL-3.0       | **Primary accuracy/speed sweet spot**             |
| **RT-DETRv2-S** _(ResNet18vd)_     |             ~20.0 |          ~60.0 |       **48.1%** |                              ~180–260 ms |         ~80 MB | **Excellent** (global self-attention + NMS-free)   | Good                              | **Apache-2.0** | **Recommended Apache-2.0 production alternative** |
| **RT-DETR-L**                      |              32.8 |          108.0 |           53.0% |                              ~450–650 ms |        ~130 MB | **Best** (NMS-free bipartite matching)             | Good                              | Apache-2.0     | Too heavy for 4-vCPU budget; GPU-only option      |

**Key Trade-offs**:

- **YOLO11 vs YOLOv8**: YOLO11 replaces C2f with **C3k2** blocks and adds **C2PSA** (Cross Stage Partial with Spatial Attention) after SPPF, giving **+2.1 to +2.2 mAP** with **~22–25% fewer FLOPs** and **~30% lower CPU latency** than YOLOv8. There is no reason to choose YOLOv8 over YOLO11 except as a sanity baseline.
- **YOLO11s vs RT-DETRv2-S**: YOLO11s is ~2–2.5× faster on CPU (~90 ms vs ~220 ms) and half the RAM footprint. However, **RT-DETRv2-S** is **Apache-2.0** (zero AGPL-3.0 commercial licensing risk) and **NMS-free** (Hungarian bipartite matching), which shines when two identical packs (e.g., two Hảo Hảo packets) heavily overlap at IoU > 0.55 where greedy NMS suppresses one of them. Both fit well under our 3,000 ms budget (saving >1.3 s vs MobileSAM).

### 1.3 Small-Item Recall & Dense/Overlapping Counter Piles

Vietnamese _tạp hóa_ checkouts routinely mix large items (1.5L Coca-Cola bottle, 1kg Omo bag) with tiny items (Doublemint gum stick, Thống Nhất lighter, Sunsilk/Clear 6ml shampoo sachet, Chupa Chups lollipop) piled together on a cluttered counter.

1. **Small-Item Recall (`area < 32×32 px` at 640px)**:
   - On a 1600×1200 checkout photo resized to `640×640`, a 60×40 px lighter becomes `24×16 px`—falling on just 3×2 cells of YOLO's finest P3 (stride-8) detection head.
   - **Mitigations**:
     - **Input resolution `640` vs `800`**: Test `imgsz=640` (baseline) vs `imgsz=800` (if small-item recall < 85%). At 800px, YOLO11n still runs in ~85 ms on 4 CPU threads while increasing small-object pixel area by **1.56×**.
     - **Lower `min_area` filter**: Production `SamOptions::default()` uses `min_area: 128` (in original photo px²), which is safe for small items, whereas `max_area_ratio: 0.85` correctly rejects whole-counter false positives.
     - **Synthetic scale distribution**: Ensure the programmatic compositor (`#484`) includes explicit small-item scale tiers (2–6% of frame width) alongside medium/large SKUs.
2. **Dense & Overlapping Piles**:
   - In a class-agnostic (`nc=1`) detector, **greedy NMS (`iou=0.50`)** can suppress a partially occluded second packet of noodles resting on top of the first.
   - **Mitigations**:
     - Raise `nms_iou` slightly to **`0.55–0.60`** (vs MobileSAM's `0.50`) and filter low-confidence duplicates via `conf_thresh = 0.25–0.30`.
     - Evaluate **RT-DETRv2-S** (NMS-free) specifically on dense 8–15 item synthetic piles (`overlap_iou > 0.35`).
     - Keep `max_det = 64` (checkout counter rarely exceeds 30–40 items; caps downstream embedder batch work).
3. **Coexistence with MobileSAM**:
   - **Multi-item scan (`POST /v1/recognition/scans`)**: Uses `YoloSegmenter` (fast bounding boxes, `segment_with_masks` returns `(segment, None)` so `crop_with_padding` with 8% pad is used).
   - **Quick-enroll tap-to-segment (`POST /v1/segment/points`)**: Keeps `SamSegmenter` (`PointSegmenter` trait) because user-prompted single-object mask cutout (`cutout()` in `crop.rs`) removes shelf background cleanly during enrollment.

### 1.4 Detector Training Augmentations

Because our training set combines real retail photos with programmatically composited synthetic counter/shelf scenes (`#484`), augmentations must bridge the synthetic-to-real domain gap without breaking box alignment:

| Augmentation                   | Recommended Setting                                                                                                                                               | Purpose for Vietnamese _Tạp Hóa_ Scenes                                                                                                                |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Mosaic**                     | `mosaic=1.0`, **`close_mosaic=10`**                                                                                                                               | Packs multiple scenes & scales per image; boosts small-item recall. Disabling in the final 10 epochs calibrates box sizes to natural counter geometry. |
| **Copy-Paste**                 | `copy_paste=0.3` (or programmatic compositor)                                                                                                                     | Directly teaches overlapping/touching product boundaries in dense piles.                                                                               |
| **MixUp**                      | `mixup=0.05–0.10` (low)                                                                                                                                           | Mild regularization; keep low so packaging edges don't become ghosted.                                                                                 |
| **Scale & Translate**          | `scale=0.5`, `translate=0.1`, `degrees=15.0`                                                                                                                      | Simulates varying phone distances (30–80 cm) and tilted top-down checkout angles.                                                                      |
| **Horizontal Flip**            | `fliplr=0.5` (`flipud=0.1` for flat-lay counters)                                                                                                                 | Safe for class-agnostic localization (box geometry is flip-invariant).                                                                                 |
| **Albumentations Photometric** | `RandomBrightnessContrast(p=0.5)`, `ColorJitter(p=0.3)`, `MotionBlur(blur_limit=5, p=0.2)`, `GaussNoise(p=0.2)`, `ImageCompression(quality_range=(55,95), p=0.3)` | Simulates dim fluorescent _tạp hóa_ lighting, glossy plastic specular glare, handheld motion blur, and WhatsApp/mobile JPEG compression.               |

---

## Part 2 — Product Embedder (Few-Shot Metric Learning & Look-Alike Discrimination)

### 2.1 Analysis of Production Baselines (Empirical Repo Evidence)

From `apps/backend/eval/results/2026-11-02-embedders.md` and `2026-11-02-recognition.md` (GroceryStoreDataset, K=8, 2,340 enrolled queries):

| Model (Frozen Zero-Shot)     | Input & Pooling                     | Overall Top-1 | Packaged Top-1 | Produce Top-1 | Occlusion-50 (Packaged) | Hard (Packaged) | Overall Top-5 | CPU ms/crop (4t) |
| ---------------------------- | ----------------------------------- | ------------: | -------------: | ------------: | ----------------------: | --------------: | ------------: | ---------------: |
| DINOv2 ViT-S/14 (legacy K=3) | 112px stretch, CLS (384-d)          |         35.9% |              — |             — |                       — |               — |         65.7% |          54.9 ms |
| DINOv2 ViT-S/14 (v2 K=8)     | 224px stretch, CLS (384-d)          |         51.5% |      **18.7%** |         76.3% |                    7.1% |           12.5% |         80.0% |         164.2 ms |
| DINOv2 ViT-S/14 CLS+GeM      | 224px letterbox, 768-d              |         49.9% |          17.2% |         74.6% |                    6.2% |           10.7% |         78.7% |         156.4 ms |
| **SigLIP2 B/16 (v2 K=8)**    | **224px letterbox, Pooled (768-d)** |     **76.2%** |      **67.3%** |     **82.9%** |               **23.2%** |       **30.4%** |     **92.8%** |     **242.4 ms** |

**Four critical diagnostic takeaways**:

1. **Why SigLIP2 crushes DINOv2 on packaged goods (+48.6 pp)**: Vietnamese _tạp hóa_ inventory is >95% packaged consumer goods (CPG). DINOv2's self-supervised objective optimizes object shape/texture—so a red Hảo Hảo packet and a purple Hảo Hảo packet look structurally identical to DINOv2 (18.7% packaged Top-1). SigLIP2's sigmoid vision-language + captioning + OCR-aware pretraining explicitly encodes brand typography, logos, and flavor color cues (67.3% packaged Top-1, 92.8% Top-5).
2. **High Top-5 vs Low Margin Confidence**: For SigLIP2, Top-5 is already **92.8%**, and **71.4%** (1,211/1,697) of queries withheld by the `0.05` margin check actually had the **correct** Top-1 class! This means frozen SigLIP2 _almost_ separates look-alikes, but inter-class cosine similarities between sibling SKUs remain too tightly clustered (e.g., 0.86 vs 0.84). **Angular-margin metric learning directly fixes this margin compression.**
3. **Occlusion & Hard-View Collapse**: Packaged Top-1 drops from 83.0% (`angle90`) to **23.2%** under 50% occlusion and **30.4%** on `hard` (combined blur/occlusion/rotation). Training with **RandomErasing / Cutout + Sub-Center ArcFace** directly targets partial occlusion resilience.
4. **Un-tuned GeM Pooling Fails**: Adding GeM (`p=3`) on frozen DINOv2 _regressed_ Top-1 by -1.6 pp because raw patch tokens carry background noise; GeM only helps when trained end-to-end with metric loss.

### 2.2 Candidate Backbone Comparison

| Backbone                                                                  | Dim | Params (M) | ONNX FP32 Size |               Est. CPU ms/crop (4t, 224px) | Packaged / Logo / Text Sensitivity    | Open-Set Generalization | `pgvector` Compatibility                       | License    | Verdict                                                               |
| ------------------------------------------------------------------------- | --: | ---------: | -------------: | -----------------------------------------: | ------------------------------------- | ----------------------- | ---------------------------------------------- | ---------- | --------------------------------------------------------------------- |
| **SigLIP2 B/16** (`google/siglip2-base-patch16-224`)                      | 768 |        86M |       371.8 MB |                    **242 ms** _(measured)_ | **Excellent** (OCR + VLM pretraining) | **Excellent**           | Native (`embedding_768`)                       | Apache-2.0 | **Primary backbone**                                                  |
| **DINOv2 ViT-S/14** (`facebook/dinov2-small`)                             | 384 |        22M |        88.5 MB | **164 ms** _(224px)_ / **55 ms** _(112px)_ | Weak frozen; improves with metric FT  | Good                    | Native (`embedding` 384)                       | Apache-2.0 | **Lightweight fast challenger**                                       |
| **DINOv2 ViT-B/14** (`facebook/dinov2-base`)                              | 768 |        86M |       346.6 MB |                                ~380–450 ms | Moderate (still lacks text prior)     | Good                    | Native (`embedding_768`)                       | Apache-2.0 | Skip — slower than SigLIP2 B/16 & weaker on CPG                       |
| **ConvNeXt-Tiny** (`timm/convnext_tiny.fb_in22k_ft_in1k`)                 | 768 |        28M |        ~112 MB |                              **~75–95 ms** | Good (strong local texture/edges)     | Moderate                | Native (`embedding_768`)                       | MIT        | **Strong fast CNN ablation** (great for small-crop edges & INT8!)     |
| **ConvNeXt-Small** (`timm/convnext_small.fb_in22k_ft_in1k`)               | 768 |        50M |        ~200 MB |                                ~130–160 ms | Good                                  | Moderate                | Native (`embedding_768`)                       | MIT        | Secondary CNN option                                                  |
| **OpenCLIP MobileCLIP-S2** (`apple/MobileCLIP-S2`)                        | 512 |      35.7M |        ~143 MB |                              **~65–85 ms** | **Very Good** (CLIP VLM pretraining)  | Very Good               | Requires `vector(512)` migration or 768-d proj | Apple-AML  | High speed/accuracy ratio; defer unless 768-d CPU latency is too high |
| **EVA02-Base-14** (`timm/eva02_base_patch14_224.mim_in22k_ft_in22k_in1k`) | 768 |        86M |        ~345 MB |                                ~320–380 ms | Good (MIM + CLIP teacher)             | Very Good               | Native (`embedding_768`)                       | MIT        | Slower than SigLIP2 B/16 on CPU; lower priority                       |

**Selection**: Focus our Colab experiments on **(1) SigLIP2 B/16 (768-d)** as primary, **(2) DINOv2 ViT-S/14 (384-d)** as the fast drop-in lightweight track, and **(3) ConvNeXt-Tiny (768-d)** as a fast CNN challenger (2.5–3× faster than SigLIP2 on CPU and compatible with `embedding_768` + Static INT8).

### 2.3 Fine-Tuning Strategies for 100 SKUs (Real + Synthetic)

With 100 SKUs (typically 15–50 real + synthetic crops per SKU, ~2,000–5,000 training crops), **full fine-tuning** risks catastrophic forgetting: the model memorizes the 100 training SKUs (and synthetic compositing artifacts) while destroying its zero-shot open-set ability on SKU #101 enrolled at a real store.

| Strategy                                                                  | Trainable Params (SigLIP2 B/16) | Overfitting Risk                                             | Open-Set Retention (Unseen SKUs) | Look-Alike Separation                                                  | ONNX Inference Overhead             | Recommendation               |
| ------------------------------------------------------------------------- | ------------------------------: | ------------------------------------------------------------ | -------------------------------- | ---------------------------------------------------------------------- | ----------------------------------- | ---------------------------- |
| **LoRA on Attention (`q_proj, k_proj, v_proj, out_proj`)** (`r=16, α=32`) |                  ~1.18M (~1.3%) | **Low**                                                      | **High** (base weights anchored) | **High**                                                               | **0 ms** (via `merge_and_unload()`) | **Primary recommendation**   |
| **DoRA (Weight-Decomposed LoRA)** (`use_dora=True`, `r=16`)               |                  ~1.22M (~1.4%) | **Low**                                                      | **High**                         | **Very High** (separates magnitude & direction updates on hypersphere) | **0 ms** (via `merge_and_unload()`) | **Primary ablation vs LoRA** |
| **Last-N Block Unfreezing** (last 2–4 blocks + MAP pooler, LLRD)          |                ~15–29M (17–34%) | **Medium-High** (needs strong weight decay & early stopping) | Moderate                         | High                                                                   | **0 ms**                            | Compare in `E4` vs LoRA      |
| **Frozen Backbone + MLP / GeM Projection Head**                           |                       ~0.6–1.2M | **Very Low**                                                 | High                             | Moderate (bottlenecked by frozen patch features)                       | +1–2 ms (extra linear/LN ops)       | Baseline/fallback (`E2`)     |

**Key Engineering Detail for SigLIP2 LoRA**:

- Inspect `google/siglip2-base-patch16-224`'s vision tower (`model.vision_model`):
  - Transformer blocks: `encoder.layers.{0..11}.self_attn.{q_proj, k_proj, v_proj, out_proj}` (12 layers, hidden size 768).
  - Learned **MAP (Multihead Attention Pooling) head**: `head.attention` + `head.mlp.{fc1, fc2}` — unfreezing `head` alongside LoRA on attention projections (or targeting `["q_proj", "k_proj", "v_proj", "out_proj"]` across all 12 layers + `modules_to_save=["head"]`) lets the pooler re-weight brand/flavor text patches without drifting early visual filters!
- For **DINOv2 ViT-S/14** (`facebook/dinov2-small`), attention linear layers are `attention.attention.{query, key, value}` and `attention.output.dense` (HuggingFace) or `attn.qkv` and `attn.proj` (`timm`). Always call `peft_model.merge_and_unload()` before ONNX export so the exported graph is byte-for-byte structurally identical to the frozen baseline!

### 2.4 Metric Learning Losses

Standard Cross-Entropy does not enforce a tight cosine margin on the unit hypersphere. For `taphoa-mini`'s cosine-similarity pgvector retrieval + `PrototypeFitter`, we compare five metric losses:

| Loss                                | Mechanism                                                                             | Handles Multi-View / Multi-Pack SKUs?                                  | Small-Batch Friendly?                        | Look-Alike Margin                                | Hyperparameters (Starting Point)                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------- | ---------------------------------------------------------------------- | -------------------------------------------- | ------------------------------------------------ | --------------------------------------------------------------------------------------------------------- |
| **Sub-Center ArcFace**              | Angular margin `m` against `K` learnable sub-centers per class (`max_k cos(θ_{y,k})`) | **Yes (`K=3`)** — separate sub-centers for front, back/side, multipack | **Yes** (proxy-based; works at `B=32–64`)    | **Excellent**                                    | `sub_centers=3`, `margin=28.6° (0.5 rad)` or `17.2° (0.3 rad)` for fine-grained, `scale=32.0` (or `64.0`) |
| **CosFace (AM-Softmax)**            | Additive cosine margin `cos(θ) - m`                                                   | Single center per class (sensitive to front vs back)                   | **Yes**                                      | Very Good                                        | `margin=0.35`, `scale=32.0`                                                                               |
| **Multi-Similarity (MS) Loss**      | Pair-based loss weighting self-similarity & relative hard-negative similarity         | **Yes** (no single-centroid assumption)                                | Needs PK batch (`P=16, K=4` = 64)            | **Excellent** (explicitly pushes hard negatives) | `alpha=2.0`, `beta=50.0`, `base=0.5`                                                                      |
| **SupCon (Supervised Contrastive)** | Pulls all same-class views together vs all other-class views in batch                 | **Yes**                                                                | Needs larger batch (`B>=128`) or memory bank | Good                                             | `temperature=0.07`                                                                                        |
| **ProxyAnchor**                     | Proxy-to-sample log-sum-exp with margin `δ` and scale `α`                             | Single proxy/class (unless multi-proxy)                                | **Yes**                                      | Very Good                                        | `margin=0.1`, `alpha=32.0`                                                                                |

**Recommended Loss Formulation**:

- **Primary (`E3` / `E5`)**: **`SubCenterArcFaceLoss(K=3, margin=20.0°, scale=32.0)`** — `margin=20°` (~0.35 rad) and `scale=32` converge far more smoothly on 100 fine-grained retail SKUs with LoRA than the aggressive face-recognition defaults (`28.6° / 64.0`), which can cause gradient spikes early in training.
- **Combined Hard-Negative Variant (`E6`)**: **`L_total = L_SubCenterArcFace + 0.3 * L_MultiSimilarity(mined_pairs)`** — combines global class-prototype geometry (needed for `PrototypeFitter` and pgvector centroids) with explicit local pair pushing on hard look-alike negatives in every batch!

### 2.5 Hard-Negative Mining for Vietnamese _Tạp Hóa_ Look-Alikes

Random minibatches across 100 SKUs rarely place two confusing siblings in the same batch (probability ~1% per pair), so the model wastes gradient steps separating easy negatives (e.g., _Lavie water_ vs _Omo detergent_).

**Vietnamese _Tạp Hóa_ Confusion Families to Explicitly Tag**:

- **Instant noodles**: Hảo Hảo Tôm Chua Cay (pink) vs Sa Tế Hành Tím (purple) vs Mì Xào Khô (orange) vs Gà Vàng (yellow); Omachi Xốt Bò Hầm vs Sườn Hầm Ngũ Quả vs Tôm Chua Cay.
- **Carbonated drinks**: Coca-Cola Classic vs Coca-Cola Zero Sugar vs Coca-Cola Light; Pepsi vs Pepsi Không Calo (Chanh); Sting Dâu Tây Đỏ vs Sting Nhân Sâm Vàng; 7Up vs Sprite.
- **Dairy & beverages**: Vinamilk 100% Có Đường vs Ít Đường vs Không Đường; TH True Milk Có Đường vs Ít Đường; Milo hộp 180ml vs 115ml; C2 Trà Xanh Chanh vs Đào vs Táo.
- **Condiments & snacks**: Nước mắm Nam Ngư vs Chin-Su; Tương ớt Chin-Su vs Cholimex; Oishi Tôm Cay vs Phô Mai vs Hành; Lay's Classic vs Nori vs BBQ.

**Three-Layer Hard-Negative Mining Strategy**:

1. **Brand-Family PK Batch Sampler (Data Loader)**: Instead of sampling `P=16` random SKUs (`K=4` images each, `B=64`), sample **4–6 brand families** and include **2–4 sibling SKUs per family** in every batch. This guarantees that _every single gradient step_ contains true flavor/sugar-free/size look-alikes.
2. **Online Pair Mining (`MultiSimilarityMiner(epsilon=0.1)`)**: Inside each brand-family batch, mine only semi-hard / hard negative pairs whose cosine similarity exceeds `min_pos_sim - 0.1` and hard positives whose similarity is below `max_neg_sim + 0.1`.
3. **Periodic Offline Confusion Mining (every 3 epochs)**: Compute the 100×100 validation cosine confusion matrix, extract the top-20 most-confused SKU pairs `(A, B)`, and boost their co-sampling probability in the PK sampler for the next 3 epochs.
4. **Synergy with Production `PrototypeFitter` (`finetune.rs`)**: `PrototypeFitter` runs on-the-fly per store (`center - w * neg` for `w ∈ {0.05, 0.10, 0.20, 0.35}` on 3–15 positives and ≤20 negatives). When the global SigLIP2 backbone is fine-tuned with brand-family hard negatives, sibling SKUs become nearly orthogonal in the 768-d space—making `PrototypeFitter` dramatically more accurate and raising auto-match coverage at ≥95% precision.

### 2.6 Input Resolution, Preprocessing & Test-Time Augmentation (TTA)

| Factor                      | Options                                       | Trade-off Analysis for `taphoa-mini`                                                                                                                                                                                                                                  | Recommendation                                                                                                                   |
| --------------------------- | --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| **Input Resolution**        | `112px` vs `168px` vs `224px`                 | At `112px`, small Vietnamese flavor text ("Ít Đường", "Không Calo", "Tôm Chua Cay") spans only 4–8 px and is illegible (explaining DINOv2 112px's 35.9% vs 224px's 51.5%). Replacing MobileSAM (1.6s) with YOLO11 (~90ms) frees 1.5s, making **224px** viable on CPU. | **224px** for SigLIP2 B/16 (native fixed grid 14×14=196 patches) and **224px** (or **168px** fast fallback) for DINOv2 ViT-S/14. |
| **Resize Geometry**         | **Letterbox** vs Stretch                      | Bottles (Lavie 500ml, Sting) and thin sachets/gum have 1:3 aspect ratios. Stretch distorts brand logos and fonts; letterbox (`crop.rs::normalize_with_stats`) pads with rounded model mean (`[128,128,128]` for SigLIP2).                                             | **Letterbox (`letterbox: true`)** for all fine-tuned models. Match training preprocessing byte-for-byte with `crop.rs`!          |
| **Enrollment Augmentation** | 7-view `index_augmentations` (`crop.rs`)      | Already built into production (`original`, `rot90/180/270`, `occlude_tl`, `occlude_br`, `far48`). Costs 0 ms at checkout time.                                                                                                                                        | **Keep enabled** for enrollment; mirror rotations/occlusions during metric-learning training.                                    |
| **Query-Time TTA**          | 1-crop vs 2-crop (orig + hflip or 0%/12% pad) | 2-crop TTA doubles embed latency (+240 ms/item) and flips text backwards (hurting SigLIP2 OCR!). Tight+padded 2-crop TTA (`pad=0.04` + `pad=0.12`) is text-safe and adds +1–2% Top-1 on occluded crops.                                                               | **1-crop default**; optional **2-crop multi-pad TTA** _only_ on `ambiguous` detections (top-1 margin < 0.05) to bound latency.   |

---

## Part 3 — ONNX Export & Rust `ort` Compatibility Contract

Production runs **`ort = "=2.0.0-rc.15"`** dynamically linked against **`libonnxruntime.so.1.23.2`** (`apps/backend/scripts/fetch-onnxruntime.sh`) with `GraphOptimizationLevel::All`, `ORT_SPINNING=0`, and `Provider::Cpu` (or optional `Provider::Cuda`).

### 3.1 Embedder Drop-In Contract (`apps/backend/crates/recognition/src/embed.rs`)

To drop a fine-tuned embedder straight into `OnnxEmbedder::load_with_spec` with **zero Rust code changes** (only bumping `model_id` / env path), the exported ONNX graph **must** satisfy this exact contract:

| Contract Field                | SigLIP2 B/16 (`ModelSpec::siglip2()`)                                 | DINOv2 ViT-S/14 (`ModelSpec::dinov2(side)`)                                | Notes / Invariants in `embed.rs`                                                        |
| ----------------------------- | --------------------------------------------------------------------- | -------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| **Input Name**                | `"pixel_values"`                                                      | `"pixel_values"`                                                           | Hardcoded in `embed.rs:270`                                                             |
| **Input Shape & Dtype**       | `[B, 3, 224, 224]`, `float32`                                         | `[B, 3, S, S]`, `float32` (`S ∈ [56..=224], S % 14 == 0`)                  | Dynamic axis `0` (`batch_size`); production chunks by `batch = 8`                       |
| **Color & Layout**            | RGB, NCHW                                                             | RGB, NCHW                                                                  | Decoded via `image::RgbImage`                                                           |
| **Resize & Padding**          | **Letterbox** (`CatmullRom`), pad RGB `[128, 128, 128]`               | **Stretch** (`CatmullRom`), no pad _(or update `ModelSpec` for letterbox)_ | Exact match to `crop.rs::normalize_with_stats` / `normalize_into`                       |
| **Normalization**             | `mean = [0.5, 0.5, 0.5]`, `std = [0.5, 0.5, 0.5]`                     | `mean = [0.485, 0.456, 0.406]`, `std = [0.229, 0.224, 0.225]`              | Applied to `[0.0, 1.0]` pixels                                                          |
| **Output Name**               | **`"output"`**                                                        | **`"last_hidden_state"`**                                                  | Hardcoded in `embed.rs:52` & `embed.rs:70`                                              |
| **Output Shape & Dtype**      | `[B, 768]`, `float32`                                                 | `[B, T, 384]`, `float32` (`T = 1 + (S/14)^2`)                              | Checked strictly in `embed.rs:277-284`                                                  |
| **Pooling & Normalization**   | `Pooling::Pooled` (reads `sample[..768]`, then L2-normalizes in Rust) | `Pooling::Cls` (reads token 0 `sample[..384]`, then L2-normalizes in Rust) | Output must be finite & non-zero; L2-norm inside ONNX is harmless/idempotent            |
| **ONNX Opset**                | **17** (supported up to 21 by ORT 1.23.2)                             | **17**                                                                     | Matches `2026-11-02-embedders.md` pinned recipe                                         |
| **Model Identity Versioning** | New identity e.g. `siglip2-b16-224-taphoa-v1/lb224`                   | New identity e.g. `dinov2-vits14-taphoa-v1/224`                            | Distinct identity isolates pgvector rows during rollout (`1306_siglip2_embeddings.sql`) |

> **Critical Export Gotcha**: When exporting a LoRA-tuned SigLIP2 model, **always** call `peft_model.merge_and_unload()`, wrap `vision_model(pixel_values).pooler_output`, and set `input_names=["pixel_values"]`, `output_names=["output"]` (NOT `"embeddings"` or `"pooler_output"`). Export **without** external data files (`save_as_external_data=False`, <2 GB limit is easily met at 372 MB) so `fetch-models.sh` remains a single SHA-256 checksummed `.onnx` file.

### 3.2 Future Detector Contract (`YoloSegmenter` in `apps/backend/crates/recognition/src/lib.rs`)

`apps/backend/crates/recognition/src/lib.rs:130-135` already defines `pub struct YoloSegmenter; impl Segmenter for YoloSegmenter`. The recommended ONNX contract for implementing `YoloSegmenter`:

| Contract Field              | YOLO11n / YOLO11s (`nc=1`, raw)                                                                                                      | RT-DETRv2-S (`nc=1`, NMS-free)                                                                                                    |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| **Input Name**              | `"images"`                                                                                                                           | `"images"` (+ optional `"orig_target_sizes"`)                                                                                     |
| **Input Shape & Dtype**     | `[1, 3, 640, 640]`, `float32`                                                                                                        | `[1, 3, 640, 640]`, `float32`                                                                                                     |
| **Preprocessing**           | RGB NCHW in `[0.0, 1.0]`, aspect-preserving letterbox padded with `114/255`                                                          | RGB NCHW in `[0.0, 1.0]` (or ImageNet mean/std per HuggingFace config), letterbox or resize                                       |
| **Output Name & Shape**     | `"output0"`, `[1, 5, 8400]` (`[cx, cy, w, h, conf]` in 640-space)                                                                    | `"logits"` `[1, 300, nc]` + `"boxes"` `[1, 300, 4]` (normalized `cx, cy, w, h`)                                                   |
| **Post-Processing in Rust** | Filter `conf >= min_score`, convert `cx,cy,w,h` → unletterboxed photo `[x, y, w, h]`, run existing `filter_and_nms()` (`lib.rs:215`) | Sigmoid on logits, filter `score >= min_score`, rescale boxes to photo `[x, y, w, h]` (no NMS needed; optional dedup at IoU 0.75) |
| **ONNX Opset**              | **17** (`simplify=True`, `dynamic=False` for fastest CPU static-shape fusion)                                                        | **17**                                                                                                                            |

**Why Raw `[1, 5, 8400]` Over Baked-In ONNX NMS for YOLO11**: Exporting raw `[1, 5, 8400]` keeps `min_score`, `nms_iou`, `min_area`, and `max_area_ratio` dynamically configurable via environment/options in Rust (matching `SamOptions`) and avoids `NonMaxSuppression` EP quirks across CPU vs CUDA.

### 3.3 Quantization Feasibility on CPU (`ort 1.23.2`)

| Model Family                | FP32 (CPU)                                        | FP16 (CPU / CUDA)                                                    | Dynamic INT8 (CPU)                                                                    | Static INT8 QDQ (CPU)                                                                                                                                | Verdict for `taphoa-mini`                                                          |
| --------------------------- | ------------------------------------------------- | -------------------------------------------------------------------- | ------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| **SigLIP2 B/16 (ViT)**      | **76.2% Top-1** _(measured)_, 242 ms/crop, 372 MB | **CUDA only** (x86 CPU without AVX-512 FP16 upcasts to FP32, slower) | **57.1% Top-1 (-19.02 pp)** — **REJECTED** in B5 (`2026-11-02-siglip2-production.md`) | Unverified; typically -2 to -5 pp on ViT unless SmoothQuant / QAT is used                                                                            | **Ship FP32 on CPU**; use FP16 only if `INFERENCE_PROVIDER=cuda`                   |
| **DINOv2 ViT-S/14 (ViT)**   | 88.5 MB, 164 ms/crop (224px)                      | CUDA only                                                            | Expect -3 to -8 pp drop on fine-grained margins                                       | Requires QAT for <1% drop                                                                                                                            | **Ship FP32 on CPU** (already small at 88.5 MB)                                    |
| **YOLO11n / YOLO11s (CNN)** | 10.6 / 37.8 MB, 56 / 90 ms                        | CUDA only (~2.5 ms on T4)                                            | Not recommended (convs lose calibration)                                              | **Viable**: QDQ Static INT8 with 200–300 real+synth calibration images typically loses **<1.0% mAP50** and runs **1.6–2.0× faster** on x86 VNNI CPUs | **Benchmark FP32 first** (already <100 ms); test Static INT8 QDQ as optional bonus |
| **ConvNeXt-Tiny (CNN)**     | 112 MB, ~80 ms/crop                               | CUDA only                                                            | Moderate                                                                              | **Viable** (<1.5% Top-1 drop with QDQ calibration)                                                                                                   | Good fallback if CPU budget tightens                                               |

### 3.4 Mandatory ONNX Parity Verification Gate (Before Saving Artifacts)

Every exported `.onnx` model in Colab (`#486`) must pass this automated verification check against `onnxruntime==1.23.2`:

1. `onnx.checker.check_model(path)` passes with **opset 17** and zero external tensor files.
2. Input/output tensor names, ranks, and dtypes match §3.1 / §3.2 exactly.
3. **Numerical parity** on 16 real/synthetic test images:
   - Embedder: `min(cosine_sim(pytorch_l2, ort_l2)) >= 0.9999` and `max_abs_diff < 1e-4`.
   - Detector: `max_abs_diff(raw_output) < 1e-3` and IoU >= 0.999 on top-20 boxes.
4. Compute and log `sha256sum` + file size + CPU 4-thread latency (`ort.SessionOptions(intra_op_num_threads=4)`).

---

## Part 4 — Concrete Colab GPU (L4 / T4) Experiment Plan (for Issue #486)

### 4.1 Dataset Split & Leakage Rules

To evaluate both **closed-set 100-SKU accuracy (A1)** and **open-set generalization (new store SKUs)**:

- **SKU Split**:
  - **85 Seen SKUs** (including all major Vietnamese look-alike families: Hảo Hảo, Coca/Zero, Sting Red/Gold, Vinamilk, Chin-Su/Nam Ngư, etc.): split per SKU into **Train** (real + synthetic crops/scenes), **Enrollment Gallery** (3–8 clean reference photos/SKU, strictly disjoint from queries), and **Val/Test Queries** (held-out real photos + multi-item synthetic checkout scenes).
  - **15 Held-Out Open-Set SKUs** (never seen during detector or embedder training): used solely to measure **Open-Set Detector Recall**, **Zero-Shot Open-Set Embedder Top-1**, and **Unknown Rejection AUROC**.
- **Global Seed**: `seed = 42` across Python, NumPy, PyTorch, Ultralytics, and data splits.

### 4.2 Ordered Experiment Matrix

#### Track A — Product Detector Experiments (640×640, Class-Agnostic `nc=1` unless noted)

| Run ID | Model                          | Init / Mode                                    | Key Training Config                                                                               | Est. Time (L4 / T4) | Purpose                                                             |
| ------ | ------------------------------ | ---------------------------------------------- | ------------------------------------------------------------------------------------------------- | ------------------- | ------------------------------------------------------------------- |
| **D0** | Pretrained YOLO11s (COCO)      | Zero-shot (all classes collapsed to `product`) | No training                                                                                       | 1 min               | Pretrained baseline (measures COCO domain gap on VN _tạp hóa_)      |
| **D1** | **YOLO11n** (`nc=1`)           | COCO pretrained → Fine-tuned                   | 30 epochs, `imgsz=640`, `batch=32`, AdamW `lr=1e-3`, Mosaic (`close_mosaic=10`), Copy-Paste `0.3` | 4 min / 8 min       | Fast CPU detector candidate (~56 ms CPU)                            |
| **D2** | **YOLO11s** (`nc=1`)           | COCO pretrained → Fine-tuned                   | 30 epochs, `imgsz=640`, `batch=32`, AdamW `lr=1e-3`, Mosaic + Copy-Paste + Albumentations         | 6 min / 12 min      | **Primary detector candidate** (~90 ms CPU)                         |
| **D3** | **RT-DETRv2-S** (`nc=1`)       | COCO pretrained → Fine-tuned                   | 25 epochs, `imgsz=640`, `batch=16`, AdamW `lr=1e-4` (backbone `1e-5`)                             | 8 min / 15 min      | **Apache-2.0 NMS-free challenger** for dense overlapping piles      |
| **D4** | YOLO11s (`nc=100` → collapsed) | COCO pretrained → Fine-tuned                   | Same as D2, 100 SKU classes; evaluate both 100-class and collapsed `nc=1`                         | 6 min / 12 min      | Ablation: does closed-set supervision help or hurt open-set recall? |

#### Track B — Product Embedder Experiments (224×224 Letterbox, 7-View Enrollment Gallery)

| Run ID | Backbone                    | Fine-Tuning Method                                       | Metric Loss & Mining                                                                                     | Est. Time (L4 / T4) | Purpose                                                          |
| ------ | --------------------------- | -------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------- | ---------------------------------------------------------------- |
| **E0** | **DINOv2 ViT-S/14** (384-d) | Frozen (112px & 224px)                                   | None                                                                                                     | 1 min               | Production default baseline                                      |
| **E1** | **SigLIP2 B/16** (768-d)    | Frozen (224px letterbox)                                 | None                                                                                                     | 1 min               | Production retrieval-v2 baseline                                 |
| **E2** | DINOv2 ViT-S/14 (384-d)     | LoRA (`r=16, α=32`) on QKV+proj                          | Sub-Center ArcFace (`K=3, m=20°, s=32`) + Brand-Family PK (`P=16, K=4`)                                  | 4 min / 7 min       | Lightweight 384-d fine-tuned challenger                          |
| **E3** | **SigLIP2 B/16** (768-d)    | **LoRA (`r=16, α=32`)** on QKV+out + unfreeze MAP `head` | **Sub-Center ArcFace (`K=3, m=20°, s=32`)** + Brand-Family PK (`P=16, K=4`)                              | 6 min / 10 min      | **Primary fine-tuned embedder candidate**                        |
| **E4** | SigLIP2 B/16 (768-d)        | **DoRA (`r=16, α=32`)** vs **Last-2 Blocks Unfrozen**    | Sub-Center ArcFace (`K=3, m=20°, s=32`) + Brand-Family PK                                                | 6 min / 10 min      | Strategy ablation (DoRA directional updates vs partial unfreeze) |
| **E5** | **SigLIP2 B/16** (768-d)    | Best of E3/E4                                            | **Sub-Center ArcFace + `0.3 × MultiSimilarityLoss` (`MultiSimilarityMiner`)** + Offline Hard-Neg Refresh | 7 min / 12 min      | **Look-alike hard-negative optimization**                        |
| **E6** | **ConvNeXt-Tiny** (768-d)   | Last-2 Stages + GeM (`p=3`)                              | Sub-Center ArcFace + MS Loss                                                                             | 5 min / 9 min       | Fast CPU CNN challenger (~80 ms/crop, INT8-friendly)             |

#### Track C — End-to-End Detect-then-Embed Benchmarks (ONNX Runtime CPU/GPU)

| Run ID | Pipeline                                                                                    | Purpose                                                        |
| ------ | ------------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| **S0** | Pretrained YOLO11s (`D0`) + Frozen DINOv2 112px (`E0`)                                      | End-to-end un-tuned baseline                                   |
| **S1** | Pretrained YOLO11s (`D0`) + Frozen SigLIP2 224px (`E1`)                                     | End-to-end frozen retrieval-v2 baseline                        |
| **S2** | **Best Tuned Detector (`D2` or `D3`) + Best Tuned Embedder (`E5`) + `PrototypeFitter` sim** | **Target tuned production candidate** (exported ONNX verified) |

**Total Colab GPU Runtime Estimate**:

- **Colab L4 (24 GB VRAM)**: **~32–38 minutes** for the full matrix (`D0–D4` + `E0–E6` + `S0–S2` + ONNX export & parity).
- **Colab T4 (16 GB VRAM, `bf16` → `fp16` mixed precision)**: **~45–55 minutes** (or **~25–30 minutes** if running the core subset `D0, D1, D2, E0, E1, E2, E3, E5, S0–S2` first).

### 4.3 Evaluation Metrics & Acceptance Gates

| Stage           | Metric                                                               | Acceptance Gate (Promotion to Production Candidate)             |
| --------------- | -------------------------------------------------------------------- | --------------------------------------------------------------- |
| **Detector**    | `mAP@50` / `mAP@50-95` (all scenes)                                  | `mAP@50 >= 0.90`, `mAP@50-95 >= 0.70`                           |
| **Detector**    | `Recall@IoU0.5` (overall & small items `<32px`)                      | Overall `>= 0.92`, Small-item `>= 0.85`                         |
| **Detector**    | **Open-Set Recall** (15 unseen SKUs)                                 | `>= 0.88` (proves class-agnostic generalization)                |
| **Detector**    | CPU ONNX Latency (4 threads, 640px)                                  | `<= 150 ms` (YOLO11s/n) or `<= 250 ms` (RT-DETRv2-S)            |
| **Embedder**    | **Seen-SKU Top-1 / Top-5** (held-out queries)                        | **Top-1 >= 90.0%** (A1 PRD target), Top-5 `>= 97.0%`            |
| **Embedder**    | **Look-Alike Family Top-1** (within-brand sibling test)              | `>= 85.0%` (and `+15 pp` over frozen SigLIP2 `E1`)              |
| **Embedder**    | **Open-Set Unseen-SKU Top-1** (15 unseen SKUs)                       | **No regression** vs frozen SigLIP2 `E1` (within `-1.0 pp`)     |
| **Embedder**    | **Open-Set Unknown AUROC** (enrolled vs non-enrolled)                | `>= 0.90`                                                       |
| **End-to-End**  | **Detect-then-Embed Checkout F1** (IoU >= 0.5 AND correct Top-1 SKU) | **`>= 0.88` F1** (and **>= 90.0%** Top-1 on matched detections) |
| **End-to-End**  | **Projected 4-vCPU Scan Latency** (1 detector + 5 crops)             | **`<= 1.5 s` inference** (`< 3.0 s` total with upload/DB)       |
| **ONNX Parity** | Cosine similarity (PyTorch vs ORT 1.23.2)                            | `>= 0.9999`, `max_abs_diff < 1e-4`, opset 17                    |

### 4.4 Pinned Colab Environment & Core Hyperparameters

```text
# Colab GPU (Python 3.11 / 3.12, CUDA 12.4) — Pinned Compatible Stack
torch==2.6.0
torchvision==0.21.0
ultralytics==8.3.96          # YOLO11n/s & RT-DETR training + ONNX export
transformers==4.51.3         # Matches repo's pinned SigLIP2 / DINOv2 export version
timm==1.0.15                 # ConvNeXt-Tiny & DINOv2 utilities
peft==0.15.1                 # LoRA / DoRA + merge_and_unload()
pytorch-metric-learning==2.8.1  # SubCenterArcFaceLoss, MultiSimilarityLoss, MultiSimilarityMiner
albumentations==2.0.5        # Photometric / blur / JPEG augmentations
onnx==1.17.0                 # Matches repo's pinned opset 17 export
onnxslim==0.1.48             # Graph simplification for YOLO11 ONNX
onnxruntime==1.23.2          # Exact match to production apps/backend/scripts/fetch-onnxruntime.sh
scikit-learn==1.6.1          # AUROC, confusion matrices
faiss-cpu==1.10.0            # Fast exact cosine gallery eval
```

**Core Embedder Training Hyperparameters (`E3`–`E5`)**:

- **Optimizer**: `AdamW`, backbone LoRA `lr = 2e-4`, MAP `head` `lr = 1e-4`, `SubCenterArcFace` proxy weights `lr = 1e-3`, `weight_decay = 1e-2`.
- **Schedule**: Cosine annealing with 10% linear warmup over **15 epochs** (early stopping on validation Look-Alike Top-1 + Open-Set Top-1 harmonic mean).
- **Batching**: Brand-Family PK Sampler (`P = 16` SKUs × `K = 4` views = `64` crops/batch), `amp` (`bf16` on L4, `fp16` on T4), gradient clip `1.0`.
- **Crop Augmentations (Training)**: Letterbox 224px (matching `crop.rs`), `RandomResizedCrop` / `Affine` (mild ±15°), `ColorJitter(0.2, 0.2, 0.2, 0.05)`, `RandomErasing(p=0.35, scale=(0.05, 0.25))` (simulates counter occlusion), `GaussianBlur(p=0.2)`, `JPEG compression (60–95)`. **Do NOT use `RandomHorizontalFlip`** for embedder training (flips brand text backwards and degrades SigLIP2's OCR advantage!).
