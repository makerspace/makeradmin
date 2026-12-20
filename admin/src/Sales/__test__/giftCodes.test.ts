import { describe, expect, it } from "@jest/globals";
import {
    buildSearchBody,
    canCancel,
    cancelNoteProblem,
    cancelRefusalKey,
    formatAmount,
    formatPrice,
    isGiftCodeId,
    MAX_CANCEL_NOTE_LENGTH,
    PAGE_SIZE,
    personName,
} from "../giftCodes";

describe("buildSearchBody", () => {
    it("puts the search, the filter and the page in the body, newest first", () => {
        expect(buildSearchBody("GIFT-AB12 anna", "active", 3)).toEqual({
            search: "GIFT-AB12 anna",
            status: "active",
            sort_by: "created_at",
            sort_order: "desc",
            page: 3,
            page_size: PAGE_SIZE,
        });
    });

    it("leaves out an empty or blank search and an unset status", () => {
        const body = buildSearchBody("   ", "", 1);
        expect(body).not.toHaveProperty("search");
        expect(body).not.toHaveProperty("status");
    });

    it("trims the search and keeps non-ASCII letters", () => {
        expect(buildSearchBody("  Åsa Öberg ", "", 1).search).toBe("Åsa Öberg");
    });
});

describe("canCancel", () => {
    it("allows an active code that has not expired", () => {
        expect(canCancel({ status: "active", expired: false })).toBe(true);
    });

    it("refuses an active code that has expired", () => {
        expect(canCancel({ status: "active", expired: true })).toBe(false);
    });

    it("refuses a redeemed or cancelled code", () => {
        expect(canCancel({ status: "redeemed", expired: false })).toBe(false);
        expect(canCancel({ status: "cancelled", expired: false })).toBe(false);
    });
});

describe("cancelNoteProblem", () => {
    it("requires a note", () => {
        expect(cancelNoteProblem("")).toBe("required");
    });

    it("treats a note of only spaces and line breaks as empty", () => {
        expect(cancelNoteProblem("  \n\t ")).toBe("required");
    });

    it("accepts a note of the longest allowed length", () => {
        expect(cancelNoteProblem("a".repeat(MAX_CANCEL_NOTE_LENGTH))).toBe(
            null,
        );
    });

    it("refuses a note one character too long", () => {
        expect(cancelNoteProblem("a".repeat(MAX_CANCEL_NOTE_LENGTH + 1))).toBe(
            "too_long",
        );
    });

    it("does not count the spaces that are trimmed", () => {
        expect(
            cancelNoteProblem("  " + "a".repeat(MAX_CANCEL_NOTE_LENGTH) + "  "),
        ).toBe(null);
    });

    it("counts an emoji as one character, as the API does", () => {
        expect(cancelNoteProblem("😀".repeat(MAX_CANCEL_NOTE_LENGTH))).toBe(
            null,
        );
        expect(cancelNoteProblem("😀".repeat(MAX_CANCEL_NOTE_LENGTH + 1))).toBe(
            "too_long",
        );
    });

    it("accepts non-ASCII text", () => {
        expect(cancelNoteProblem("Återbetalad i Stripe, åäö")).toBe(null);
    });
});

describe("cancelRefusalKey", () => {
    it("maps each refusal the API sends to its text", () => {
        expect(cancelRefusalKey("redeemed")).toBe("errors.cancel_redeemed");
        expect(cancelRefusalKey("cancelled")).toBe("errors.cancel_cancelled");
        expect(cancelRefusalKey("expired")).toBe("errors.cancel_expired");
        expect(cancelRefusalKey("required")).toBe(
            "errors.cancel_note_required",
        );
    });

    it("has no text for another code, so the API's message is shown", () => {
        expect(cancelRefusalKey("bad_value")).toBeNull();
        expect(cancelRefusalKey(undefined)).toBeNull();
        expect(cancelRefusalKey(null)).toBeNull();
    });
});

describe("formatAmount", () => {
    // sv-SE writes a non-breaking space between the thousands.
    const plain = (text: string) => text.replace(/\s/g, " ");

    it("writes two decimals with a comma", () => {
        expect(plain(formatAmount("1750.3"))).toBe("1 750,30");
        expect(formatAmount("0.00")).toBe("0,00");
    });

    it("keeps the cents of a large total", () => {
        expect(plain(formatAmount("1234567.89"))).toBe("1 234 567,89");
    });

    it("returns text that is not a number as it is", () => {
        expect(formatAmount("")).toBe("");
        expect(formatAmount("n/a")).toBe("n/a");
    });
});

describe("formatPrice", () => {
    it("joins the amount and kr with a space that does not break", () => {
        expect(formatPrice("1750.3")).toBe("1\u00a0750,30\u00a0kr");
        expect(formatPrice("0")).toBe("0,00\u00a0kr");
    });

    it("keeps text that is not a number", () => {
        expect(formatPrice("n/a")).toBe("n/a\u00a0kr");
    });
});

describe("personName", () => {
    it("joins the names that exist", () => {
        expect(personName("Åsa", "Öberg")).toBe("Åsa Öberg");
        expect(personName("Åsa", null)).toBe("Åsa");
        expect(personName(null, null)).toBe("");
    });
});

describe("isGiftCodeId", () => {
    it("accepts a number written with digits", () => {
        for (const id of ["1", "12", "007", "2147483647"]) {
            expect(isGiftCodeId(id)).toBe(true);
        }
    });

    it("refuses everything else, such as a code pasted into the address", () => {
        for (const id of [
            undefined,
            "",
            " ",
            "GIFT-AB12-CD34",
            "GIFTAB12CD34",
            "12abc",
            "1.5",
            "-3",
            "1 2",
            "١٢",
            "1".repeat(11),
        ]) {
            expect(isGiftCodeId(id)).toBe(false);
        }
    });
});
