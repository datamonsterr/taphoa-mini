# Project vocabulary

See the [PRD glossary](docs/PRD.md#13-glossary) for additional Vietnamese terms.

<!-- prettier-ignore -->
| Term | Meaning |
| --- | --- |
| Tạp hóa | Small neighborhood convenience or grocery store. |
| Hộ kinh doanh | Household business, the legal form of most tạp hóa. |
| Thuế khoán | Presumptive lump-sum tax described in the PRD as being phased out. |
| VietQR | NAPAS interbank QR standard used for exact-amount checkout payments. |
| Lead | Store member who manages prices, stock, and seller access. |
| Member | A signed-in person with a role (Lead or seller) and enrollment permission for a particular store. |
| PIN lock | Per-member PIN lock on a shared phone. |
| Chốt sổ | End-of-day close and cash reconciliation. |
| Kho | Inventory tab with Sản phẩm (sellable products) and Tồn kho (stock) segments. See the [navigation spec](docs/design/navigation-2026-11.md). |
| Nhập hàng | Receiving purchased goods. Confirming a receipt adds stock and records the purchase expense. The expense category alone records spending. |
| Business date | Calendar date in `Asia/Ho_Chi_Minh` used for sales, expenses, reports, and chốt sổ. |
| Scan | Recognition request on one photo that records detections and product candidates. |
| Detection | Product region found in a scan, with a match status and possible catalog matches. |
| Manual line | Sale line entered without a catalog match or at an overridden price. The Lead can review it later. |
| Outbox | Phone queue of writes retried with the same operation key, or backend ledger of events awaiting publication. |
| Change feed | Cursor-ordered upserts and deletes from `GET /v1/sync/changes` for the phone replica. |
| Enrollment | Adding a product to the catalog with a price and reference photos. |
| Quick enroll | Camera mode for creating a product from a set of product cutouts. See [quick enroll](docs/specs/quick-enroll.md). |
| One-trip enroll | Capture several angles of one product, speak its name and price, then save. See [one-trip enroll](docs/specs/one-trip-enroll.md). |
| Point prompt | Foreground or background point tapped to refine a product cutout. |
| Cutout | Masked product crop stored and embedded as a recognition reference. |
| Prototype | Per-product mean of reference embeddings. |
| Index job | Background job that embeds product references and updates the prototype. |
| Stock quantity | Product count in base units. Null means stock is untracked. Tracked stock can be negative. |
| Stock movement | Ledger entry with signed stock delta and resulting quantity for a sale, void, receipt, or Lead adjustment. |
| Low-stock threshold | Store default or product override. Stock crossing down to or below it emits `stock.low`. |
| Import receipt (hóa đơn nhập) | Supplier receipt photo parsed into a draft for stock intake. |
| Receipt line | Draft or confirmed item with product mapping, quantity, and total line cost in đồng. |
| OCR line count | Number of text lines detected for a receipt scan, saved as `ocr_line_count`. |
| Sales rate (tốc độ bán) | Completed sales in product base units over the last 14 business dates, divided by 14. |
| Assistant (trợ lý) | In-app chat that reads store data and drafts actions through tools. |
| Assistant thread | A conversation between a member and the assistant. |
| Assistant tool | Named function that reads store data or drafts an action with the caller's permissions. |
| Proposed action | Draft store write that runs after the member confirms it. |
| Next-step strip | Swipeable row of suggestions under the camera frame. |
| Next-step chip | Rule-based suggestion that opens a screen or starts an assistant thread with a prefilled request. |
| Daily digest | Daily assistant summary for a store, shown in the app and sent as a push notification. |
| Golden case | Vietnamese assistant request with expected tools, facts, and a scoring rubric. |
| Golden set / smoke set | Full set of golden cases and the subset used for quick verification, respectively. |
| Debt book (sổ nợ) | Per-store ledger of what customers owe. |
| Customer | Buyer with a debt book record and optional phone number or credit limit. |
| Credit sale (ghi nợ) | Sale that adds all or part of its total to a customer's balance. |
| Repayment (trả nợ) | Payment credited against a customer's balance. Cash repayments count in chốt sổ. |
| Last activity (hoạt động gần nhất) | Latest completed sale or repayment for a customer in the store. Null until either occurs. |
| Voice sale (bán hàng bằng giọng nói) | Sale drafted from an utterance and recorded after confirmation with voice as its source. |
| Utterance | Recorded voice clip of up to 30 seconds with its transcript, parse, and outcome. |
| Catalog hint | Recent store product names, units, and prices supplied as data for voice parsing. |
| Voice sale draft | Parsed sale lines, candidates, customer, payment method, and total awaiting confirmation. |
| Voice alias | Store-specific spoken phrase mapped to a product after a correction in the voice sale sheet. |
| Voice bubble (nút nói) | Android floating microphone that opens voice sale from another app. |
| Voice entry point | Shortcut, tile, overlay, or in-app control that opens voice sale. |
| Voice golden set | Vietnamese audio clips with expected transcripts and line items for scoring voice accuracy, latency, and cost. |
| Segment (snap checkout) | One detection outlined on the frozen capture with its own color and a 1-based index; the label reads `<index> · <name> · <price>`. Its cart row repeats the color as a stripe and the same index, so color is never the only cue. See `docs/specs/snap-checkout-ux.md`. |
| Uncertain item | Detection whose match is not `matched`, or a pending row. Shown with a dashed outline, a `?` label prefix and a `Kiểm tra` badge, sorted first, with its Top-5 chips already open. It becomes resolved once the seller picks a chip or confirms it; Undo makes it uncertain again. |
| Checkout interaction | One seller tap counted from the first capture of a basket until payment is confirmed (capture, segment/row tap, chip, undo, add missed, remove, quantity, pay, method change). The confirm-received tap is not counted, so the happy path is 2. Emitted once per basket as PostHog `checkout.interactions` without PII. |
| Product prefill | `GET /v1/products/prefill?barcode=&image_id=` result `{global_product_id, name, brand, size, image_url, suggested_price, confidence, basis}` that fills enrollment so adding a product is a confirmation. The seller's own edits always win. |
