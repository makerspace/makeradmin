import React from "react";
import { useTranslation } from "../i18n/hooks";
import { Link } from "react-router-dom";
import { GiftCode } from "./giftCodes";

/** Refunding in Stripe does not touch the gift code, so the admin has to cancel it as well. */
export const StripeRefundReminder = () => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <div className="uk-alert uk-alert-warning" data-uk-alert>
            <p>{t("reminder")}</p>
        </div>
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
