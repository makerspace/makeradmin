import { afterEach, describe, expect, it, jest } from "@jest/globals";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { Route, Routes, StaticRouter } from "react-router-dom";

// What the page asks the API for is the url it gives the hook that loads the code.
const mockUseJson = jest.fn<
    (params: { url: string }) => {
        data: null;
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
});
