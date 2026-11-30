import { Chart, ChartConfiguration, ChartDataset } from "chart.js";
import ButtonGroup from "Components/ButtonGroup";
import { useJson } from "Hooks/useJson";
import React, { useEffect, useMemo } from "react";
import "../Charts";
import { colorScale } from "../colors";

type OutcomeCounts = {
    resolved: number;
    completed: number;
    ignored: number;
};

type MonthTrend = {
    month: string;
    overall: OutcomeCounts;
    by_level: { [level: string]: OutcomeCounts };
    by_size: { [size: string]: OutcomeCounts };
    members_assigned: number;
    members_completed: number;
    first_time_completers: number;
    assigned_to_unresponsive: number;
};

type PendingDay = {
    date: string;
    overdue_recurring: number;
    open_one_off: number;
    total: number;
};

type TaskTrends = {
    months: MonthTrend[];
    pending: PendingDay[];
};

type Grouping = "level" | "size";
const Groupings: Grouping[] = ["level", "size"];
const GroupingNames: { [key in Grouping]: string } = {
    level: "By level",
    size: "By size",
};

// Easiest first, so that the legend and colors follow the difficulty.
const GroupOrder: { [key in Grouping]: string[] } = {
    level: ["Intro1", "1", "2", "3", "4"],
    size: ["TRIVIAL", "SMALL", "MEDIUM", "LARGE", "VERY_LARGE"],
};

const groupLabel = (grouping: Grouping, group: string): string => {
    if (grouping === "level") {
        return group === "none" ? "No level" : `Level ${group}`;
    }
    const lower = group.toLowerCase().replace("_", " ");
    return lower.charAt(0).toUpperCase() + lower.slice(1);
};

const ChartCanvas = ({ config }: { config: ChartConfiguration }) => {
    const [container, setContainer] = React.useState<HTMLCanvasElement | null>(
        null,
    );

    useEffect(() => {
        if (container === null) return;
        const chart = new Chart(container, config);
        return () => chart.destroy();
    }, [container, config]);

    return <canvas ref={setContainer} />;
};

const rate = (counts: OutcomeCounts | undefined): number | null =>
    counts && counts.resolved > 0 ? counts.completed / counts.resolved : null;

const completionRateConfig = (
    months: MonthTrend[],
    grouping: Grouping,
): ChartConfiguration => {
    const key = grouping === "level" ? "by_level" : "by_size";
    const present = new Set(months.flatMap((m) => Object.keys(m[key])));
    const order = GroupOrder[grouping];
    const groups = [
        ...order.filter((g) => present.has(g)),
        ...Array.from(present)
            .filter((g) => !order.includes(g))
            .sort(),
    ];
    const colors = colorScale(groups.length);

    const responded = months.map((m) => ({
        resolved: m.overall.resolved - m.overall.ignored,
        completed: m.overall.completed,
        ignored: 0,
    }));

    const series = (
        label: string,
        counts: (OutcomeCounts | undefined)[],
        color: string,
        extra: Partial<ChartDataset<"line", (number | null)[]>> = {},
    ) => ({
        counts,
        dataset: {
            label,
            data: counts.map(rate),
            borderColor: color,
            backgroundColor: color,
            spanGaps: true,
            ...extra,
        } as ChartDataset<"line", (number | null)[]>,
    });

    const allSeries = [
        series(
            "Overall",
            months.map((m) => m.overall),
            "black",
            { borderWidth: 4 },
        ),
        series("Overall, among members who responded", responded, "#888", {
            borderDash: [6, 4],
        }),
        ...groups.map((group, i) =>
            series(
                groupLabel(grouping, group),
                months.map((m) => m[key][group]),
                colors[i]!,
            ),
        ),
    ];

    return {
        type: "line",
        data: {
            labels: months.map((m) => m.month),
            datasets: allSeries.map((s) => s.dataset),
        },
        options: {
            plugins: {
                tooltip: {
                    mode: "index",
                    intersect: false,
                    callbacks: {
                        label: (context) => {
                            const counts =
                                allSeries[context.datasetIndex]?.counts[
                                    context.dataIndex
                                ];
                            const percent = (context.parsed.y! * 100).toFixed(
                                0,
                            );
                            return `${context.dataset.label}: ${percent}% (${counts?.completed} of ${counts?.resolved})`;
                        },
                    },
                },
            },
            scales: {
                y: {
                    min: 0,
                    max: 1,
                    title: {
                        display: true,
                        text: "Assigned tasks completed",
                    },
                    ticks: {
                        callback: (value) =>
                            `${(Number(value) * 100).toFixed(0)}%`,
                    },
                },
            },
            responsive: true,
            animation: false,
        },
    };
};

const pendingConfig = (pending: PendingDay[]): ChartConfiguration => {
    const colors = colorScale(3);
    const series = (
        label: string,
        value: (day: PendingDay) => number,
        color: string,
        extra: Partial<ChartDataset<"line", { x: number; y: number }[]>> = {},
    ): ChartDataset<"line", { x: number; y: number }[]> =>
        ({
            label,
            data: pending.map((day) => ({
                x: new Date(day.date).getTime(),
                y: value(day),
            })),
            borderColor: color,
            backgroundColor: color,
            pointRadius: 0,
            borderWidth: 2,
            ...extra,
        }) as ChartDataset<"line", { x: number; y: number }[]>;

    return {
        type: "line",
        data: {
            datasets: [
                series(
                    "Overdue recurring tasks",
                    (day) => day.overdue_recurring,
                    colors[0]!,
                ),
                series(
                    "Open one-off tasks",
                    (day) => day.open_one_off,
                    colors[1]!,
                ),
                series("All tasks", (day) => day.total, "#888", {
                    borderDash: [6, 4],
                    borderWidth: 1,
                }),
            ],
        },
        options: {
            plugins: {
                tooltip: { mode: "index", intersect: false },
            },
            scales: {
                x: {
                    type: "time",
                    time: { unit: "month", tooltipFormat: "yyyy-MM-dd" },
                },
                y: {
                    min: 0,
                    title: { display: true, text: "Tasks" },
                    ticks: { precision: 0 },
                },
            },
            responsive: true,
            animation: false,
        },
    };
};

const outcomesConfig = (months: MonthTrend[]): ChartConfiguration => {
    const bar = (
        label: string,
        value: (m: MonthTrend) => number,
        color: string,
    ): ChartDataset<"bar", number[]> => ({
        type: "bar",
        label,
        data: months.map(value),
        backgroundColor: color,
        stack: "outcome",
    });

    return {
        type: "bar",
        data: {
            labels: months.map((m) => m.month),
            datasets: [
                {
                    type: "line",
                    label: "Assigned to members who ignored their last 3 or more tasks",
                    data: months.map((m) => m.assigned_to_unresponsive),
                    borderColor: "black",
                    backgroundColor: "black",
                    borderDash: [6, 4],
                },
                bar("Completed", (m) => m.overall.completed, "#4daf4a"),
                bar(
                    "Declined",
                    (m) =>
                        m.overall.resolved -
                        m.overall.completed -
                        m.overall.ignored,
                    "#ff7f00",
                ),
                bar("Ignored", (m) => m.overall.ignored, "#bbb"),
            ],
        },
        options: {
            plugins: {
                tooltip: { mode: "index", intersect: false },
            },
            scales: {
                x: { stacked: true },
                y: {
                    stacked: true,
                    title: { display: true, text: "Assigned tasks" },
                    ticks: { precision: 0 },
                },
            },
            responsive: true,
            animation: false,
        },
    };
};

const participationConfig = (months: MonthTrend[]): ChartConfiguration => {
    const colors = colorScale(3);
    const series = (
        label: string,
        value: (m: MonthTrend) => number,
        color: string,
    ): ChartDataset<"line", number[]> => ({
        label,
        data: months.map(value),
        borderColor: color,
        backgroundColor: color,
    });

    return {
        type: "line",
        data: {
            labels: months.map((m) => m.month),
            datasets: [
                series(
                    "Members assigned a task",
                    (m) => m.members_assigned,
                    colors[1]!,
                ),
                series(
                    "Members who completed a task",
                    (m) => m.members_completed,
                    colors[2]!,
                ),
                series(
                    "Members completing their first task",
                    (m) => m.first_time_completers,
                    colors[0]!,
                ),
            ],
        },
        options: {
            plugins: {
                tooltip: { mode: "index", intersect: false },
            },
            scales: {
                y: {
                    min: 0,
                    title: { display: true, text: "Members" },
                    ticks: { precision: 0 },
                },
            },
            responsive: true,
            animation: false,
        },
    };
};

export const TaskTrendsGraphs = () => {
    const [grouping, setGrouping] = React.useState<Grouping>("level");
    const { data, isLoading, error } = useJson<TaskTrends>({
        url: "/tasks/statistics/trends",
    });

    const months = data?.months ?? null;
    const pending = data?.pending ?? null;
    const completionRate = useMemo(
        () => months && completionRateConfig(months, grouping),
        [months, grouping],
    );
    const pendingTasks = useMemo(
        () => pending && pendingConfig(pending),
        [pending],
    );
    const outcomes = useMemo(() => months && outcomesConfig(months), [months]);
    const participation = useMemo(
        () => months && participationConfig(months),
        [months],
    );

    if (isLoading) {
        return <div uk-spinner="true"></div>;
    }
    if (error || !completionRate || !pendingTasks) {
        return (
            <div className="uk-alert-danger">Could not load task trends.</div>
        );
    }
    if (months!.length === 0) {
        return null;
    }

    return (
        <div className="uk-margin-large-bottom">
            <h3>Completion rate</h3>
            <p className="uk-text-meta">
                Share of assigned tasks that the member completed, per month.
                The dashed line leaves out ignored tasks, to show how often
                members who respond also complete the task. The current month is
                incomplete.
            </p>
            <ButtonGroup
                value={grouping}
                onChange={setGrouping}
                options={Groupings}
                label={(g) => GroupingNames[g]}
            />
            <ChartCanvas config={completionRate} />

            <h3>Pending tasks</h3>
            <p className="uk-text-meta">
                Tasks waiting to be done at the end of each day. A recurring
                task is overdue when more than its repeat interval has passed
                since it was last completed. A rising line means tasks are
                coming due faster than they are done.
            </p>
            <ChartCanvas config={pendingTasks} />

            <h3>Outcome of assigned tasks</h3>
            <p className="uk-text-meta">
                What happened to the tasks assigned each month. The dashed line
                counts tasks that went to members who had ignored their previous
                3 or more tasks.
            </p>
            <ChartCanvas config={outcomes!} />

            <h3>Participation</h3>
            <p className="uk-text-meta">
                How many different members were assigned tasks, and how many of
                them completed at least one, per month.
            </p>
            <ChartCanvas config={participation!} />
        </div>
    );
};
