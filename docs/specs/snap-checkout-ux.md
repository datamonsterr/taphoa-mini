# Snap checkout UX

One capture freezes the photo and shows the cart and total. Each segment has a color,
number, and product label. The same color and number identify its cart row. An uncertain
segment has a dashed outline and `?`. Its row starts above confident rows, shows `Kiểm tra`,
and opens its suggestions automatically. Resolving it clears the review markers.

Tap a segment to highlight and reveal its row and open up to five candidate chips. Tap a row
to highlight its segment. Chips show the name, price, and thumbnail when available. Tap a
chip to choose or replace the product. Tap an empty area to request point-prompt segmentation
(`POST /v1/segment/points`) and pick the missed product. Remove an item with the segment ×,
row trash button, or pending-row dismiss. Undo reverses a removal or chip swap.

`Thanh toán` opens payment in one tap. With a bank account configured, the default VietQR
shows the exact cart total.

From first capture through successful sale creation, count each capture (including a video
sweep), segment tap, row tap, chip choice, Undo, empty-area tap that starts a point prompt,
removal, quantity change, pay tap, and payment method change. A missed item counts its
point prompt and its final product choice. Passive events such as scan results, automatic
scrolling, and timers are excluded, as is the confirm-received tap. Clearing the cart
without a sale discards the tally.

Send one `checkout.interactions` event per completed captured basket. Its properties are
`interactions`, `captures`, `segment_taps`, `row_taps`, `chip_replaces`, `undos`, `add_missed`,
`removes`, `qty_changes`, `pays`, `method_changes`, `other`, `items`, `uncertain_items`,
`pay_method`, and `duration_ms`. The event carries no PII.

| Jest flow                                   | Interactions |
| ------------------------------------------- | ------------ |
| Capture → pay → confirm                     | 2            |
| Uncertain item → Top-5 chip                 | 3            |
| Confident wrong item → segment tap → chip   | 4            |
| Missed item → empty-area tap → pick product | 4            |
| False positive → pending-row ×              | 3            |
| Remove → Undo                               | 4            |
| Quantity change                             | 3            |
| Payment method change                       | 3            |

M3 targets a median of at most 3 and p90 of at most 4 interactions per basket. The table
reports scripted flow counts.

Enrollment prefill uses the typed test double behind `src/lib/api/prefill.ts`.
`GET /v1/products/prefill?barcode=&image_id=` takes a barcode or image ID. It returns
`global_product_id`, `name`, `brand`, `size`, `image_url`, `suggested_price` (integer đồng),
`confidence` (0–1), and `basis` (`online_median`, `store_markup`, `category_markup`, or `none`).
Identity, image, and price values may be null.
