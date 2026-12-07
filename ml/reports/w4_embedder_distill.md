# W4 embedder distillation

The frozen bake-off used the 35 `photoreal_train` scenes on the GTX 1060. Each candidate used locked harness enrollment with 240-gray matte, 128-gray letterboxing and four references per SKU at most. SKU accuracy is crop-weighted. Clutter AUROC compares 147 annotated product crops against 145 windows outside annotated product boxes. Latency is the median of five warmed five-crop PyTorch CPU batches at four threads under concurrent host load.

| Backbone                            | Overall Top-1 / Top-5 | 53 photo-ref Top-1 / Top-5 | 32 procedural-only Top-1 / Top-5 | Clutter AUROC | CPU 5-crop latency |
| ----------------------------------- | --------------------: | -------------------------: | -------------------------------: | ------------: | -----------------: |
| `google/siglip2-base-patch16-256`   |       60.54% / 79.59% |            71.91% / 89.89% |                  43.10% / 63.79% |        0.7197 |            29.70 s |
| `google/siglip2-base-patch16-384`   |       61.22% / 78.23% |            70.79% / 88.76% |                  46.55% / 62.07% |        0.6871 |            35.85 s |
| `facebook/dinov2-base`              |       19.73% / 40.82% |            32.58% / 67.42% |                    0.00% / 0.00% |        0.9602 |            21.47 s |
| `google/siglip2-so400m-patch14-384` |       63.27% / 80.27% |            67.42% / 86.52% |                  56.90% / 70.69% |        0.8732 |            61.11 s |

SigLIP2-256 was selected as the student. SigLIP2-384 ranked one additional crop first out of 147. The 256 model had higher Top-5 and clutter AUROC and took less CPU time.

The seen-only bundle contains 2,516 rows from 245 clean Phase 3 scenes, 35 verified photoreal training scenes, and 230 gallery references. It includes 628 photographic alpha occlusions and 280 clutter crops. The two frozen teachers ran on the GTX 1060. Their independently unit-normalized features were concatenated, then normalized again into 1,920 dimensions.
