import { describe, expect, it } from "@jest/globals";
import i18next from "i18next";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import "../../i18n/hooks";
import { ListSummary } from "../GiftCodeParts";

const text = (key: string, lng: "en" | "sv", options: object = {}) =>
    i18next.t(`gift_code_admin:${key}`, { lng, ...options });

describe("ListSummary", () => {
    it("writes one code in the singular and the others in the plural", () => {
        const summary = (total: number) =>
            renderToStaticMarkup(
                <ListSummary result={{ total, page: 1, last_page: 1 }} />,
            );

        expect(summary(1)).toBe("1 gift code, page 1 of 1");
        expect(summary(0)).toBe("0 gift codes, page 1 of 1");
        expect(summary(26)).toBe("26 gift codes, page 1 of 1");
    });

    it("has Swedish forms for one and for many", () => {
        const options = { page: 1, last_page: 1 };

        expect(
            text("list.summary", "sv", { count: 1, total: 1, ...options }),
        ).toBe("1 presentkod, sida 1 av 1");
        expect(
            text("list.summary", "sv", { count: 2, total: 2, ...options }),
        ).toBe("2 presentkoder, sida 1 av 1");
    });
});

describe("report total line", () => {
    const total = "1\u00a0750,00\u00a0kr";

    it("reads naturally in Swedish and in English, in the singular and the plural", () => {
        expect(text("report.unused.summary", "sv", { count: 1, total })).toBe(
            `1 kod, totalt betalt ${total}`,
        );
        expect(text("report.unused.summary", "sv", { count: 2, total })).toBe(
            `2 koder, totalt betalt ${total}`,
        );
        expect(text("report.unused.summary", "en", { count: 1, total })).toBe(
            `1 code, total paid ${total}`,
        );
        expect(text("report.unused.summary", "en", { count: 0, total })).toBe(
            `0 codes, total paid ${total}`,
        );
    });
});

describe("texts of the gift code pages", () => {
    it("has the menu label and the source of a code in both languages", () => {
        expect(text("list.title", "sv")).toBe("Presentkoder");
        expect(text("list.title", "en")).toBe("Gift codes");
        expect(text("sources.campaign", "sv")).toBe("Kampanj");
        expect(text("sources.admin", "sv")).toBe("Administratör");
        expect(text("sources.campaign", "en")).toBe("Campaign");
        expect(text("sources.admin", "en")).toBe("Admin");
    });

    it("says annullera, and never makulera, in Swedish", () => {
        const keys = [
            "errors.cancel_note_required",
            "errors.cancel_redeemed",
            "errors.cancel_cancelled",
            "errors.cancel_expired",
            "reminder",
            "status.cancelled",
            "detail.cancelled_by",
            "detail.cancelled_at",
            "cancel.button",
            "cancel.heading",
            "cancel.explanation",
            "cancel.note_label",
            "cancel.submit",
            "cancel.success",
            "cancel.only_active",
            "report.unused.description",
        ];
        for (const key of keys) {
            expect(text(key, "sv").toLowerCase()).not.toContain("makul");
        }
        expect(text("status.cancelled", "sv")).toBe("Annullerad");
        expect(text("cancel.button", "sv")).toBe("Annullera koden");
    });
});
