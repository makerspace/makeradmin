-- Remove the unused 2023 gift card tables. The mapping table references the gift card table, so it is dropped first.
DROP TABLE IF EXISTS `webshop_product_gift_card_mapping`;
DROP TABLE IF EXISTS `webshop_gift_card`;
