export type GiftCodeStatus = "active" | "redeemed" | "cancelled";

export type GiftCodeSource = "campaign" | "admin";

export const GIFT_CODE_STATUSES: GiftCodeStatus[] = [
    "active",
    "redeemed",
    "cancelled",
];

/** A gift code as `/webshop/gift_code/search` and `/webshop/gift_code/<id>` return it. */
export interface GiftCode {
    id: number;
    code: string;
    product_id: number;
    product_name: string;
    status: GiftCodeStatus;
    /** Derived by the server: the code is active but its last valid day has passed. */
    expired: boolean;
    source: GiftCodeSource;
    valid_until: string;
    /** An amount with two decimals, as text. */
    price_paid: string;
    stripe_payment_id: string | null;
    buyer_name: string | null;
    buyer_email: string | null;
    giver_name: string | null;
    receiver_name: string | null;
    note: string | null;
    created_at: string;
    redeemed_by_member_id: number | null;
    redeemed_by_member_number: number | null;
    redeemed_by_firstname: string | null;
    redeemed_by_lastname: string | null;
    redeemed_at: string | null;
    redeemed_transaction_id: number | null;
    cancelled_by_member_id: number | null;
    cancelled_by_firstname: string | null;
    cancelled_by_lastname: string | null;
    cancelled_at: string | null;
}

export interface GiftCodeSearchResult {
    total: number;
    page: number;
    page_size: number;
    last_page: number;
    data: GiftCode[];
}

export interface UnusedGroup {
    count: number;
    total_price_paid: string;
    /**
     * The `status` and `expired` of these rows are today's, not the state on the report date, so the report does not
     * show them. The report does not send the note.
     */
    codes: Omit<GiftCode, "note">[];
}

export interface UnusedReport {
    date: string;
    valid: UnusedGroup;
    expired: UnusedGroup;
}

export interface LabAccessMember {
    member_id: number;
    member_number: number;
    firstname: string;
    lastname: string | null;
    lab_access_days: number;
    gift_code_count: number;
}

export interface LabAccessReport {
    since: string;
    limit_days: number;
    members: LabAccessMember[];
}

export const PAGE_SIZE = 25;

/**
 * Only a number is the id of a gift code in the address of a page. Anything else, such as a code that was pasted there,
 * is never sent to the API.
 */
export const isGiftCodeId = (id: string | undefined): id is string =>
    id !== undefined && /^\d{1,10}$/.test(id);

/** What the API accepts as the length of a cancel note, counted in characters as Python counts them. */
export const MAX_CANCEL_NOTE_LENGTH = 1000;

export interface SearchBody {
    search?: string;
    status?: GiftCodeStatus;
    sort_by: "created_at";
    sort_order: "desc";
    page: number;
    page_size: number;
}

/**
 * Everything the search sends goes in the body of a POST. The API refuses a query string, because the access log writes
 * the address and a code typed into the search must not end up there.
 */
export const buildSearchBody = (
    search: string,
    status: GiftCodeStatus | "",
    page: number,
): SearchBody => {
    const body: SearchBody = {
        sort_by: "created_at",
        sort_order: "desc",
        page,
        page_size: PAGE_SIZE,
    };
    const trimmed = search.trim();
    if (trimmed) {
        body.search = trimmed;
    }
    if (status) {
        body.status = status;
    }
    return body;
};

/** Only an active code that has not expired can be cancelled. */
export const canCancel = (
    code: Pick<GiftCode, "status" | "expired">,
): boolean => code.status === "active" && !code.expired;

/** The note is trimmed before it is checked, as the API does. */
export const cancelNoteProblem = (
    note: string,
): "required" | "too_long" | null => {
    const trimmed = note.trim();
    if (!trimmed) {
        return "required";
    }
    // Spread counts code points, not UTF-16 units: an emoji is one character to the API.
    if ([...trimmed].length > MAX_CANCEL_NOTE_LENGTH) {
        return "too_long";
    }
    return null;
};

export type CancelRefusalKey =
    | "errors.cancel_redeemed"
    | "errors.cancel_cancelled"
    | "errors.cancel_expired"
    | "errors.cancel_note_required";

/** The text for a refusal, by the `what` code the API sends. Null when the code is not one we know. */
export const cancelRefusalKey = (
    what: string | null | undefined,
): CancelRefusalKey | null => {
    switch (what) {
        case "redeemed":
            return "errors.cancel_redeemed";
        case "cancelled":
            return "errors.cancel_cancelled";
        case "expired":
            return "errors.cancel_expired";
        case "required":
            return "errors.cancel_note_required";
        default:
            return null;
    }
};

const amountFormatter = new Intl.NumberFormat("sv-SE", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
});

/** An amount sent as text, such as "1750.30", written as 1 750,30. Text that is not a number is returned as it is. */
export const formatAmount = (amount: string): string => {
    const value = Number(amount);
    return amount.trim() === "" || !Number.isFinite(value)
        ? amount
        : amountFormatter.format(value);
};

/** A price with its currency, where the space before "kr" does not break, so the amount stays on one line. */
export const formatPrice = (amount: string): string =>
    `${formatAmount(amount)}\u00a0kr`;

export const personName = (
    firstname: string | null,
    lastname: string | null,
): string => [firstname, lastname].filter(Boolean).join(" ");

/** A created code as it is written to people: GIFT-XXXX-XXXX. A code of any other form is returned as it is. */
export const formatGiftCode = (code: string): string =>
    code.replace(/^(GIFT)([A-Z0-9]{4})([A-Z0-9]{4})$/, "$1-$2-$3");

/** What `/webshop/gift_code/create_options` returns. The dates are written as YYYY-MM-DD. */
export interface CreateOptions {
    packages: { id: number; name: string }[];
    /** The makerspace's day, which may differ from the day where the browser is. */
    today: string;
    latest_valid_until: string;
}

export interface CreateForm {
    /** The id of the package as the select has it, empty when none is chosen. */
    productId: string;
    validUntil: string;
    giverName: string;
    receiverName: string;
    note: string;
}

export const MONTHS_VALID_PRESETS = [1, 3, 6, 9, 12];
export const DEFAULT_MONTHS_VALID = 12;

/** The API's limits, counted in characters as Python counts them. */
export const MAX_NAME_LENGTH = 255;
export const MAX_CREATE_NOTE_LENGTH = 1000;

/**
 * The same day of the month `months` later, or the last day of that month when it is shorter. The date is YYYY-MM-DD
 * and is calculated in UTC, so the browser's time zone cannot move it to another day.
 */
export const addMonths = (day: string, months: number): string => {
    const [year = 0, month = 1, dayOfMonth = 1] = day.split("-").map(Number);
    const lastDay = new Date(Date.UTC(year, month + months, 0));
    lastDay.setUTCDate(Math.min(dayOfMonth, lastDay.getUTCDate()));
    return lastDay.toISOString().slice(0, 10);
};

export const emptyCreateForm = (options: CreateOptions): CreateForm => ({
    productId: "",
    validUntil: addMonths(options.today, DEFAULT_MONTHS_VALID),
    giverName: "",
    receiverName: "",
    note: "",
});

export type CreateProblem =
    | "create_package"
    | "create_valid_until"
    | "create_name_too_long"
    | "create_note_too_long";

/** The first thing the API would refuse in the form. */
export const createProblem = (
    form: CreateForm,
    options: CreateOptions,
): CreateProblem | null => {
    const tooLong = (text: string, max: number) =>
        [...text.trim()].length > max;

    if (!options.packages.some((p) => String(p.id) === form.productId)) {
        return "create_package";
    }
    // Dates written as YYYY-MM-DD sort as text. A cleared or incomplete date is an empty string.
    if (
        !/^\d{4}-\d{2}-\d{2}$/.test(form.validUntil) ||
        form.validUntil < options.today ||
        form.validUntil > options.latest_valid_until
    ) {
        return "create_valid_until";
    }
    if (
        tooLong(form.giverName, MAX_NAME_LENGTH) ||
        tooLong(form.receiverName, MAX_NAME_LENGTH)
    ) {
        return "create_name_too_long";
    }
    if (tooLong(form.note, MAX_CREATE_NOTE_LENGTH)) {
        return "create_note_too_long";
    }
    return null;
};

/** The API trims the texts and stores an empty one as none. */
export const buildCreateBody = (form: CreateForm) => ({
    product_id: Number(form.productId),
    valid_until: form.validUntil,
    giver_name: form.giverName,
    receiver_name: form.receiverName,
    note: form.note,
});
