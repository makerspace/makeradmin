import { afterEach, describe, expect, it, jest } from "@jest/globals";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { Route, Routes, StaticRouter } from "react-router-dom";
import { GiftCode } from "../giftCodes";

// What the page asks the API for is the url it gives the hook that loads the code.
const mockUseJson = jest.fn<
    (params: { url: string }) => {
        data: GiftCode | null;
        isLoading: boolean;
        error: null;
        refresh: () => void;
    }
>();
jest.mock("../../Hooks/useJson", () => ({
    useJson: (params: { url: string }) => mockUseJson(params),
}));

import GiftCodeShow from "../GiftCodeShow";

const open = (id: string) =>
    renderToStaticMarkup(
        <StaticRouter location={`/sales/gift-code/${id}`}>
            <Routes>
                <Route path="/sales/gift-code/:id" element={<GiftCodeShow />} />
            </Routes>
        </StaticRouter>,
    );

const giftCode = (overrides: Partial<GiftCode>): GiftCode => ({
    id: 12,
    code: "GIFTAB12CD34",
    product_id: 7,
    product_name: "Labbmedlemskap 12 månader",
    status: "active",
    expired: false,
    source: "campaign",
    valid_until: "2026-12-31",
    price_paid: "1750.30",
    stripe_payment_id: null,
    buyer_name: "Åsa Öberg",
    buyer_email: "asa@example.com",
    giver_name: "Åsa",
    receiver_name: "Björn",
    note: null,
    created_at: "2026-01-02T10:00:00+00:00",
    redeemed_by_member_id: null,
    redeemed_by_member_number: null,
    redeemed_by_firstname: null,
    redeemed_by_lastname: null,
    redeemed_at: null,
    redeemed_transaction_id: null,
    cancelled_by_member_id: null,
    cancelled_by_firstname: null,
    cancelled_by_lastname: null,
    cancelled_at: null,
    ...overrides,
});

describe("GiftCodeShow", () => {
    afterEach(() => {
        mockUseJson.mockReset();
    });

    it("does not call the API for an id that is not a number, and says not found", () => {
        for (const id of [
            "GIFT-AB12-CD34",
            "GIFTAB12CD34",
            "12abc",
            "1.5",
            "-3",
            "%C3%A5",
            "0".repeat(11),
        ]) {
            const html = open(id);

            expect(mockUseJson).not.toHaveBeenCalled();
            expect(html).toContain("The gift code was not found.");
            expect(html).not.toContain("AB12");
        }
    });

    it("loads a code by its numeric id", () => {
        mockUseJson.mockReturnValue({
            data: null,
            isLoading: true,
            error: null,
            refresh: () => {},
        });

        open("12");

        expect(mockUseJson).toHaveBeenCalledWith({
            url: "/webshop/gift_code/12",
        });
    });

    describe("the note row", () => {
        const noteRow = (note: string | null) => {
            mockUseJson.mockReturnValue({
                data: giftCode({ note }),
                isLoading: false,
                error: null,
                refresh: () => {},
            });
            const html = open("12");
            const start = html.indexOf("Note</th>");
            expect(start).toBeGreaterThan(-1);
            return html.slice(start, html.indexOf("</tr>", start));
        };

        it("says None when the code has no note, or only blanks", () => {
            for (const note of [null, "", "  \n "]) {
                const row = noteRow(note);

                expect(row).toContain("<td>None</td>");
                expect(row).not.toContain("pre-wrap");
            }
        });

        it("shows a note with its line breaks and non-ASCII text", () => {
            const row = noteRow("Återbetald i Stripe\nmejl till köparen");

            expect(row).toContain("white-space:pre-wrap");
            expect(row).toContain("Återbetald i Stripe\nmejl till köparen");
            expect(row).not.toContain("None");
        });
    });
});
