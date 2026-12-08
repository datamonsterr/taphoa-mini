# Corrected reference gallery v3 build

Built `~/.cache/taphoa-ml/references_100_v3/` by copying v2 and replacing rows for 17 priority SKUs. Nine of 14 unseen SKUs and all eight seen high-priority SKUs now have two verified references each, with at least one real web image. Five unseen SKUs remain unchanged from v2. No evaluation was run; `results.tsv`, `benchmark_manifest.json`, and `eval_harness.py` were not modified.

The requested four-view target is not complete: fixed SKUs have two enrolled images each. Most have `front` plus a conditioned `angle45`; multi-source image pairs are both real. No missing back or tilted view was fabricated. All enrolled candidate images were opened and visually checked. Generated images with visible packaging changes were rejected.

| SKU | Verified usable refs (real / generated) | Source domains | Verified exact pack? | Contact sheet | Unfixed reason |
|---|---:|---|---|---|---|
| `aji-ngon-hat-nem-heo-400g` | 1 / 1 | emartmall.com.vn | Yes | `~/.cache/taphoa-ml/gallery_v3_work/sheets/aji-ngon-hat-nem-heo-400g.jpg` | — |
| `ajinomoto-bot-ngot-454g` | 1 / 1 | ebay.com | Yes | `~/.cache/taphoa-ml/gallery_v3_work/sheets/ajinomoto-bot-ngot-454g.jpg` | — |
| `ban-chai-danh-rang-ps-long-to` | 1 / 1 | bachhoaxanh.com | Yes | `~/.cache/taphoa-ml/gallery_v3_work/sheets/ban-chai-danh-rang-ps-long-to.jpg` | — |
| `bia-saigon-special-can-330ml` | 1 / 1 | 3sach.vn | Yes; 330 ml can, not bottle | `~/.cache/taphoa-ml/gallery_v3_work/sheets/bia-saigon-special-can-330ml.jpg` | — |
| `bo-bai-tay-52-la` | 0 / 0 | — | No | `~/.cache/taphoa-ml/gallery_v3_work/sheets/bo-bai-tay-52-la.jpg` | No exact 52-card deck source found; current v2 references depict unrelated personal-care products. |
| `bot-giat-omo-400g` | 1 / 1 | shopee.vn | Yes; 400 g powder pouch | `~/.cache/taphoa-ml/gallery_v3_work/sheets/bot-giat-omo-400g.jpg` | — |
| `chao-tuoi-sg-food-thit-bam-240g` | 0 / 0 | — | No | `~/.cache/taphoa-ml/gallery_v3_work/sheets/chao-tuoi-sg-food-thit-bam-240g.jpg` | Search found a 270 g baby pumpkin variant and unrelated packs, not the exact 240 g minced-pork pouch. |
| `cool-air-gum-bac-ha` | 1 / 1 | satomart.vn | Yes; 11.6 g blister | `~/.cache/taphoa-ml/gallery_v3_work/sheets/cool-air-gum-bac-ha.jpg` | — |
| `dau-phong-tan-tan-cot-dua-90g` | 0 / 0 | — | No | `~/.cache/taphoa-ml/gallery_v3_work/sheets/dau-phong-tan-tan-cot-dua-90g.jpg` | Search found other coconut peanut sizes/flavors, not the catalogued 90 g da-cá coconut pack. |
| `hao-hao-mi-xao-tom-hanh-75g` | 1 / 1 | fairmart.app | Yes; 75 g shrimp-onion stir-fry pack | `~/.cache/taphoa-ml/gallery_v3_work/sheets/hao-hao-mi-xao-tom-hanh-75g.jpg` | — |
| `knorr-hat-nem-thit-than-400g` | 2 / 0 | coopsmile.vn, shopee.vn | Yes; 400 g pork loin/bone/marrow seasoning | `~/.cache/taphoa-ml/gallery_v3_work/sheets/knorr-hat-nem-thit-than-400g.jpg` | — |
| `aquafina-water-pet-500ml` | 2 / 0 | 3fmart.com, kidsplaza.vn | Yes; 500 ml PET bottle | `~/.cache/taphoa-ml/gallery_v3_work/sheets/aquafina-water-pet-500ml.jpg` | — |
| `banh-mi-tuoi-kinh-do-bo-sua-80g` | 1 / 0 | openfoodfacts.org | Yes, one verified real front only | `~/.cache/taphoa-ml/gallery_v3_work/sheets/banh-mi-tuoi-kinh-do-bo-sua-80g.jpg` | One exact real 80 g Ổ Sữa photo; generated angle introduced incorrect package text, so SKU stays unfixed. |
| `cosy-marie-136g` | 1 / 0 | openfoodfacts.org | Yes, one verified real only | `~/.cache/taphoa-ml/gallery_v3_work/sheets/cosy-marie-136g.jpg` | One exact Cosy Marie image; generated edit changed wrapper design, so SKU stays unfixed. |
| `chinsu-nuoc-mam-ca-hoi-500ml` | 1 / 1 | shopee.com.my | Yes; 500 ml salmon-flavored fish sauce | `~/.cache/taphoa-ml/gallery_v3_work/sheets/chinsu-nuoc-mam-ca-hoi-500ml.jpg` | — |
| `modern-lau-thai-tom-ly-65g` | 1 / 1 | webtaphoa.vn | Yes; 65 g Thai shrimp hotpot cup | `~/.cache/taphoa-ml/gallery_v3_work/sheets/modern-lau-thai-tom-ly-65g.jpg` | — |
| `neptune-light-dau-an-1l` | 2 / 0 | genshai.com.vn, npptoantam.com | Yes; Neptune Light 1 L | `~/.cache/taphoa-ml/gallery_v3_work/sheets/neptune-light-dau-an-1l.jpg` | — |
| `warrior-dau-can-325ml` | 1 / 1 | pharmacity.vn | Yes; strawberry 325 ml can | `~/.cache/taphoa-ml/gallery_v3_work/sheets/warrior-dau-can-325ml.jpg` | — |
| `doublemint-gum-5-thanh` | 1 / 1 | thqvietnam.com | Yes; 5-stick pack | `~/.cache/taphoa-ml/gallery_v3_work/sheets/doublemint-gum-5-thanh.jpg` | — |
| `pepsi-can-320ml` | 2 / 0 | vinbrand.com.vn, bachhoaxanh.com | Yes; Pepsi Cola 320 ml can, front and back | `~/.cache/taphoa-ml/gallery_v3_work/sheets/pepsi-can-320ml.jpg` | — |
| `tam-thai-tu-nuoc-tuong-500ml` | 1 / 1 | winmart.vn | Yes; Nhất Ca 500 ml soy sauce | `~/.cache/taphoa-ml/gallery_v3_work/sheets/tam-thai-tu-nuoc-tuong-500ml.jpg` | — |
| `muoi-iot-bac-lieu-500g` | 1 / 1 | 3sach.vn | Yes; Bạc Liêu iodized salt 500 g | `~/.cache/taphoa-ml/gallery_v3_work/sheets/muoi-iot-bac-lieu-500g.jpg` | — |

The counts show verified usable references; unfixed SKUs also retain their full v2 rows, including rows the v2 audit found wrong. Generated views have `origin: generated_from_real`, `source_url` of their conditioning product listing, and `parent_ref` pointing to the real image. Full row-level provenance is in `~/.cache/taphoa-ml/references_100_v3/PROVENANCE.json`. Unfixed SKUs retain their original v2 reference rows.

The cutout step used tight product crops on a light-grey background, not alpha background removal. `rembg` was unavailable; these crop PNGs are recorded as such in each index row.

Retailer and marketplace photos are for internal evaluation only. Do not redistribute or publish them. Generated files inherit the source packaging and should also remain within this internal evaluation gallery.

Evaluate with the existing harness only when ready; this command was recorded but not run:

```sh
python ml/autoresearch/eval_harness.py --gallery ~/.cache/taphoa-ml/references_100_v3 ...
```
