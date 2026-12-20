import { describe, expect, it } from "@jest/globals";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { StaticRouter } from "react-router-dom";
import { UnusedGroupTable } from "../GiftCodeReport";
import { GiftCode, UnusedGroup } from "../giftCodes";

const giftCode = (overrides: Partial<GiftCode>): GiftCode => ({
    id: 1,
    code: "GIFTAB12CD34",
    product_id: 7,
    product_name: "Labbmedlemskap 12 månader",
    // Today's state of a code that was unused on the report date.
    status: "redeemed",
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
    redeemed_by_member_id: 5,
    redeemed_by_member_number: 1005,
    redeemed_by_firstname: "Björn",
    redeemed_by_lastname: "Lind",
    redeemed_at: "2027-01-05T10:00:00+00:00",
    redeemed_transaction_id: 9,
    cancelled_by_member_id: null,
    cancelled_by_firstname: null,
    cancelled_by_lastname: null,
    cancelled_at: null,
    ...overrides,
});

const render = (group: UnusedGroup) =>
    renderToStaticMarkup(
        <StaticRouter location="/sales/gift-code/report">
            <UnusedGroupTable
                title="Still valid"
                description="Valid until the date or later."
                group={group}
            />
        </StaticRouter>,
    );

describe("UnusedGroupTable", () => {
    it("shows the count, the total and each code with a link to it", () => {
        const html = render({
            count: 2,
            total_price_paid: "3500.60",
            codes: [
                giftCode({ id: 1, code: "GIFTAAAA1111" }),
                giftCode({ id: 2, code: "GIFTBBBB2222" }),
            ],
        });

        expect(html).toContain("2 codes, total paid 3\u00a0500,60\u00a0kr");
        expect(html).toContain('href="/sales/gift-code/1"');
        expect(html).toContain("GIFTAAAA1111");
        expect(html).toContain('href="/sales/gift-code/2"');
        expect(html).toContain("GIFTBBBB2222");
        expect(html).toContain("Åsa Öberg");
    });

    it("keeps the price and the dates on one line, and shows each person with a label", () => {
        const html = render({
            count: 1,
            total_price_paid: "1750.30",
            codes: [giftCode({})],
        });

        expect(html).toContain("1\u00a0750,30\u00a0kr</td>");
        expect(html).toContain('<td class="uk-text-nowrap">2026-12-31</td>');
        expect(html).toContain("Buyer:</span> Åsa Öberg");
        expect(html).toContain("asa@example.com");
        expect(html).toContain("Giver:</span> Åsa");
        expect(html).toContain("Receiver:</span> Björn");
        expect(html).not.toContain("<th>Giver</th>");
    });

    it("leaves out the people a code does not have", () => {
        const html = render({
            count: 1,
            total_price_paid: "0.00",
            codes: [
                giftCode({
                    buyer_name: null,
                    buyer_email: null,
                    giver_name: "",
                    receiver_name: "Björn",
                }),
            ],
        });

        expect(html).toContain("Receiver:</span> Björn");
        expect(html).not.toContain("Buyer:");
        expect(html).not.toContain("Giver:");
    });

    it("writes one code in the singular", () => {
        const html = render({
            count: 1,
            total_price_paid: "1750.00",
            codes: [giftCode({})],
        });

        expect(html).toContain("1 code, total paid 1\u00a0750,00\u00a0kr<");
        expect(html).not.toContain("1 codes");
    });

    it("does not present today's status or expired flag as the state on the report date", () => {
        const html = render({
            count: 2,
            total_price_paid: "3500.60",
            codes: [
                giftCode({ id: 1, status: "redeemed" }),
                giftCode({ id: 2, status: "active", expired: true }),
            ],
        });

        expect(html).not.toContain("Redeemed");
        expect(html).not.toContain("Cancelled");
        expect(html).not.toContain("Expired");
        expect(html).not.toContain("uk-label");
    });

    it("says so when the group has no codes", () => {
        const html = render({ count: 0, total_price_paid: "0.00", codes: [] });

        expect(html).toContain("0 codes, total paid 0,00\u00a0kr");
        expect(html).toContain("No codes.");
        expect(html).not.toContain("<table");
    });
});
