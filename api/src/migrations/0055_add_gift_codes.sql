-- Add gift codes that give a package product, and a log of failed redemption attempts.
-- Codes are stored non-empty, upper case and without whitespace or hyphens, and the check constraint makes the
-- database refuse any other form, also when a row is written without going through the model's normalisation. The
-- unique key on the code uses a case insensitive collation, so it refuses a second code that differs only in case.
-- The binary collation in the check makes the upper case test case sensitive, because under the table's collation
-- `code = UPPER(code)` is always true.
-- The references to members and transactions are cleared (ON DELETE SET NULL) when the member or transaction is
-- deleted, so the code or attempt stays. Registration hard-deletes pending members and their transactions, and a
-- reference that blocked that delete would make every later signup fail. The reference to the product is kept as is.
CREATE TABLE `webshop_gift_codes` (
    `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
    `code` varchar(32) NOT NULL,
    `product_id` int(10) unsigned NOT NULL,
    `status` enum('active','redeemed','cancelled') NOT NULL,
    `source` enum('campaign','admin') NOT NULL,
    `valid_until` date NOT NULL,
    `price_paid` decimal(15,2) NOT NULL,
    `stripe_payment_id` varchar(255) DEFAULT NULL,
    `buyer_name` varchar(255) DEFAULT NULL,
    `buyer_email` varchar(255) DEFAULT NULL,
    `giver_name` varchar(255) DEFAULT NULL,
    `receiver_name` varchar(255) DEFAULT NULL,
    `note` text DEFAULT NULL,
    `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `redeemed_by_member_id` int(10) unsigned DEFAULT NULL,
    `redeemed_at` datetime DEFAULT NULL,
    `redeemed_transaction_id` int(10) unsigned DEFAULT NULL,
    `cancelled_by_member_id` int(10) unsigned DEFAULT NULL,
    `cancelled_at` datetime DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `gift_codes_code_unique` (`code`),
    KEY `gift_codes_product_id_index` (`product_id`),
    KEY `gift_codes_redeemed_by_member_id_index` (`redeemed_by_member_id`),
    KEY `gift_codes_redeemed_transaction_id_index` (`redeemed_transaction_id`),
    KEY `gift_codes_cancelled_by_member_id_index` (`cancelled_by_member_id`),
    CONSTRAINT `gift_codes_code_normalised` CHECK (
        CHAR_LENGTH(`code`) > 0
        AND NOT REGEXP_LIKE(`code`, '[\\s-]')
        AND `code` COLLATE utf8mb4_bin = UPPER(`code`) COLLATE utf8mb4_bin
    ),
    CONSTRAINT `gift_codes_product_id_foreign` FOREIGN KEY (`product_id`) REFERENCES `webshop_products` (`id`),
    CONSTRAINT `gift_codes_redeemed_by_member_id_foreign` FOREIGN KEY (`redeemed_by_member_id`) REFERENCES `membership_members` (`member_id`) ON DELETE SET NULL,
    CONSTRAINT `gift_codes_redeemed_transaction_id_foreign` FOREIGN KEY (`redeemed_transaction_id`) REFERENCES `webshop_transactions` (`id`) ON DELETE SET NULL,
    CONSTRAINT `gift_codes_cancelled_by_member_id_foreign` FOREIGN KEY (`cancelled_by_member_id`) REFERENCES `membership_members` (`member_id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- One row per failed redemption attempt. The typed code is not stored.
-- The two indexes serve counting recent attempts per member and per IP address.
CREATE TABLE `webshop_gift_code_attempts` (
    `id` int(10) unsigned NOT NULL AUTO_INCREMENT,
    `member_id` int(10) unsigned DEFAULT NULL,
    `ip_address` varchar(45) NOT NULL,
    `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `gift_code_attempts_member_created_index` (`member_id`, `created_at`),
    KEY `gift_code_attempts_ip_created_index` (`ip_address`, `created_at`),
    CONSTRAINT `gift_code_attempts_member_id_foreign` FOREIGN KEY (`member_id`) REFERENCES `membership_members` (`member_id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
