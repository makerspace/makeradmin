import React from "react";
import { useTranslation } from "../i18n/hooks";
import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { get } from "../gateway";
import { useJson } from "../Hooks/useJson";
import {
    GiftCodeLink,
    GiftCodePeople,
    StripeRefundReminder,
} from "./GiftCodeParts";
import {
    formatPrice,
    LabAccessReport,
    UnusedGroup,
    UnusedReport,
} from "./giftCodes";

const today = () => {
    const now = new Date();
    const month = String(now.getMonth() + 1).padStart(2, "0");
    const day = String(now.getDate()).padStart(2, "0");
    return `${now.getFullYear()}-${month}-${day}`;
};

/**
 * One group of the unused-on-a-date report. The rows carry today's status and expired flag, which say nothing about the
 * report date, so the table leaves them out. The page of each code shows its current state.
 */
export const UnusedGroupTable = ({
    title,
    description,
    group,
}: {
    title: string;
    description: string;
    group: UnusedGroup;
}) => {
    const { t } = useTranslation("gift_code_admin");
    return (
        <div className="uk-margin-medium-top">
            <h4>
                {title} <span className="uk-text-muted">{description}</span>
            </h4>
            <p>
                <strong>
                    {t("report.unused.summary", {
                        count: group.count,
                        total: formatPrice(group.total_price_paid),
                    })}
                </strong>
            </p>
            {group.codes.length === 0 ? (
                <p className="uk-text-muted">{t("report.unused.empty")}</p>
            ) : (
                <div className="uk-overflow-auto">
                    <table className="uk-table uk-table-small uk-table-striped">
                        <thead>
                            <tr>
                                <th>{t("columns.code")}</th>
                                <th>{t("columns.package")}</th>
                                <th>{t("columns.valid_until")}</th>
                                <th className="uk-text-right">
                                    {t("columns.price_paid")}
                                </th>
                                <th className="uk-width-1-3">
                                    {t("columns.people")}
                                </th>
                            </tr>
                        </thead>
                        <tbody>
                            {group.codes.map((code) => (
                                <tr key={code.id}>
                                    <td>
                                        <GiftCodeLink
                                            id={code.id}
                                            code={code.code}
                                        />
                                    </td>
                                    <td>{code.product_name}</td>
                                    <td className="uk-text-nowrap">
                                        {code.valid_until}
                                    </td>
                                    <td className="uk-text-right uk-text-nowrap">
                                        {formatPrice(code.price_paid)}
                                    </td>
                                    <td>
                                        <GiftCodePeople code={code} />
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            )}
        </div>
    );
};

const UnusedOnDate = () => {
    const { t } = useTranslation("gift_code_admin");
    const [dateInput, setDateInput] = useState(today());
    const [date, setDate] = useState(dateInput);
    const [report, setReport] = useState<UnusedReport | null>(null);
    const [isLoading, setLoading] = useState(false);
    const [failed, setFailed] = useState(false);

    useEffect(() => {
        if (!date) {
            return;
        }
        // A slow answer for an earlier date must not replace the answer for the current one.
        let current = true;
        setLoading(true);
        get({
            url: "/webshop/gift_code/report/unused",
            params: { date },
            errorMessage: "Error when getting the gift code report:",
        })
            .then((response) => {
                if (current) {
                    setReport(
                        response ? (response.data as UnusedReport) : null,
                    );
                    setFailed(!response);
                    setLoading(false);
                }
            })
            .catch(() => {
                if (current) {
                    setReport(null);
                    setFailed(true);
                    setLoading(false);
                }
            });
        return () => {
            current = false;
        };
    }, [date]);

    const onSubmit = (e: FormEvent) => {
        e.preventDefault();
        setDate(dateInput);
    };

    return (
        <section>
            <h3>{t("report.unused.title")}</h3>
            <p>{t("report.unused.description")}</p>
            <form className="uk-grid-small" data-uk-grid onSubmit={onSubmit}>
                <div>
                    <label className="uk-form-label" htmlFor="gift-code-date">
                        {t("report.unused.date_label")}
                    </label>
                    <input
                        id="gift-code-date"
                        type="date"
                        className="uk-input"
                        required
                        max={today()}
                        value={dateInput}
                        onChange={(e) => setDateInput(e.target.value)}
                    />
                </div>
                <div className="uk-flex uk-flex-bottom">
                    <button
                        type="submit"
                        className="uk-button uk-button-primary"
                    >
                        {t("report.unused.show")}
                    </button>
                </div>
            </form>

            {failed && (
                <div className="uk-alert uk-alert-danger uk-margin-top">
                    {t("report.unused.error_loading")}
                </div>
            )}
            {isLoading && <div className="uk-margin-top">{t("loading")}</div>}

            {report && !isLoading && (
                <div>
                    <h3 className="uk-margin-medium-top">{report.date}</h3>
                    <UnusedGroupTable
                        title={t("report.unused.valid")}
                        description={t("report.unused.valid_description")}
                        group={report.valid}
                    />
                    <UnusedGroupTable
                        title={t("report.unused.expired")}
                        description={t("report.unused.expired_description")}
                        group={report.expired}
                    />
                </div>
            )}
        </section>
    );
};

const LabAccessOverLimit = () => {
    const { t } = useTranslation("gift_code_admin");
    const { data, isLoading, error } = useJson<LabAccessReport>({
        url: "/webshop/gift_code/report/lab_access_over_limit",
    });

    return (
        <section className="uk-margin-large-top">
            <h3>{t("report.lab_access.title")}</h3>
            {isLoading && <div>{t("loading")}</div>}
            {error && (
                <div className="uk-alert uk-alert-danger">
                    {t("report.lab_access.error_loading")}
                </div>
            )}
            {data && (
                <>
                    <p>
                        {t("report.lab_access.description", {
                            limit_days: data.limit_days,
                            since: data.since,
                        })}
                    </p>
                    {data.members.length === 0 ? (
                        <p className="uk-text-muted">
                            {t("report.lab_access.empty")}
                        </p>
                    ) : (
                        <table className="uk-table uk-table-small uk-table-striped">
                            <thead>
                                <tr>
                                    <th>{t("report.lab_access.member")}</th>
                                    <th className="uk-text-right">
                                        {t("report.lab_access.days")}
                                    </th>
                                    <th className="uk-text-right">
                                        {t("report.lab_access.codes")}
                                    </th>
                                </tr>
                            </thead>
                            <tbody>
                                {data.members.map((member) => (
                                    <tr key={member.member_id}>
                                        <td>
                                            <Link
                                                to={`/membership/members/${member.member_id}`}
                                            >
                                                #{member.member_number}{" "}
                                                {member.firstname}{" "}
                                                {member.lastname}
                                            </Link>
                                        </td>
                                        <td className="uk-text-right">
                                            {member.lab_access_days}
                                        </td>
                                        <td className="uk-text-right">
                                            {member.gift_code_count}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    )}
                </>
            )}
        </section>
    );
};

export default function GiftCodeReport() {
    const { t } = useTranslation("gift_code_admin");
    return (
        <div className="uk-margin-top">
            <h2>{t("report.title")}</h2>
            <p>
                <Link to="/sales/gift-code">{t("report.back")}</Link>
            </p>
            <StripeRefundReminder />
            <UnusedOnDate />
            <LabAccessOverLimit />
        </div>
    );
}
