import React from "react";
import { useTranslation } from "../i18n/hooks";
import { Link } from "react-router-dom";
import { GiftCode, GiftCodeSearchResult } from "./giftCodes";

/** Refunding in Stripe does not touch the gift code, so the admin has to cancel it as well. */
export const StripeRefundReminder = () => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <div className="uk-alert uk-alert-warning" data-uk-alert>
            <p>{t("reminder")}</p>
        </div>
    );
};

/** "1 gift code, page 1 of 1", with the singular for one. */
export const ListSummary = ({
    result,
}: {
    result: Pick<GiftCodeSearchResult, "total" | "page" | "last_page">;
}) => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <>
            {t("list.summary", {
                count: result.total,
                total: result.total,
                page: result.page,
                last_page: result.last_page,
            })}
        </>
    );
};

export const GiftCodeLink = ({ id, code }: Pick<GiftCode, "id" | "code">) => (
    <Link to={`/sales/gift-code/${id}`}>
        <code>{code}</code>
    </Link>
);

/** The stored status, and a second label when an active code has passed its last valid day. */
export const GiftCodeStatusLabels = ({
    code,
}: {
    code: Pick<GiftCode, "status" | "expired">;
}) => {
    const { t } = useTranslation("gift_code_admin");
    const colour =
        code.status === "active"
            ? "uk-label-success"
            : code.status === "cancelled"
              ? "uk-label-danger"
              : "";
    return (
        <>
            <span className={`uk-label ${colour}`}>
                {t(`status.${code.status}`)}
            </span>
            {code.expired && (
                <>
                    {" "}
                    <span className="uk-label uk-label-warning">
                        {t("status.expired")}
                    </span>
                </>
            )}
        </>
    );
};

/**
 * The buyer, the giver and the receiver in one table cell, each on its own line with its label, so a table with many
 * columns still fits. A person the code does not have is left out.
 */
export const GiftCodePeople = ({
    code,
}: {
    code: Pick<
        GiftCode,
        "buyer_name" | "buyer_email" | "giver_name" | "receiver_name"
    >;
}) => {
    const { t } = useTranslation("gift_code_admin");
    const line = (label: string, name: string | null) =>
        name ? (
            <div>
                <span className="uk-text-meta">{label}:</span> {name}
            </div>
        ) : null;
    return (
        <>
            {line(t("columns.buyer"), code.buyer_name)}
            {code.buyer_email && (
                // An address is one word: let it break, so a long one does not widen the table.
                <div
                    className="uk-text-meta"
                    style={{ overflowWrap: "anywhere" }}
                >
                    {code.buyer_email}
                </div>
            )}
            {line(t("columns.giver"), code.giver_name)}
            {line(t("columns.receiver"), code.receiver_name)}
        </>
    );
};
