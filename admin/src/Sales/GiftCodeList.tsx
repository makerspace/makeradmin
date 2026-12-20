import { useTranslation } from "../i18n/hooks";
import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import DateTimeShow from "../Components/DateTimeShow";
import { post } from "../gateway";
import {
    GiftCodeLink,
    GiftCodeStatusLabels,
    StripeRefundReminder,
} from "./GiftCodeParts";
import {
    buildSearchBody,
    formatAmount,
    GIFT_CODE_STATUSES,
    GiftCodeSearchResult,
    GiftCodeStatus,
    personName,
} from "./giftCodes";

/**
 * The search, the status filter and the page are state of the component and nowhere else: not in the address, so that
 * a code typed here does not reach the browser history or the server's access log.
 */
export default function GiftCodeList() {
    const { t } = useTranslation("gift_code_admin");
    const [searchInput, setSearchInput] = useState("");
    const [statusInput, setStatusInput] = useState<GiftCodeStatus | "">("");
    const [search, setSearch] = useState("");
    const [status, setStatus] = useState<GiftCodeStatus | "">("");
    const [page, setPage] = useState(1);
    const [result, setResult] = useState<GiftCodeSearchResult | null>(null);
    const [isLoading, setLoading] = useState(true);
    const [failed, setFailed] = useState(false);

    useEffect(() => {
        // A slow answer to an earlier search must not replace the answer to the current one.
        let current = true;
        setLoading(true);
        post({
            url: "/webshop/gift-code/search",
            data: buildSearchBody(search, status, page),
            expectedDataStatus: "ok",
            errorMessage: "Error when searching gift codes:",
        })
            .then((response) => {
                if (current) {
                    setResult(response as GiftCodeSearchResult | null);
                    setFailed(response === null);
                    setLoading(false);
                }
            })
            .catch(() => {
                if (current) {
                    setResult(null);
                    setFailed(true);
                    setLoading(false);
                }
            });
        return () => {
            current = false;
        };
    }, [search, status, page]);

    const onSubmit = (e: FormEvent) => {
        e.preventDefault();
        setSearch(searchInput);
        setStatus(statusInput);
        setPage(1);
    };

    return (
        <div className="uk-margin-top">
            <h2>{t("list.title")}</h2>
            <StripeRefundReminder />
            <p>
                <Link to="/sales/gift-code/report">
                    {t("list.report_link")}
                </Link>
            </p>

            <form
                className="uk-grid-small uk-margin-bottom"
                data-uk-grid
                onSubmit={onSubmit}
            >
                <div className="uk-width-expand@s">
                    <label className="uk-form-label" htmlFor="gift-code-search">
                        {t("list.search_label")}
                    </label>
                    <input
                        id="gift-code-search"
                        type="text"
                        className="uk-input"
                        autoComplete="off"
                        placeholder={t("list.search_placeholder")}
                        value={searchInput}
                        onChange={(e) => setSearchInput(e.target.value)}
                    />
                </div>
                <div className="uk-width-1-4@s">
                    <label className="uk-form-label" htmlFor="gift-code-status">
                        {t("list.status_label")}
                    </label>
                    <select
                        id="gift-code-status"
                        className="uk-select"
                        value={statusInput}
                        onChange={(e) =>
                            setStatusInput(
                                e.target.value as GiftCodeStatus | "",
                            )
                        }
                    >
                        <option value="">{t("list.all_statuses")}</option>
                        {GIFT_CODE_STATUSES.map((s) => (
                            <option key={s} value={s}>
                                {t(`status.${s}`)}
                            </option>
                        ))}
                    </select>
                </div>
                <div className="uk-width-auto@s uk-flex uk-flex-bottom">
                    <button
                        type="submit"
                        className="uk-button uk-button-primary"
                    >
                        {t("list.search_button")}
                    </button>
                </div>
            </form>

            {failed && (
                <div className="uk-alert uk-alert-danger">
                    {t("list.error_loading")}
                </div>
            )}

            {isLoading && !result && <div>{t("loading")}</div>}

            {result && (
                <>
                    <div
                        className="uk-overflow-auto"
                        style={{ opacity: isLoading ? 0.5 : 1 }}
                    >
                        <table className="uk-table uk-table-small uk-table-striped uk-table-hover">
                            <thead>
                                <tr>
                                    <th>{t("columns.code")}</th>
                                    <th>{t("columns.package")}</th>
                                    <th>{t("columns.status")}</th>
                                    <th>{t("columns.valid_until")}</th>
                                    <th className="uk-text-right">
                                        {t("columns.price_paid")}
                                    </th>
                                    <th>{t("columns.buyer")}</th>
                                    <th>{t("columns.giver")}</th>
                                    <th>{t("columns.receiver")}</th>
                                    <th>{t("columns.redeemed_by")}</th>
                                    <th>{t("columns.redeemed_at")}</th>
                                </tr>
                            </thead>
                            <tbody>
                                {result.data.map((code) => (
                                    <tr key={code.id}>
                                        <td>
                                            <GiftCodeLink
                                                id={code.id}
                                                code={code.code}
                                            />
                                        </td>
                                        <td>{code.product_name}</td>
                                        <td>
                                            <GiftCodeStatusLabels code={code} />
                                        </td>
                                        <td>{code.valid_until}</td>
                                        <td className="uk-text-right">
                                            {formatAmount(code.price_paid)} kr
                                        </td>
                                        <td>
                                            {code.buyer_name}
                                            {code.buyer_email && (
                                                <div className="uk-text-meta">
                                                    {code.buyer_email}
                                                </div>
                                            )}
                                        </td>
                                        <td>{code.giver_name}</td>
                                        <td>{code.receiver_name}</td>
                                        <td>
                                            {code.redeemed_by_member_id !==
                                                null && (
                                                <Link
                                                    to={`/membership/members/${code.redeemed_by_member_id}`}
                                                >
                                                    #
                                                    {
                                                        code.redeemed_by_member_number
                                                    }{" "}
                                                    {personName(
                                                        code.redeemed_by_firstname,
                                                        code.redeemed_by_lastname,
                                                    )}
                                                </Link>
                                            )}
                                        </td>
                                        <td>
                                            {code.redeemed_at ? (
                                                <DateTimeShow
                                                    date={code.redeemed_at}
                                                />
                                            ) : null}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                    {result.data.length === 0 && <p>{t("list.empty")}</p>}

                    <ul className="uk-pagination uk-flex-center">
                        <li className={result.page <= 1 ? "uk-disabled" : ""}>
                            <a
                                onClick={() =>
                                    result.page > 1 && setPage(result.page - 1)
                                }
                            >
                                {t("list.previous")}
                            </a>
                        </li>
                        <li className="uk-margin-small-left uk-margin-small-right">
                            <span>
                                {t("list.summary", {
                                    total: result.total,
                                    page: result.page,
                                    last_page: result.last_page,
                                })}
                            </span>
                        </li>
                        <li
                            className={
                                result.page >= result.last_page
                                    ? "uk-disabled"
                                    : ""
                            }
                        >
                            <a
                                onClick={() =>
                                    result.page < result.last_page &&
                                    setPage(result.page + 1)
                                }
                            >
                                {t("list.next")}
                            </a>
                        </li>
                    </ul>
                </>
            )}
        </div>
    );
}
