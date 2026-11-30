# One-trip enrollment

Status: Behind a flag (`EXPO_PUBLIC_ONE_TRIP_ENROLL`, default off) · Roadmap R4 · Split from
draft PR #301 ([object capture](https://github.com/datamonsterr/taphoa-mini/pull/301)) · Date: 2026-11-25

## Goal

Enroll a new product in one trip: one shutter press takes the photos, then one spoken phrase
fills name and price, then save. Gates from #301's object-capture spec:

| #   | Gate                                                         | How it is read                                  |
| --- | ------------------------------------------------------------ | ----------------------------------------------- |
| C1  | Median of 10 timed enrollments on a mid-range Android ≤ 16 s | `enroll.one_trip_completed` log / PostHog event |
| C3  | Identify p95 shutter-to-result ≤ 8 s, WAN included           | `scan.tap_to_result` log / PostHog event        |

## Flow (flag on)

```
tag toggle on (purple)
  -> shutter once: 3 photos, 700 ms apart ("Xoay sản phẩm" strip hint)   [C1 clock starts]
       each photo, in the background: downsize 1024 -> POST /v1/images (enrollment)
         -> POST /v1/segment/points with one centre point -> accepted reference
       cut-outs run one at a time (the server has one inference slot) and retry a 503
  -> sheet opens right after the third photo; title counts references (0/3 .. 3/3)
  -> "Nói tên và giá": one phrase ("mì hảo hảo năm nghìn") -> POST /v1/voice/utterances
       mode=transcribe -> parsed on the phone into name and price -> form prefilled
     typing stays available; no-speech / failure says so and leaves the form editable
  -> "Lưu sản phẩm" -> POST /v1/products with the 3 references        [C1 clock stops]
```

With the flag off nothing changes: each shutter press takes one photo and opens the point
prompt (see `quick-enroll.md`). With the flag on, the point prompt is still used for extra angles
from the sheet's camera tile; the shutter starts a one-trip capture only while no shot is held.

## Decisions

- **Existing endpoints only.** No backend change, no new model. `#301` added a keyframe
  enrollment API (8–24 frames, farthest-point sampling, migration 1603), a `mode=product` voice
  parser (migration 1604) and SigLIP2 (about +355 MiB image, 1.34 GiB RSS). None is needed for the
  flow above; the references stay the 3..8 `references` payload the server already accepts.
- **Centre point instead of a tap.** The seller holds the product in the middle of the frame, so
  SAM is prompted at the photo centre. A photo whose cut-out fails is dropped and the seller is
  told to add an angle from the sheet.
- **Phone-side name/price split.** The server transcribes (`mode=transcribe`, already used by
  the chat microphone); `parseNamePrice` reads the trailing Vietnamese amount ("năm nghìn",
  "mười lăm nghìn", "hai chục", "15k", "12.000đ", "năm nghìn rưỡi"). A trailing number without a
  scale word stays in the name ("coca 330").
- **Not ported from #301:** live ML Kit object boxes and tracking, tap-a-box lock, auto keyframes
  by sharpness, coverage ring, spoken prompts, phone boxes in scans, kNN voting. They need a local
  native ML Kit object-detection module (R3 ships barcode and text only) and the retrieval v2 work.

## Video keyframes (epic #437)

Decision: **video keyframes use the existing enrollment payload. No backend change, no
migration, no new model.** The #301 keyframe endpoint is not ported.

Payload (same as the photo burst):

1. For each keyframe: `POST /v1/images` (purpose `enrollment`), then `POST /v1/segment/points`
   with one positive point at the tracked box centre; keep the cut-out image id and bbox.
2. `POST /v1/products` with `references: [{image_id, cutout_image_id, bbox}, ...]`.

The phone sends **K = 6 by default, at most 8** (`MAX_IMAGES`; the server answers 409
`image_limit` for 9, 422 for fewer than 3 = `MIN_REFERENCES`). Pick sharp, diverse frames on the
phone; the server does no frame selection.

With the three enrollment flags enabled, the Android native camera supplies tracked boxes and a
16×16 thumbnail from the frame's Y plane. The detector warms up on entry to quick enrollment,
and the shutter starts a four-second search. When no
product locks before the deadline, the detector is unavailable, or capture ends with fewer than
three confirmed keyframes, the shutter runs the R4 three-photo burst. Selected video stills
enter the segmentation queue in selection order. The voice sheet opens when capture ends and
lets the seller fill in the product while the cut-outs finish.

### Evidence

- Every reference is embedded, twice. The index job embeds the bbox crop and the cut-out of
  each reference (`kind` `crop` and `cutout`), so 8 references give 16 embeddings plus one
  prototype (mean of all of them, `reference_count` 8). Search takes the best of the nearest
  embeddings and the prototype, so extra references only add match points. Nothing is capped or
  down-sampled below 8.
- Test `quick_enroll_eight_video_references_are_all_indexed_and_identifiable`
  (`apps/backend/crates/api/tests/catalog.rs`): enrolls 8 references, checks 8 ordered
  `product_images` rows, 16 embeddings over 8 images, prototype count 8, and that the 8th frame
  alone finds the product (409 `duplicate_suspected`, similarity above 0.99) although only the
  first reference is embedded while the request runs. It uses the mock embedder, so it proves
  the plumbing, not retrieval quality.
- Retrieval quality of 8 video frames against the 3-photo burst is **not measured**. The eval
  tooling (`apps/backend/scripts/eval-recognition.sh`, `recognition-evidence.md`) needs the
  embedder weights and an owner-supplied labelled dataset (see that file: none is in the repo,
  and `PRD` A1 is still open). Measure it on the test backend with the R4 owner run (C1/C3)
  before turning the video flow on by default.

### What #301 added that references lack

Migration 1603 widened `product_images.position` to 0..23 and added `source`
(`photo`/`keyframe`); the endpoint took 8 to 24 frames and the index job picked 16 by
farthest-point sampling on the embeddings (plus rotate/far augmentation). With K at most 8
there is nothing to sample down, so it is not needed. Revisit only if measured quality at 8
frames is clearly worse than the burst; that would need a decision first (and no SigLIP2).

### Limits the phone must respect

- **Sequential cut-outs.** One inference slot: `POST /v1/segment/points` answers 503
  `unavailable` ("segmenter busy", `Retry-After: 1`) when it is held. Run cut-outs one at a
  time and retry a 503 after the `Retry-After` delay (a few attempts, then drop that frame).
- **Segmentation rate limit:** 60 requests per minute per member (`RATE_LIMIT_SEGMENT_PER_MINUTE`),
  shared with `POST /v1/segment`. 8 frames use 8 of them; do not retry in a tight loop. The
  Railway test environment does not raise it (`.railway/railway.ts` preserves only the store,
  join, recover and receipt limits). `POST /v1/images` has no rate limit.
- **Body size.** 10 MiB per image (`MAX_UPLOAD_BYTES`); downsize frames to 1024 px as the photo
  burst does. The products request is small JSON.
- **Order matters.** The duplicate check embeds only the first reference. Put the sharpest,
  most frontal frame first; a 409 `duplicate_suspected` can be overridden with `force_new`.
- **Distinct images.** Each frame is its own `image_id`; reusing one is a 422.
- **Indexing is asynchronous.** `POST /v1/products` returns 201 with `index_status` `pending`;
  the product is only identifiable once the job finishes (`ready`, event `product.indexed`).
  8 references cost 16 embeddings on the same inference slot, so allow a longer wait than for 3
  before the first identify (not measured here).
- **Cut-out upload race.** Embedding waits up to 1 s for a just-uploaded cut-out, then falls
  back to the bbox crop of the original; await each upload before sending the products request.

## Instrumentation

- `enroll.one_trip_completed` `{duration_ms, shot_count, voice_used}`: `console.info` (logcat tag
  `ReactNativeJS`) and PostHog `one_trip_enrollment_completed`. Starts at the shutter press,
  stops when `POST /v1/products` returns; cancel, tag off and focus loss drop the clock.
- `scan.tap_to_result` `{duration_ms, ok, detection_count}`: `console.info` and PostHog
  `scan_tap_to_result` for every checkout scan (flag independent). Timeouts (20 s) and errors log
  `ok: false` and count in the p95.
- `enroll.video_completed` `{duration_ms, keyframe_count, capture_ms, voice_used}` reports a
  saved video enrollment to `console.info` and PostHog. `capture_ms` runs from the shutter to
  the end of keyframe capture. `keyframe_count` counts video references in the product request.
- `apps/mobile/scripts/r4-gates.mjs <log>` reads the timing events from logcat, prints video
  samples, and checks the R4 gates.

The Android E2E workflow's `video_enroll` dispatch option runs the flag-on Maestro flow against
the Railway test backend. It supplies product footage through the emulator camera and types the
details into the R4 sheet while the test voice provider returns `voice_unavailable`. The run
collects screenshots, logcat, and the measured enrollment time. Standard Android E2E runs use
the flag-off build.

## Owner measurement (C1, C3)

1. Phone: a mid-range Android (for example Galaxy A15/A25 or Redmi Note 13 class, Android 13+),
   on the shop's normal Wi-Fi or 4G, battery saver off.
2. Build: `cd apps/mobile && npx eas-cli@latest build --profile measure --platform android`
   (the `test` backend plus `EXPO_PUBLIC_ONE_TRIP_ENROLL=1`; add `EXPO_PUBLIC_NATIVE_CAMERA=1`
   to the profile to measure on the R3 camera). Install the APK, sign in to a test store with
   enroll permission. The `test` backend must be up (roadmap U6).
3. Warm up: one scan, then wait 10 s.
4. C1: ten times, with a product you have not enrolled: tap the purple tag, press the shutter,
   turn the product slowly while the three photos are taken, tap "Nói tên và giá", say name and
   price once, check the form, tap "Lưu sản phẩm". Do not pause between steps.
5. C3: twenty checkout scans of enrolled products (mix of single and several items, near and
   far): press the shutter and wait for the price pill.
6. Read: `adb logcat -d -s ReactNativeJS:I > r4.log && node scripts/r4-gates.mjs r4.log`, run
   from `apps/mobile` with the phone on USB debugging (clear first with `adb logcat -c`). Or in
   PostHog (environment `test`): median of `one_trip_enrollment_completed.duration_ms`, p95 of
   `scan_tap_to_result.duration_ms`.
7. Post the script output and the phone model on the R4 issue.
