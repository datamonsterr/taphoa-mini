ALTER TABLE product_prototypes ADD COLUMN reference_image_ids uuid[];

-- Legacy curated prototypes count only the selected views. Seed their known gallery
-- membership without including references added after the prototype was built.
UPDATE product_prototypes pp
SET reference_image_ids = ARRAY(
    SELECT pi.image_id
    FROM product_images pi
    WHERE pi.product_id = pp.product_id AND pi.created_at <= pp.updated_at
    ORDER BY pi.image_id
);
