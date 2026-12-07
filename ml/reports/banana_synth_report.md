# Gemini Nano Banana table synthesis and V2 baseline

Issue [#494](https://github.com/datamonsterr/taphoa-mini/issues/494) used the Gemini Developer API model `gemini-3.1-flash-image` (Nano Banana 2). The pilot used synchronous image generation. The production run used the Gemini Files and Batch APIs with image-only output, 4:3 framing and 1K resolution. The SDK listed the existing successful job `batches/295fcbfs4o2r3z57xmnnffwzztjwbe4cpkxo`, and its result was recovered without submitting a second job. Gemini returned 49 images across 45 successful production requests. The first image in each response became the canonical scene, and four alternates are archived separately. All 49 outputs count toward usage.

## Prompt tuning and visual QA

Three pilots reused the same six-SKU collage, inox counter, nominal 55° camera angle, cool fluorescent lighting and light overlap. The fixed setting made the progression easier to inspect. Background diversity and variation in camera angle were exercised in production.

| Prompt | Exact prompt / candidate tokens | Visual review                                                                                                                                                                                                                                                                                                                  |
| ------ | ------------------------------: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| V1     |                     819 / 1,594 | Six foreground items and a recognizable scratched counter. Spacing is close to a product layout. Chin-Su became a red squeeze bottle and Red Bull became a Yellow Edition can.                                                                                                                                                 |
| V2     |                   1,128 / 1,718 | Added scale, contact shadows, Android optics and shop cues. The gold can, pink Hảo Hảo packet and upright dark Chin-Su bottle are closer to the target, though some package copy drifts.                                                                                                                                       |
| V3     |                   1,136 / 1,548 | Specified item count, cashier framing, varied orientations and controlled overlaps. Hảo Hảo overlaps the ChocoPie box, the can lies sideways, and the scratched counter and shop clutter make the composition more plausible. The Red Bull switches to a blue/silver can and some package text becomes invented or anglicized. |

Production retained the V3 prompt and changed its scene parameters. Each request combines one 1020 × 680 JPEG collage, five or six ordered SKU specifications, a table surface, one of four requested camera angles, lighting and an occlusion pattern. SKU and quantity constraints are explicit. Prompts ask for objects resting on the counter with plausible relative scale, miscellaneous clutter away from the foreground, ordinary Android sharpness and exposure, partial edge overlap, and differentiated poses. Cards with retail product specifications fill the collage cells for 32 SKUs with only procedural references. Reference fidelity remains sensitive to small text, flavors, sizes and mass-market look-alikes.

The final batch prompt opens with “Unedited candid photo snapped on a mid-range Android phone” and establishes the Vietnamese shopkeeper's position, counter and camera pitch. It then asks for exactly one unit of each listed SKU. The five checks cover domestic packaging, physical scale and contact shadows, phone optics, product poses and mild occlusion, and scene lighting. The numbered collage supplies product references. The prompt tells Gemini to keep the collage's grid and cutout background out of the photo. [Prompt implementation](../scripts/banana_synth_pipeline.py)

The pilot collage itself contains mismatches, including M&M’s reference photos in the Doublemint tile. V3 tells Gemini to trust a reference tile only when it matches the requested SKU. The three pilots still rendered recognizable Doublemint packs, while the Red Bull variant changed across versions.

A visual scan confirmed examples of all six surfaces. Some outputs missed the requested surface, including wood in place of cardboard or woven mat in scenes 006 and 036. The glass showcase scene 005 duplicates a Swing bag. Reports group by the **requested** surface and angle, and the angles are prompt settings. The dataset contains 250 prompted placements across all 100 catalog SKUs, with two or three placements per SKU. Coverage describes the prompt roster.

![Pilot collage and three tuning iterations](charts/banana_synth/pilot_prompt_tuning.png)

![Reference collage, generated scene, and automated annotations](charts/banana_synth/banana_collage_to_table_pipeline.png)

![Six requested table surfaces and four camera-angle settings](charts/banana_synth/banana_table_backgrounds_and_angles.png)

## Exact usage and estimated cost

| Run                  | Prompt tokens | Candidate tokens | API total tokens | Image outputs | List-rate estimate |
| -------------------- | ------------: | ---------------: | ---------------: | ------------: | -----------------: |
| Three pilot requests |         3,083 |            4,860 |            7,943 |             3 |         $0.2076415 |
| Production batch     |        53,626 |           76,599 |          130,225 |            49 |          $1.692385 |
| Total                |        56,709 |           81,459 |          138,168 |            52 |         $1.9000265 |

Production input comprises 42,016 text and 11,610 image tokens. Its candidate modality metadata reports 54,880 image tokens, or 49 × 1,120. The remaining 21,719 candidate tokens are charged at the text/thinking rate in this estimate. The production responses reported no separate thought-token count. The original pilot logs preserved aggregate usage. The pilot estimate assigns 1,120 image tokens to each returned 1K image and prices its remaining 1,500 candidate tokens at the text/thinking rate.

Using published per-million-token rates of $0.50 input, $3.00 text/thinking output and $60.00 image output for Standard, with $0.25, $1.50 and $30.00 for the historical Batch listing, the production job saved an estimated $1.692385 (50%) against its $3.384770 Standard equivalent. Production cost was $0.03761 per retained scene or $0.00677 per prompted placement. At the Standard per-request cost observed here, putting each of the 250 prompted placements in its own request would cost $18.80428, or 11.11× the batched multi-item estimate. Costs are rate-card estimates. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-image) · [Indexed pricing variant with Batch rates](https://ai.google.dev/gemini-api/docs/pricing?frmapp=yes#gemini-3.1-flash-image) · [Gemini Batch API](https://ai.google.dev/gemini-api/docs/batch-api)

A live `countTokens` probe with the identical V3 pilot text returned 878 tokens for text, 1,136 with the collage, 2,426 with the six separate first views and 3,974 with all 12 separate views. The collage's image-token delta was 258. Separate views added 1,548 or 3,096 image tokens, giving **6× or 12× fewer image-input tokens** with the collage on this pilot. On the full prompt, the reductions were 53.2% and 71.4%. All 45 production requests used exactly 258 image-input tokens apiece. Counting requests produced no images. [Gemini token counting](https://ai.google.dev/gemini-api/docs/tokens)

![Production cost, coverage and V2 QA](charts/banana_synth/banana_cost_and_coverage_eda.png)

## Phone augmentations and auto-labels

Two deterministic variants per raw scene simulate white balance and exposure shifts, directional motion blur, sensor noise, mild perspective changes and JPEG re-encoding. This produced 90 derivatives at zero model cost. D2 and E7 generated class-0 YOLO boxes and SKU-conditioned crop assignments on the 45 canonical scenes. Prompt-constrained assignment scores depend on the supplied SKU roster. Unconstrained metrics search a 100-SKU reference gallery and calculate scene-membership hits. An item can look like the prompted brand while showing a different package variant, and extra foreground objects can make count-based recovery look stronger.

On the canonical set, 45 scenes yielded 340 retained D2 proposals, with **0/45 exact prompted counts**. Every scene reached the legacy cap of prompted count plus two. The one-to-one Hungarian matcher then assigned 250 crops against 250 prompted slots. That 100% assignment fill is a property of the candidate counts and matching step. E7 unrestricted Top-1 hit a prompted SKU on **155/340 proposals (45.59%)**, and Top-3 hit on **213/340 (62.65%)**. Unrestricted Top-1 agreed with the forced assignment on 126/250 assigned crops (50.4%). Mean assigned cosine was 0.4404 and mean unrestricted Top-1 minus runner-up cosine was 0.1604. These annotations are pseudo-labels and the reviewed pilot and batch scenes show package substitutions and duplicate items.

## 100-Image Photorealistic Banana Baseline Benchmark

The seed-42 benchmark contains 45 raw images, 28 first phone variants and 27 second variants, with 557 prompted items across all 100 SKUs. Each of the six table groups contains 16–17 images. The 100 images come from 45 source scenes, and the same reference collection informs generation and the 100-SKU enrollment gallery. This baseline uses photorealistic synthetic images with prompt-level labels.

| Detector             | Proposals | Capped count recovery | Exact / over / under images | Banana ONNX p50 / p95 (ms/image) | Cut-paste mAP50 / IoU recall |
| -------------------- | --------: | --------------------: | --------------------------: | -------------------------------: | ---------------------------: |
| `D1_v2_yolo11n_nc1`  |     1,989 |                100.0% |                  1 / 99 / 0 |                      50.1 / 65.1 |                98.9% / 98.6% |
| `D2_v2_yolo11s_nc1`  |     1,840 |                100.0% |                 0 / 100 / 0 |                    131.2 / 162.2 |                98.9% / 98.6% |
| `D3_v2_rtdetr_l_nc1` |     3,883 |                100.0% |                 0 / 100 / 0 |                    630.7 / 793.3 |                98.9% / 99.6% |

The three detectors retained 1,840–3,883 proposals against 557 prompted placements. Exact counts occurred on at most 1 of 100 images, a strong shift from the clean checkout protocol.

The baseline used confidence >0.25 and retained up to 64 postprocessed proposals per detector. YOLO used NMS at IoU 0.55. Count recovery is the sum of the smaller of detected and prompted counts per image, divided by the total prompted count. Excess detections make the recovery score optimistic, so exact and over-counts are shown alongside it.

| Embedder on identical D2 crops | Banana Top-1 / Top-5 in-scene | Mean top cosine / margin | Banana ONNX mean (ms/crop) | Cut-paste A1 seen Top-1 / Top-5 |
| ------------------------------ | ----------------------------: | -----------------------: | -------------------------: | ------------------------------: |
| `E6_v2_convnext_tiny_gem`      |                 20.1% / 42.3% |            0.378 / 0.082 |                       62.8 |                 100.0% / 100.0% |
| `E7_v2_siglip2_dora_balanced`  |                 34.6% / 57.7% |            0.418 / 0.126 |                      228.8 |                  99.9% / 100.0% |
| `E8_v2_fast_vit_small`         |                 19.2% / 41.2% |            0.350 / 0.066 |                       59.4 |                 100.0% / 100.0% |

Each embedder ran on the same D2 proposals across the 100 images. The recognition pass used the 12 highest-confidence proposals per image when available, selected independently of the prompt (1,175 crops from 1,840 D2 proposals). Detector count metrics use the full retained detection list. **E7 scored the highest in-scene Top-1 at 34.6%.** E7 scored 99.9% exact-SKU Top-1 on the historical labeled A1 seen crops. The Banana scenes introduce detector proposals from shelf clutter and packaging substitutions. Even scene-level matching yields much lower Top-1 under these conditions, and the differing protocols prevent a calibrated point-drop estimate.

D2 + E7 Top-1 was 37.1% on raw images, 33.9% on variant 1 and 31.2% on variant 2. Across requested surfaces, it ranged from 24.5% for glass showcase to 42.3% for ceramic tile. These groups share source scenes, and augmentation scores also reflect the selected subsets and changes in proposal count.

ONNX Runtime ran on AMD Ryzen 5 2600 Six-Core Processor with four intra-op threads and one inter-op thread after warm-up. The table times cover ONNX forward passes. The gallery has 280 reference views, with 128 sharing generation sources across 68 SKUs. Test and gallery files have distinct hashes. The JSON includes full detector pipeline timing, batched embedder pipeline timing, per-image results and background and augmentation breakdowns for each model. E9 had no ONNX export at the model revision. [Full metrics](metrics/banana_baseline_100_metrics.json) · [Benchmark runner](../scripts/banana_baseline_100.py)

![Exact 100-image baseline by model](charts/banana_synth/banana_baseline_100.png)

The historical V2 checkout test used 215 cut-paste images with 1,026 boxed products. The V2 A1 seen retrieval test used 680 labeled crops covering 85 SKUs. Detector IoU recall on that test and Banana's prompt-count recovery use different denominators and answer different questions. Likewise, a labeled crop's exact-SKU Top-1 on A1 and a detection's in-scene SKU hit in Banana use different gallery sizes and match rules. The historical scores are context for the domain shift. [Pinned Hugging Face V2 model revision and metrics](https://huggingface.co/datamonsterr/taphoa-vn-recognition-models/tree/76d31a1eddab06bed40519d4c5c31eacb7030a01/experiments)

## Dataset archive

The private Hugging Face revision contains the 45 canonical scenes and labels, 250 crops, 90 phone-camera derivatives, and four extra batch outputs. The tar also contains `banana_testset_100/` with all 100 images and their portable manifest. The top-level scene manifest, synthesis statistics, and the benchmark manifest and metrics are also available alongside the archive.

Archive size is 69,797,435 bytes. SHA-256 is `682ae055e05e46925a06bc974b8129b3432b0f363cd7f8e4dab3871b68d37c5e`. [Verified dataset revision](https://huggingface.co/datasets/datamonsterr/taphoa-vn-100sku-dataset/tree/67a4cc79dcbc93bed83a761afb2033da494af7ed/v3_banana)
