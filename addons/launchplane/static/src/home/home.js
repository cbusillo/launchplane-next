import { BusPlugin } from "@bus/services/bus_plugin";
import { Component, onMounted, onPatched, onWillDestroy, proxy, useListener, usePlugin } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const MINUTE = 60_000;
const DASHBOARD_INTERVAL = 30_000;
const LOOK_DELAY = 10_000;
const LIVE = "Live site";
const statuses = {
    Down: { rank: 0, tone: "danger" },
    "Release failed": { rank: 1, tone: "warning", text: "Update failed" },
    "Check problem": { rank: 1, tone: "warning" },
    Stuck: { rank: 1, tone: "warning" },
    "Backup overdue": { rank: 1, tone: "warning", text: "Backup problem" },
    "Backup unread": { rank: 3, tone: "waiting", text: "Backup unknown" },
    Unknown: { rank: 3, tone: "waiting" },
    Deploying: { rank: 2, tone: "info", text: "Updating" },
    Waiting: { rank: 3, tone: "waiting" },
    Scheduled: { rank: 2, tone: "info" },
    "Awaiting approval": { rank: 3, tone: "waiting" },
    "Staff testing": { rank: 4, tone: "waiting" },
    "Not live": { rank: 5, tone: "idle" },
    Paused: { rank: 5, tone: "idle" },
    Healthy: { rank: 6, tone: "healthy", text: "Up" },
    Checking: { rank: 7, text: "Checking…" },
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
            questions: null, oldestWake: "", watch: null, look: null, hosts: {},
        });
        this.reading = new Map();
        useListener(document, "visibilitychange", () => {
            this.visibleSince = undefined;
            this.lookSaved = false;
            this.update();
        });
        this.linkedProduct = Number(new URLSearchParams(window.location.search).get("product"));
        onPatched(() => {
            if (this.linkedProduct && this.state.rows.length) {
                document.getElementById(`lp_home_product_${this.linkedProduct}`)?.scrollIntoView({ block: "nearest" });
                this.linkedProduct = 0;
            }
        });
        const timer = window.setInterval(() => this.update(), 1000);
        // The next tick refreshes, so a burst of progress costs one read.
        const unsubscribe = usePlugin(BusPlugin).subscribe("launchplane.progress", () => { this.lastAttempt = -Infinity; });
        onWillDestroy(() => {
            window.clearInterval(timer);
            unsubscribe();
        });
        onMounted(() => this.refresh());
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
            this.state.oldestWake = data.oldestWake || "";
            this.state.watch = data.watch || null;
            this.state.at = Date.parse(data.at);
            this.state.received = performance.now();
            this.state.failed = false;
            this.tick();
            this.readHosts(data.hosts || []);
        } catch {
            this.state.failed = true;
            this.visibleSince = undefined;
        } finally {
            this.state.loading = false;
            this.refreshing = false;
            this.checkLook();
        }
    }

    readHosts(hosts) {
        this.attached = hosts;
        for (const id of Object.keys(this.state.hosts)) {
            if (!hosts.includes(Number(id))) {
                delete this.state.hosts[id];
            }
        }
        hosts.forEach((id) => void this.readHost(id));
    }

    async readHost(id) {
        if (this.reading.has(id)) {
            this.reading.set(id, true);
            return;
        }
        this.reading.set(id, false);
        const asked = this.state.rows;
        try {
            const answer = await this.orm.silent.call("launchplane.product", "home_host", [id]);
            const known = this.state.hosts[id];
            if (this.attached.includes(id)) {
                this.state.hosts[id] = known?.read && !answer.read
                    ? { ...known, warning: answer.warning } : { ...answer, asked };
            }
        } catch {
            // The last answer stays on screen and ages until this host answers again.
        } finally {
            const again = this.reading.get(id);
            this.reading.delete(id);
            if (again && this.attached.includes(id)) {
                void this.readHost(id);
            }
        }
    }

    get warnings() {
        return Object.values(this.state.hosts).filter((host) => host.warning);
    }

    // An answer counts only while the recorded state is the one its server was asked about.
    fresher(saved, read, asked) {
        if (!saved || !read) {
            return read || saved;
        }
        if (asked && (asked.label !== saved.label || asked.request?.id !== saved.request?.id)) {
            return saved;
        }
        const known = saved.label && saved.label !== "Checking";
        const aged = read["observed"] ? known && this.age(read["observed"]) >= MINUTE : saved["observed"];
        return aged ? { ...saved, serving: read.serving } : read;
    }

    withReadings(saved) {
        const row = { ...saved };
        for (const host of Object.values(this.state.hosts)) {
            const read = host.rows.find(({ id }) => id === row.id);
            if (!read) {
                continue;
            }
            const asked = host.asked.find(({ id }) => id === row.id);
            const previews = new Map((row.previews || []).map((card) => [card.lane, card]));
            for (const card of read.previews) {
                const before = asked?.previews.find(({ lane }) => lane === card.lane);
                previews.set(card.lane, this.fresher(previews.get(card.lane), card, before));
            }
            Object.assign(row, read, {
                previews: [...previews.values()],
                testing: this.fresher(row.testing, read.testing, asked?.testing),
                production: this.fresher(row.production, read.production, asked?.production),
            });
        }
        return row;
    }

    get sinceTitle() {
        if (this.state.watch) {
            return "Since 8:15 AM";
        }
        if (!this.state.look) {
            return "Updates since last look";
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
        const stale = value["observed"] && this.age(value["observed"]) >= MINUTE;
        const label = stale ? "Unknown" : value.label;
        const serving = label === "Release failed" && value.serving ? `Site is still up on ${value.serving}` : value.serving;
        return {
            ...value,
            column,
            label,
            text: statuses[label]?.text || label,
            reason: stale ? `Check ${humanAge(this.age(value["observed"]))}` : value.reason,
            tone: statuses[label]?.tone,
            chip: rank({ label }) <= 4,
            what: value.what ?? (column === "Preview" ? value.name : serving),
            age: value.age ?? (value.checked ? humanAge(this.age(value.checked)) : ""),
        };
    }

    backup(row) {
        if (row["backup_valid_until"] && this.age(row["backup_valid_until"]) >= 0) {
            return { label: "Backup unread", reason: "Site is up. The server has no current backup report." };
        }
        const reason = row["backup_reason"] || (row.backup ? `Last backup ${row.backup}.` : "No backup is recorded.");
        return row["backup_status"] ? { label: row["backup_status"], reason: `Site is up. ${reason}` } : {};
    }

    get rows() {
        const questions = this.state.questions;
        return this.state.rows.map((saved) => {
            const { incidents = [], ...row } = this.withReadings(saved);
            const previews = (row.previews || []).map((lane) => this.cell(lane, "Preview"));
            const preview = previews.length ? worst(previews) : this.cell(row.preview, "Preview");
            const testing = this.cell(row.testing, "Practice copy");
            const live = row.production.label === "Healthy" ? { ...row.production, ...this.backup(row) } : row.production;
            const production = this.cell(live, LIVE);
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
            };
        });
    }

    get dashboard() {
        const rows = this.rows;
        const pinned = rows.filter((row) => rank(row.production) <= 1);
        const attention = rows.filter((row) => rank(row.state) <= 1 || rank(row.state) === 3 || row.questionCount > 0 || row.incidents.length);
        attention.sort((a, b) => rank(a.state) - rank(b.state));
        const production = rows.map((row) => row.production);
        const checked = production.filter((cell) => cell.label && !["Not live", "Checking"].includes(cell.label));
        const count = (label, word) => {
            const found = checked.filter((cell) => cell.label === label).length;
            return found ? [`${found} ${word}`] : [];
        };
        const trouble = [...count("Down", "down"), ...count("Unknown", "unknown")].join(" · ");
        const state = checked.length ? worst(checked) : null;
        const watching = this.state.watch;
        const live = watching ? checked : rows.filter((row) => !row.stage).map((row) => row.production);
        const counted = watching || live.every((cell) => cell["observed"] && ["Healthy", "Down"].includes(cell.label));
        const serving = live.filter((cell) => watching ? !["Down", "Stuck"].includes(cell.label) : cell.label === "Healthy").length;
        const notLive = production.length - checked.length;
        const allHealthy = checked.length && production.every((cell) => ["Healthy", "Not live"].includes(cell.label));
        const productionValue = trouble || (allHealthy ? "All up" :
            state?.label === "Healthy" ? `${checked.length} up` : state?.text || "No check yet");
        const liveValue = counted && live.length ? `${serving} of ${live.length}` : null;
        const look = this.state.look;
        const total = look ? `${look.releases} ${look.releases === 1 ? "update" : "updates"}` : null;
        const releases = watching?.releases || (look?.failed ? `${total} · ${look.failed} failed` : total);
        const awaiting = rows.filter((row) => row.testing.label === "Awaiting approval").length;
        return {
            desktop: [...pinned, ...rows.filter((row) => !pinned.includes(row))],
            attention,
            calm: rows.filter((row) => !attention.includes(row)),
            tiles: [
                { title: "Live sites", value: productionValue, tone: state?.tone },
                { title: "Up now", value: liveValue },
                { title: this.sinceTitle, value: releases, className: "lp_home_release_count" },
                { title: "Awaiting approval", value: watching ? awaiting : null },
            ].filter((tile) => tile.value !== null),
            summaryLive: watching ? `${liveValue} up · ${notLive} not live` : "",
            summarySince: watching || look ? `${this.sinceTitle} · ${releases}` : "",
        };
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

    openSite(id) {
        return this.action.doAction("launchplane.action_products", { props: { resId: id }, viewType: "form" });
    }
}

registry.category("actions").add("launchplane.home", Home);
