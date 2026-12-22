import {
    afterEach,
    beforeEach,
    describe,
    expect,
    it,
    jest,
} from "@jest/globals";
import React from "react";
import { act, create } from "react-test-renderer";

const mockPost = jest.fn();
const mockNavigate = jest.fn();
jest.mock("../../gateway", () => ({ post: (params) => mockPost(params) }));
jest.mock("../../Hooks/useJson", () => ({
    useJson: () => ({
        data: {
            packages: [{ id: 7, name: "Presentpaket" }],
            today: "2026-08-31",
            latest_valid_until: "2036-08-31",
        },
        isLoading: false,
    }),
}));
jest.mock("react-router-dom", () => ({
    Link: ({ to, children }) => <a href={to}>{children}</a>,
    useNavigate: () => mockNavigate,
}));

import GiftCodeAdd from "../GiftCodeAdd";

// The package and the day differ from the form's, so the test sees that the answer is what is shown.
const created = {
    status: "created",
    data: {
        id: 12,
        code: "GIFTAB12CD34",
        product_name: "Presentpaket från servern",
        valid_until: "2027-08-30",
    },
};

describe("GiftCodeAdd", () => {
    let page;
    beforeEach(() => {
        global.IS_REACT_ACT_ENVIRONMENT = true;
        act(() => {
            page = create(<GiftCodeAdd />);
        });
    });
    afterEach(() => {
        act(() => page.unmount());
        mockPost.mockReset();
        mockNavigate.mockReset();
    });

    const byId = (id) => page.root.findByProps({ id });
    const change = (id, value) =>
        act(() => byId(id).props.onChange({ target: { value } }));
    const presets = () =>
        page.root
            .findAllByType("button")
            .filter((button) => button.props.type === "button");
    const chosen = () =>
        presets()
            .filter((button) => button.props["aria-pressed"])
            .map((button) => button.children.join(""));
    const submitButton = () => page.root.findByProps({ type: "submit" }).props;
    const submit = () =>
        act(async () => {
            page.root.findByType("form").props.onSubmit({
                preventDefault: () => {},
            });
        });

    it("has 12 months chosen, and the buttons and the date follow each other", () => {
        expect(presets().map((button) => button.children.join(""))).toEqual([
            "1 month",
            "3 months",
            "6 months",
            "9 months",
            "12 months",
        ]);
        expect(chosen()).toEqual(["12 months"]);
        expect(byId("gift-code-valid-until").props.value).toBe("2027-08-31");

        act(() => presets()[2].props.onClick());
        expect(chosen()).toEqual(["6 months"]);
        expect(byId("gift-code-valid-until").props.value).toBe("2027-02-28");

        change("gift-code-valid-until", "2027-03-05");
        expect(chosen()).toEqual([]);
    });

    it("disables the button while saving and then shows the code in place of the form", async () => {
        let answer;
        mockPost.mockReturnValue(new Promise((resolve) => (answer = resolve)));
        change("gift-code-package", "7");
        change("gift-code-receiver", "Björn");
        expect(submitButton().disabled).toBe(false);

        await submit();
        expect(submitButton().disabled).toBe(true);
        expect(mockPost).toHaveBeenCalledTimes(1);
        expect(mockPost.mock.calls[0][0]).toMatchObject({
            url: "/webshop/gift_code",
            data: {
                product_id: 7,
                valid_until: "2027-08-31",
                receiver_name: "Björn",
            },
        });

        await act(async () => answer(created));
        const text = JSON.stringify(page.toJSON());
        expect(text).toContain("GIFT-AB12-CD34");
        expect(text).toContain("Presentpaket från servern");
        expect(text).toContain("2027-08-30");
        expect(page.root.findAllByType("form")).toEqual([]);
        expect(
            page.root.findAllByProps({ href: "/sales/gift-code/12" }),
        ).toHaveLength(1);
        // The code is only on the page: not in the address or the state that the browser history keeps.
        expect(mockNavigate).not.toHaveBeenCalled();
    });

    it("starts with an empty form and no code when another code is created", async () => {
        mockPost.mockResolvedValue(created);
        change("gift-code-package", "7");
        change("gift-code-receiver", "Björn");
        await submit();

        act(() => page.root.findByType("button").props.onClick());

        expect(JSON.stringify(page.toJSON())).not.toContain("AB12");
        expect(byId("gift-code-package").props.value).toBe("");
        expect(byId("gift-code-receiver").props.value).toBe("");
        expect(submitButton().disabled).toBe(false);
        expect(mockPost).toHaveBeenCalledTimes(1);
    });

    it("shows a refusal and lets the admin try again", async () => {
        mockPost.mockResolvedValue({ status: "error", message: "Refused" });
        change("gift-code-package", "7");

        await submit();

        expect(page.root.findByProps({ role: "alert" }).children).toEqual([
            "Refused",
        ]);
        expect(submitButton().disabled).toBe(false);
        expect(mockNavigate).not.toHaveBeenCalled();
    });

    it("can be tried again after a failure the gateway has shown", async () => {
        change("gift-code-package", "7");
        for (const result of [
            () => Promise.resolve(null),
            () => Promise.reject(null),
        ]) {
            mockPost.mockImplementation(result);
            await submit();
            expect(submitButton().disabled).toBe(false);
        }
    });

    it("sends nothing without a package", async () => {
        await submit();

        expect(mockPost).not.toHaveBeenCalled();
        expect(page.root.findByProps({ role: "alert" }).children).toEqual([
            "Choose a gift package.",
        ]);
    });
});
