import { useTranslation } from "../i18n/hooks";
import React, { FormEvent, ReactNode, useState } from "react";
import { Link, useParams } from "react-router-dom";
import DateTimeShow from "../Components/DateTimeShow";
import { post } from "../gateway";
import { useJson } from "../Hooks/useJson";
import { showSuccess } from "../message";
import { GiftCodeStatusLabels, StripeRefundReminder } from "./GiftCodeParts";
import {
    canCancel,
    cancelNoteProblem,
    cancelRefusalKey,
    formatPrice,
    GiftCode,
    isGiftCodeId,
    MAX_CANCEL_NOTE_LENGTH,
    personName,
} from "./giftCodes";

const Row = ({ title, children }: { title: string; children: ReactNode }) => (
    <tr>
        <th className="uk-width-small uk-text-nowrap">{title}</th>
        <td>{children}</td>
    </tr>
);

const CancelForm = ({
    giftCode,
    onDone,
}: {
    giftCode: GiftCode;
    onDone: () => void;
}) => {
    const { t } = useTranslation("gift_code_admin");
    const [open, setOpen] = useState(false);
    const [note, setNote] = useState("");
    const [isSending, setSending] = useState(false);
    const [problem, setProblem] = useState<string | null>(null);

    // Also shown after a refusal that made the code no longer cancellable, so the admin sees why.
    const problemAlert = problem && (
        <div className="uk-alert uk-alert-danger" role="alert">
            {problem}
        </div>
    );

    if (!canCancel(giftCode)) {
        return (
            <>
                {problemAlert}
                <p className="uk-text-muted">{t("cancel.only_active")}</p>
            </>
        );
    }

    if (!open) {
        return (
            <button
                className="uk-button uk-button-danger"
                onClick={() => setOpen(true)}
            >
                {t("cancel.button")}
            </button>
        );
    }

    const onSubmit = async (e: FormEvent) => {
        e.preventDefault();
        const noteProblem = cancelNoteProblem(note);
        if (noteProblem === "required") {
            setProblem(t("errors.cancel_note_required"));
            return;
        }
        if (noteProblem === "too_long") {
            setProblem(
                t("errors.cancel_note_too_long", {
                    max: MAX_CANCEL_NOTE_LENGTH,
                }),
            );
            return;
        }

        setProblem(null);
        setSending(true);
        try {
            const response = await post({
                url: `/webshop/gift_code/${giftCode.id}/cancel`,
                data: { note },
                expectedDataStatus: "ok",
                // The API refuses with 422 and a `what` code when the code cannot be cancelled.
                allowedErrorCodes: [422],
                errorMessage: "Error when cancelling the gift code:",
            });
            if (response === null) {
                // Not logged in or not allowed: the gateway has already told the admin.
                return;
            }
            if (response.status === "ok") {
                showSuccess(t("cancel.success"));
                setOpen(false);
                onDone();
                return;
            }
            const key = cancelRefusalKey(response.what);
            setProblem(key ? t(key) : String(response.message));
            // The code may have been redeemed or cancelled by someone else since the page was loaded.
            if (key && key !== "errors.cancel_note_required") {
                onDone();
            }
        } catch {
            // The gateway has shown the error.
        } finally {
            setSending(false);
        }
    };

    return (
        <form onSubmit={onSubmit} className="uk-form-stacked">
            <h3>{t("cancel.heading")}</h3>
            <p>{t("cancel.explanation")}</p>
            <div className="uk-margin">
                <label
                    className="uk-form-label"
                    htmlFor="gift-code-cancel-note"
                >
                    {t("cancel.note_label")}
                </label>
                <div className="uk-form-controls">
                    <textarea
                        id="gift-code-cancel-note"
                        className="uk-textarea"
                        rows={4}
                        value={note}
                        required
                        onChange={(e) => setNote(e.target.value)}
                    />
                </div>
                <div className="uk-text-meta">{t("cancel.note_hint")}</div>
            </div>
            {problemAlert}
            <button
                type="submit"
                className="uk-button uk-button-danger"
                disabled={isSending}
            >
                {t("cancel.submit")}
            </button>{" "}
            <button
                type="button"
                className="uk-button uk-button-default"
                disabled={isSending}
                onClick={() => setOpen(false)}
            >
                {t("cancel.abort")}
            </button>
        </form>
    );
};

const BackToList = () => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <p>
            <Link to="/sales/gift-code">{t("detail.back")}</Link>
        </p>
    );
};

const NotFound = () => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <div className="uk-margin-top">
            <h2>{t("detail.title")}</h2>
            <BackToList />
            <div className="uk-alert uk-alert-danger">
                {t("detail.not_found")}
            </div>
        </div>
    );
};

const GiftCodeDetail = ({ id }: { id: string }) => {
    const { t } = useTranslation("gift_code_admin");
    const { data, isLoading, error, refresh } = useJson<GiftCode>({
        url: `/webshop/gift_code/${id}`,
    });

    const back = <BackToList />;

    if (isLoading && !data) {
        return (
            <div className="uk-margin-top">
                <h2>{t("detail.title")}</h2>
                {t("loading")}
            </div>
        );
    }

    if (error || !data) {
        return (
            <div className="uk-margin-top">
                <h2>{t("detail.title")}</h2>
                {back}
                <div className="uk-alert uk-alert-danger">
                    {t("detail.error_loading")}
                </div>
            </div>
        );
    }

    return (
        <div className="uk-margin-top">
            <h2>
                {t("detail.title")} <code>{data.code}</code>
            </h2>
            {back}
            <StripeRefundReminder />

            <table className="uk-table uk-table-small uk-table-divider">
                <tbody>
                    <Row title={t("columns.status")}>
                        <GiftCodeStatusLabels code={data} />
                    </Row>
                    <Row title={t("columns.package")}>
                        <Link to={`/sales/product/${data.product_id}`}>
                            {data.product_name}
                        </Link>
                    </Row>
                    <Row title={t("columns.valid_until")}>
                        {data.valid_until}
                    </Row>
                    <Row title={t("columns.price_paid")}>
                        {formatPrice(data.price_paid)}
                    </Row>
                    <Row title={t("detail.source")}>
                        {t(`sources.${data.source}`)}
                    </Row>
                    <Row title={t("detail.stripe_payment")}>
                        {data.stripe_payment_id ?? t("detail.none")}
                    </Row>
                    <Row title={t("columns.buyer")}>{data.buyer_name}</Row>
                    <Row title={t("detail.buyer_email")}>
                        {data.buyer_email}
                    </Row>
                    <Row title={t("columns.giver")}>{data.giver_name}</Row>
                    <Row title={t("columns.receiver")}>
                        {data.receiver_name}
                    </Row>
                    <Row title={t("detail.created_at")}>
                        <DateTimeShow date={data.created_at} />
                    </Row>
                    {data.status === "redeemed" && (
                        <>
                            <Row title={t("detail.redeemed_by")}>
                                {data.redeemed_by_member_id !== null && (
                                    <Link
                                        to={`/membership/members/${data.redeemed_by_member_id}`}
                                    >
                                        #{data.redeemed_by_member_number}{" "}
                                        {personName(
                                            data.redeemed_by_firstname,
                                            data.redeemed_by_lastname,
                                        )}
                                    </Link>
                                )}
                            </Row>
                            <Row title={t("detail.redeemed_at")}>
                                <DateTimeShow date={data.redeemed_at ?? ""} />
                            </Row>
                            {data.redeemed_transaction_id !== null && (
                                <Row title={t("detail.order")}>
                                    <Link
                                        to={`/sales/order/${data.redeemed_transaction_id}`}
                                    >
                                        {data.redeemed_transaction_id}
                                    </Link>
                                </Row>
                            )}
                        </>
                    )}
                    {data.status === "cancelled" && (
                        <>
                            <Row title={t("detail.cancelled_by")}>
                                {data.cancelled_by_member_id !== null && (
                                    <Link
                                        to={`/membership/members/${data.cancelled_by_member_id}`}
                                    >
                                        {personName(
                                            data.cancelled_by_firstname,
                                            data.cancelled_by_lastname,
                                        )}
                                    </Link>
                                )}
                            </Row>
                            <Row title={t("detail.cancelled_at")}>
                                <DateTimeShow date={data.cancelled_at ?? ""} />
                            </Row>
                        </>
                    )}
                    <Row title={t("detail.note")}>
                        {data.note?.trim() ? (
                            <span style={{ whiteSpace: "pre-wrap" }}>
                                {data.note}
                            </span>
                        ) : (
                            t("detail.none")
                        )}
                    </Row>
                </tbody>
            </table>

            <CancelForm giftCode={data} onDone={refresh} />
        </div>
    );
};

export default function GiftCodeShow() {
    const { id } = useParams();
    return isGiftCodeId(id) ? <GiftCodeDetail id={id} /> : <NotFound />;
}
