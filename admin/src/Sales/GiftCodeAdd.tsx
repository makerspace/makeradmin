import React, { FormEvent, useState } from "react";
import { Link } from "react-router-dom";
import { post } from "../gateway";
import { useJson } from "../Hooks/useJson";
import { useTranslation } from "../i18n/hooks";
import {
    addMonths,
    buildCreateBody,
    CreateForm,
    CreateOptions,
    CreateProblem,
    createProblem,
    emptyCreateForm,
    formatGiftCode,
    GiftCode,
    MAX_CREATE_NOTE_LENGTH,
    MAX_NAME_LENGTH,
    MONTHS_VALID_PRESETS,
} from "./giftCodes";

const GiftCodeForm = ({
    options,
    onCreated,
}: {
    options: CreateOptions;
    onCreated: (giftCode: GiftCode) => void;
}) => {
    const { t } = useTranslation("gift_code_admin");
    const [form, setForm] = useState<CreateForm>(() =>
        emptyCreateForm(options),
    );
    const [isSaving, setSaving] = useState(false);
    const [problem, setProblem] = useState<string | null>(null);

    const change = (values: Partial<CreateForm>) =>
        setForm((current) => ({ ...current, ...values }));

    const problemText = (key: CreateProblem): string => {
        switch (key) {
            case "create_package":
                return t("errors.create_package");
            case "create_valid_until":
                return t("errors.create_valid_until", {
                    earliest: options.today,
                    latest: options.latest_valid_until,
                });
            case "create_name_too_long":
                return t("errors.create_name_too_long", {
                    max: MAX_NAME_LENGTH,
                });
            case "create_note_too_long":
                return t("errors.create_note_too_long", {
                    max: MAX_CREATE_NOTE_LENGTH,
                });
        }
    };

    const onSubmit = async (e: FormEvent) => {
        e.preventDefault();
        const found = createProblem(form, options);
        if (found) {
            setProblem(problemText(found));
            return;
        }

        setProblem(null);
        // The button stays disabled until the answer is here, so a double click does not create two codes.
        setSaving(true);
        try {
            const response = await post({
                url: "/webshop/gift_code",
                data: buildCreateBody(form),
                allowedErrorCodes: [422],
                errorMessage: "Error when creating the gift code:",
            });
            if (response?.status === "created") {
                onCreated(response.data);
                return;
            }
            // Without a response the gateway has already told the admin why.
            if (response) {
                setProblem(String(response.message));
            }
        } catch {
            // The gateway has shown the error.
        }
        setSaving(false);
    };

    const textField = (
        id: string,
        label: string,
        name: "giverName" | "receiverName",
    ) => (
        <div className="uk-margin">
            <label className="uk-form-label" htmlFor={id}>
                {label} ({t("create.optional")})
            </label>
            <div className="uk-form-controls">
                <input
                    id={id}
                    type="text"
                    className="uk-input"
                    autoComplete="off"
                    value={form[name]}
                    onChange={(e) => change({ [name]: e.target.value })}
                />
            </div>
        </div>
    );

    return (
        <form className="uk-form-stacked" onSubmit={onSubmit}>
            <p>{t("create.explanation")}</p>
            <div className="uk-margin">
                <label className="uk-form-label" htmlFor="gift-code-package">
                    {t("columns.package")}
                </label>
                <div className="uk-form-controls">
                    <select
                        id="gift-code-package"
                        className="uk-select"
                        required
                        value={form.productId}
                        onChange={(e) => change({ productId: e.target.value })}
                    >
                        <option value="">
                            {t("create.package_placeholder")}
                        </option>
                        {options.packages.map((p) => (
                            <option key={p.id} value={p.id}>
                                {p.name}
                            </option>
                        ))}
                    </select>
                </div>
                {options.packages.length === 0 && (
                    <div className="uk-text-warning">
                        {t("create.no_packages")}
                    </div>
                )}
            </div>
            <div className="uk-margin">
                <span className="uk-form-label" id="gift-code-months">
                    {t("create.redeemable_for")}
                </span>
                <div
                    className="uk-flex uk-flex-wrap"
                    style={{ gap: "5px" }}
                    role="group"
                    aria-labelledby="gift-code-months"
                >
                    {MONTHS_VALID_PRESETS.map((months) => {
                        const day = addMonths(options.today, months);
                        const isChosen = form.validUntil === day;
                        return (
                            <button
                                key={months}
                                type="button"
                                className={`uk-button uk-button-small ${
                                    isChosen
                                        ? "uk-button-primary"
                                        : "uk-button-default"
                                }`}
                                aria-pressed={isChosen}
                                onClick={() => change({ validUntil: day })}
                            >
                                {t("create.months", { count: months })}
                            </button>
                        );
                    })}
                </div>
            </div>
            <div className="uk-margin">
                <label
                    className="uk-form-label"
                    htmlFor="gift-code-valid-until"
                >
                    {t("columns.valid_until")}
                </label>
                <div className="uk-form-controls">
                    <input
                        id="gift-code-valid-until"
                        type="date"
                        className="uk-input uk-form-width-medium"
                        required
                        min={options.today}
                        max={options.latest_valid_until}
                        value={form.validUntil}
                        onChange={(e) => change({ validUntil: e.target.value })}
                    />
                </div>
                <div className="uk-text-meta">
                    {t("create.valid_until_hint")}
                </div>
            </div>
            {textField("gift-code-giver", t("columns.giver"), "giverName")}
            {textField(
                "gift-code-receiver",
                t("columns.receiver"),
                "receiverName",
            )}
            <div className="uk-margin">
                <label className="uk-form-label" htmlFor="gift-code-note">
                    {t("detail.note")} ({t("create.optional")})
                </label>
                <div className="uk-form-controls">
                    <textarea
                        id="gift-code-note"
                        className="uk-textarea"
                        rows={4}
                        value={form.note}
                        onChange={(e) => change({ note: e.target.value })}
                    />
                </div>
            </div>
            {problem && (
                <div className="uk-alert uk-alert-danger" role="alert">
                    {problem}
                </div>
            )}
            <button
                type="submit"
                className="uk-button uk-button-primary"
                disabled={isSaving}
            >
                {t("create.submit")}
            </button>
        </form>
    );
};

const CreatedGiftCode = ({
    giftCode,
    onCreateAnother,
}: {
    giftCode: GiftCode;
    onCreateAnother: () => void;
}) => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <>
            <div className="uk-alert uk-alert-success" role="status">
                {t("create.success")}{" "}
                <strong>
                    <code className="uk-text-nowrap">
                        {formatGiftCode(giftCode.code)}
                    </code>
                </strong>
            </div>
            <table className="uk-table uk-table-small uk-table-divider">
                <tbody>
                    <tr>
                        <th className="uk-width-small uk-text-nowrap">
                            {t("columns.package")}
                        </th>
                        <td>{giftCode.product_name}</td>
                    </tr>
                    <tr>
                        <th className="uk-width-small uk-text-nowrap">
                            {t("columns.valid_until")}
                        </th>
                        <td>{giftCode.valid_until}</td>
                    </tr>
                </tbody>
            </table>
            <p>
                <Link to={`/sales/gift-code/${giftCode.id}`}>
                    {t("create.show_code")}
                </Link>
            </p>
            <button
                type="button"
                className="uk-button uk-button-primary"
                onClick={onCreateAnother}
            >
                {t("create.another")}
            </button>
        </>
    );
};

export default function GiftCodeAdd() {
    const { t } = useTranslation("gift_code_admin");
    // The code is shown from the answer, because an admin who may create codes may not be allowed to read them. It is
    // kept only here: the address and the location's state stay in the browser's history.
    const [created, setCreated] = useState<GiftCode | null>(null);
    const { data, isLoading } = useJson<CreateOptions>({
        url: "/webshop/gift_code/create_options",
    });

    return (
        <div className="uk-margin-top">
            <h2>{t("create.title")}</h2>
            <p>
                <Link to="/sales/gift-code">{t("detail.back")}</Link>
            </p>
            {created ? (
                <CreatedGiftCode
                    giftCode={created}
                    onCreateAnother={() => setCreated(null)}
                />
            ) : data ? (
                <GiftCodeForm options={data} onCreated={setCreated} />
            ) : isLoading ? (
                t("loading")
            ) : (
                <div className="uk-alert uk-alert-danger">
                    {t("create.error_loading")}
                </div>
            )}
        </div>
    );
}
