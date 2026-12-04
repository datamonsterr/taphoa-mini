ALTER TABLE product_images DROP CONSTRAINT product_images_position_check;
ALTER TABLE product_images ADD CONSTRAINT product_images_position_check CHECK (position BETWEEN 0 AND 14);
