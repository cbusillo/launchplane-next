import { Component, onMounted, onWillDestroy, proxy, useListener } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const MINUTE = 60_000;
const tones = {
    Down: "danger",
    Stuck: "warning",
    "Release failed": "warning",
    "Backup overdue": "warning",
    "Backup unread": "warning",
    Deploying: "info",
    "Awaiting approval": "muted",
    "Staff testing": "muted",
    "Not live": "muted",
    Paused: "muted",
    Healthy: "healthy",
    "": "",
};
const order = Object.keys(tones);

function rank(cell) {
    return order.indexOf(cell.label);
}

function worst(cells) {
    return cells.reduce((first, next) => rank(next) < rank(first) ? next : first);
}

function needsAttention(cell) {
    return rank(cell) < order.indexOf("Staff testing");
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
            open: {}, questions: null, oldestWake: "",
        });
        useListener(document, "visibilitychange", () => this.tick());
        const timer = window.setInterval(() => {
            this.tick();
            void this.pollWake();
        }, 1000);
        onWillDestroy(() => window.clearInterval(timer));
        onMounted(() => this.refresh());
    }

    tick() {
        this.state.now = performance.now();
    }

    async pollWake() {
        if (this.pollingWake || this.state.loading || this.state.failed) {
            return;
        }
        this.pollingWake = true;
        const received = this.state.received;
        try {
            const wake = await this.orm.call("launchplane.product", "home_wake");
            if (!this.state.loading && received === this.state.received) {
                this.state.oldestWake = wake;
            }
        } catch {
            if (!this.state.loading && received === this.state.received) {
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
        this.state.loading = true;
        this.state.failed = false;
        try {
            const data = await this.orm.call("launchplane.product", "home_dashboard");
            this.state.rows = data.rows;
            this.state.questions = data.questions;
            this.state.oldestWake = data.oldestWake || "";
            this.state.at = Date.parse(data.at);
            this.state.received = performance.now();
            this.tick();
        } catch {
            this.state.rows = [];
            this.state.questions = null;
            this.state.failed = true;
        } finally {
            this.state.loading = false;
        }
    }

    age(value) {
        return this.state.at - Date.parse(value) + (this.state.now - this.state.received);
    }

    cell(value) {
        const age = value.observed ? this.age(value.observed) : 0;
        const label = value.observed && age >= MINUTE ? "Stuck" : value.label;
        return {
            ...value,
            label,
            reason: label === "Stuck" && age >= MINUTE ? `Check ${humanAge(age)}` : value.reason,
            tone: tones[label],
            age: value.checked ? humanAge(this.age(value.checked)) : "",
        };
    }

    get rows() {
        const questions = this.state.questions;
        return this.state.rows.map((row) => {
            const previews = row.previews.map((lane) => this.cell(lane));
            const testing = this.cell(row.testing);
            const production = this.cell(row.production);
            const preview = previews.length ? worst(previews) : this.cell(row.preview);
            const state = worst([preview, testing, production]);
            const openQuestions = questions?.by_product[row.id];
            const questionCount = questions?.total === null ? null : (openQuestions?.count ?? 0);
            const backupExpired = row.backup_valid_until && this.age(row.backup_valid_until) >= 0;
            return {
                ...row,
                previews,
                preview,
                testing,
                production,
                state,
                questionCount,
                firstQuestion: openQuestions?.first,
                backup_reason: backupExpired ? "Host status expired." : row.backup_reason,
                backup_status: backupExpired ? "Backup unread" : row.backup_status,
                backup: backupExpired ? "" : row.backup,
            };
        });
    }

    get tiles() {
        const production = this.rows.map((row) => row.production);
        const state = production.length ? worst(production) : { label: "" };
        const count = production.filter((cell) => cell.label === state.label).length;
        return [
            { title: "Production state", value: state.label ? `${count} ${state.label}` : "No production check yet", tone: state.tone },
            { title: "Live and healthy", value: "Live status unavailable" },
            { title: "Releases since last look", value: "No last-view record" },
            { title: "Releases awaiting approval", value: "Approval count unavailable" },
        ];
    }

    get groups() {
        const rows = this.rows;
        if (!this.ui.isSmall && !this.state.questions) {
            return [{ name: "", rows }];
        }
        const attention = rows.filter((row) => needsAttention(row.state));
        attention.sort((a, b) => rank(a.state) - rank(b.state));
        const waiting = rows.filter((row) => !needsAttention(row.state) && row.questionCount !== 0);
        const calm = rows.filter((row) => !needsAttention(row.state) && row.questionCount === 0);
        const needsLook = [...attention, ...waiting];
        return this.ui.isSmall
            ? [{ name: "", rows: needsLook }, { name: "Calm", rows: calm }]
            : [{ name: "", rows: [...needsLook, ...calm] }];
    }

    showQuestions(product = null, question = null) {
        const action = { ...this.state.questions.action };
        if (product !== null) {
            delete action.id;
            delete action.path;
            action.domain = [...action.domain, ["product_id", "=", product]];
        }
        if (question !== null) {
            action.views = action.views.filter(([, type]) => type === "form");
            action.res_id = question;
        }
        return this.action.doAction(action);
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
