import { Component, onMounted, onWillDestroy, proxy, useEffect, useListener } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const MINUTE = 60_000;
const DASHBOARD_INTERVAL = 30_000;
const LOOK_DELAY = 10_000;
const statuses = {
    Down: { rank: 0, tone: "danger" },
    "Release failed": { rank: 1, tone: "warning" },
    Stuck: { rank: 1, tone: "warning" },
    "Backup overdue": { rank: 1, tone: "warning" },
    "Backup unread": { rank: 1, tone: "warning" },
    Deploying: { rank: 2, tone: "info" },
    Waiting: { rank: 3, tone: "waiting" },
    Scheduled: { rank: 2, tone: "info" },
    "Awaiting approval": { rank: 3, tone: "waiting" },
    "Staff testing": { rank: 4, tone: "waiting" },
    "Not live": { rank: 5, tone: "idle" },
    Paused: { rank: 5, tone: "idle" },
    Healthy: { rank: 6, tone: "healthy" },
};

function rank(cell) {
    return statuses[cell.label]?.rank ?? 7;
}

function worst(cells) {
    return cells.reduce((first, next) => rank(next) < rank(first) ? next : first);
}

function humanAge(ms) {
    const minutes = Math.max(0, Math.floor(ms / MINUTE));
    if (!minutes) {
        return "just now";
    }
    if (minutes < 60) {
        return `${minutes} min ago`;
    }
    const amount = minutes < 1440 ? Math.floor(minutes / 60) : Math.floor(minutes / 1440);
    const unit = minutes < 1440 ? "hour" : "day";
    return `${amount} ${unit}${amount === 1 ? "" : "s"} ago`;
}

class Home extends Component {
    static template = "launchplane.Home";

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.ui = useService("ui");
        this.state = proxy({
            rows: [], at: 0, received: 0, now: 0, loading: true, failed: false,
            open: null, questions: null, oldestWake: "", watch: null, look: null,
            certificateWarnings: [],
        });
        useListener(document, "visibilitychange", () => {
            this.visibleSince = undefined;
            this.lookSaved = false;
            this.update();
        });
        const linkedProduct = Number(new URLSearchParams(window.location.search).get("product"));
        useEffect(
            (ready) => {
                if (ready) {
                    document.getElementById(`lp_home_product_${linkedProduct}`)?.scrollIntoView({ block: "nearest" });
                }
            },
            () => [linkedProduct && !this.state.loading && this.state.open === linkedProduct],
        );
        const timer = window.setInterval(() => this.update(), 1000);
        onWillDestroy(() => window.clearInterval(timer));
        onMounted(async () => {
            await this.refresh();
            if (this.state.rows.some((row) => row.id === linkedProduct)) {
                this.state.open = linkedProduct;
            }
        });
    }

    update() {
        if (document.hidden) {
            return;
        }
        this.checkLook();
        if (!this.refreshing && performance.now() - this.lastAttempt >= DASHBOARD_INTERVAL) {
            void this.refresh();
            return;
        }
        this.tick();
        if (!this.refreshing) {
            void this.pollWake();
        }
    }

    checkLook() {
        if (document.hidden || !this.lookAt || this.state.failed || this.recordingLook || this.lookSaved) {
            return;
        }
        const now = performance.now();
        this.visibleSince ??= now;
        if (now - this.visibleSince >= LOOK_DELAY) {
            this.recordingLook = true;
            this.lookSaved = true;
            void this.orm.call("launchplane.product", "home_seen", [this.lookAt])
                .catch(() => {
                    this.lookSaved = false;
                    this.visibleSince = undefined;
                })
                .finally(() => {
                    this.recordingLook = false;
                });
        }
    }

    tick() {
        this.state.now = performance.now();
    }

    async pollWake() {
        if (this.pollingWake || this.state.loading || this.state.failed || this.state.watch) {
            return;
        }
        this.pollingWake = true;
        const received = this.state.received;
        try {
            const wake = await this.orm.call("launchplane.product", "home_wake");
            if (received === this.state.received) {
                this.state.oldestWake = wake;
            }
        } catch {
            if (received === this.state.received) {
                this.state.oldestWake = null;
            }
        } finally {
            this.pollingWake = false;
        }
    }

    get oldestWake() {
        return this.state.oldestWake === null
            ? "Status unavailable"
            : this.state.oldestWake ? humanAge(this.age(this.state.oldestWake)) : "";
    }

    async refresh() {
        if (this.refreshing) {
            return;
        }
        this.refreshing = true;
        this.lastAttempt = performance.now();
        try {
            const args = this.lookBaseline === undefined ? [] : [this.lookBaseline];
            const data = await this.orm.call("launchplane.product", "home_dashboard", args);
            this.lookBaseline ??= data.look?.at || false;
            this.lookAt = data.lookAt;
            this.state.look = data.look || null;
            this.state.rows = data.rows;
            this.state.questions = data.questions;
            this.state.certificateWarnings = data.certificateWarnings || [];
            this.state.oldestWake = data.oldestWake || "";
            this.state.watch = data.watch || null;
            this.state.at = Date.parse(data.at);
            this.state.received = performance.now();
            this.state.failed = false;
            this.tick();
        } catch {
            this.state.failed = true;
            this.visibleSince = undefined;
        } finally {
            this.state.loading = false;
            this.refreshing = false;
            this.checkLook();
        }
    }

    get sinceTitle() {
        if (this.state.watch) {
            return "Since 8:15 AM";
        }
        if (!this.state.look) {
            return "Releases since last look";
        }
        const date = new Date(this.state.look.at);
        const today = date.toDateString() === new Date().toDateString();
        const format = today ? { hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" };
        return `Since ${date.toLocaleString(undefined, format)}`;
    }

    age(value) {
        return this.state.at - Date.parse(value) + (this.state.now - this.state.received);
    }

    cell(value, column) {
        const stale = value.observed && this.age(value.observed) >= MINUTE;
        const label = stale ? "Stuck" : value.label;
        const serving = label === "Release failed" && value.serving ? `${value.serving} still live` : value.serving;
        return {
            ...value,
            column,
            label,
            reason: stale ? `Check ${humanAge(this.age(value.observed))}` : value.reason,
            tone: statuses[label]?.tone,
            chip: rank({ label }) <= 4,
            what: value.what ?? (column === "Preview" ? value.name : serving),
            age: value.age ?? (value.checked ? humanAge(this.age(value.checked)) : ""),
        };
    }

    get rows() {
        const questions = this.state.questions;
        return this.state.rows.map(({ incidents = [], ...row }) => {
            const previews = (row.previews || []).map((lane) => this.cell(lane, "Preview"));
            const preview = previews.length ? worst(previews) : this.cell(row.preview, "Preview");
            const testing = this.cell(row.testing, "Testing");
            const backupExpired = row.backup_valid_until && this.age(row.backup_valid_until) >= 0;
            const backupStatus = backupExpired ? "Backup unread" : row.backup_status;
            const production = this.cell(
                row.production.label === "Healthy" && backupStatus
                    ? { ...row.production, label: backupStatus }
                    : row.production,
                "Production"
            );
            const lanes = [preview, testing, production];
            const state = worst(lanes);
            const openQuestions = questions?.by_product[row.id];
            const questionCount = row.questionCount ?? (questions?.total === null ? null : (openQuestions?.count ?? 0));
            return {
                ...row,
                incidents,
                previews,
                testing,
                production,
                lanes,
                state,
                questionCount,
                questionTone: state.tone === "danger" ? "danger" : state.tone === "warning" ? "warning" : "waiting",
                firstQuestion: openQuestions?.first,
                backup_reason: backupExpired ? "Host status expired." : row.backup_reason,
                backup_status: backupStatus,
                backup: backupExpired ? "" : row.backup,
            };
        });
    }

    get dashboard() {
        const rows = this.rows;
        const pinned = rows.filter((row) => rank(row.production) <= 1);
        const attention = rows.filter((row) => rank(row.state) <= 1 || rank(row.state) === 3 || row.questionCount > 0 || row.incidents.length);
        attention.sort((a, b) => rank(a.state) - rank(b.state));
        const production = rows.map((row) => row.production);
        const checked = production.filter((cell) => cell.label && cell.label !== "Not live");
        const down = checked.filter((cell) => cell.label === "Down").length;
        const state = checked.length ? worst(checked) : null;
        const unavailable = "Unavailable";
        const watching = this.state.watch;
        const serving = checked.filter((cell) => !["Down", "Stuck"].includes(cell.label)).length;
        const notLive = production.length - checked.length;
        const allHealthy = checked.length && production.every((cell) => ["Healthy", "Not live"].includes(cell.label));
        const productionValue = down ? `${down} Down` : allHealthy ? "All healthy" :
            state?.label === "Healthy" ? `${checked.length} Healthy` : state?.label || "No production check yet";
        const liveValue = watching ? `${serving} of ${checked.length}` : unavailable;
        const look = this.state.look;
        const total = look ? `${look.releases} ${look.releases === 1 ? "release" : "releases"}` : unavailable;
        const releases = watching?.releases || (look?.failed ? `${total} · ${look.failed} failed` : total);
        const awaiting = rows.filter((row) => row.testing.label === "Awaiting approval").length;
        return {
            desktop: [...pinned, ...rows.filter((row) => !pinned.includes(row))],
            attention,
            calm: rows.filter((row) => !attention.includes(row)),
            tiles: [
                { title: "Production", value: productionValue, tone: state?.tone },
                { title: "Live and serving", value: liveValue },
                { title: this.sinceTitle, value: releases, className: "lp_home_release_count" },
                { title: "Awaiting approval", value: watching ? awaiting : unavailable },
            ],
            summaryLive: watching ? `${liveValue} live and serving · ${notLive} not live` : "",
            summarySince: watching || look ? `${this.sinceTitle} · ${releases}` : "",
        };
    }

    toggle(id) {
        this.state.open = this.state.open === id ? null : id;
    }

    showQuestions(product, question = null) {
        const { id, path, ...action } = this.state.questions.action;
        return this.action.doAction({
            ...action,
            domain: [...action.domain, ["product_id", "=", product]],
            ...(question === null ? {} : {
                views: action.views.filter(([, type]) => type === "form"),
                res_id: question,
            }),
        });
    }

    showRecords(model, product, id = null) {
        const lane = model === "launchplane.lane";
        this.action.doAction({
            type: "ir.actions.act_window",
            name: lane ? "Lanes" : "Production history",
            res_model: model,
            views: id ? [[false, "form"]] : [[false, "list"], [false, "form"]],
            res_id: id,
            domain: lane ? [["product_id", "=", product]] : [
                ["product_id", "=", product], ["lane", "=", "production"], ["work", "=", "moving"],
            ],
        });
    }
}

registry.category("actions").add("launchplane.home", Home);
