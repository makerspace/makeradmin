-- Gift codes are stored as upper case ASCII letters and digits only, which is what the model produces and what a typed
-- code is matched against. The earlier check allowed any upper case letter, so a code with a letter like Å could be
-- stored but never redeemed. The new check refuses everything but A-Z and 0-9, also when a row is written around the
-- model. The 'c' flag makes the match case sensitive whatever the collation of the column, and \z (not $) refuses a
-- trailing line break. The length limit is the column's own: 32 characters.
-- This fails if a stored code does not fit. Codes are only created through the model, which has always refused those.
ALTER TABLE `webshop_gift_codes`
    DROP CHECK `gift_codes_code_normalised`,
    ADD CONSTRAINT `gift_codes_code_normalised` CHECK (REGEXP_LIKE(`code`, '^[A-Z0-9]+\\z', 'c'));
