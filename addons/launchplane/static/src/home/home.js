import { BusPlugin } from "@bus/services/bus_plugin";
import { Component, computed, onError, onMounted, onPatched, onWillDestroy, proxy, signal, t, useListener, usePlugin, useProps } from "@odoo/owl";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useSubEnv } from "@web/owl2/utils";
import { KanbanRecord } from "@web/views/kanban/kanban_record";
import { KanbanRenderer } from "@web/views/kanban/kanban_renderer";
import { kanbanView } from "@web/views/kanban/kanban_view";
import { getDefaultConfig, View } from "@web/views/view";

const MINUTE = 60_000;
const DASHBOARD_INTERVAL = 20_000;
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
    "Not live": { rank: 5, tone: "idle" },
    Paused: { rank: 5, tone: "idle" },
    Healthy: { rank: 6, tone: "healthy", text: "Up" },
    Checking: { rank: 7, text: "Checking…" },
};

let [elapsed, wall, steady] = [0, Date.now(), performance.now()];

// Counts the time a computer slept, and never runs backward when its clock is set.
function clock() {
    const [nowWall, nowSteady] = [Date.now(), performance.now()];
    elapsed += Math.max(nowWall - wall, nowSteady - steady);
    [wall, steady] = [nowWall, nowSteady];
    return elapsed;
}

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

class HomeCard extends KanbanRecord {
    // Redraws only when what this row says changes, not when another site answers.
    said = computed(() => JSON.stringify(this.props.record.model.home.sites().get(this.props.record.resId) || null));
    site = computed(() => JSON.parse(this.said()));

    get renderingContext() {
        window.lpDraws = (window.lpDraws || 0) + 1; // PROOF: counts redraws
        return { ...super.renderingContext, site: this.site() };
    }
}

// The site page's own form without its title and tabs, read only while the row is open.
class HomeSite extends Component {
    static template = "launchplane.HomeSite";
    static components = { View };
    rootRef = signal.ref();

    setup() {
        const { record } = useProps({ record: t.any() });
        useSubEnv({ config: getDefaultConfig(), siteChanged: () => record.model.home.refreshSoon() });
        this.form = {
            type: "form", resModel: record.resModel, resId: record.resId, display: { controlPanel: false },
            context: { form_view_ref: "launchplane.product_quick_look" },
        };
        this.state = proxy({ open: false, failed: false });
        onMounted(() => {
            const row = this.rootRef().closest("details");
            row.addEventListener("toggle", () => { Object.assign(this.state, { open: row.open, failed: false }); });
        });
        onError(() => { this.state.failed = true; });
    }
}
registry.category("view_widgets").add("launchplane_home_site", { component: HomeSite });

class Home extends KanbanRenderer {
    static template = "launchplane.HomeRenderer";
    static components = { ...KanbanRenderer.components, KanbanRecord: HomeCard };

    setup() {
        super.setup();
        this.props.list.model.home = window.lpHome = this; // PROOF: window.lpHome lets the probes reload the view
        this.refreshSoon = () => { this.lastAttempt = -Infinity; };
        this.sites = computed(() => new Map(this.rows.map((row) => [row.id, { ...row, place: this.place(row) }])));
        this.orm = useService("orm");
        this.action = useService("action");
        this.dialog = useService("dialog");
        this.ui = useService("ui");
        this.home = proxy({
            rows: [], at: 0, received: 0, now: 0, loading: true, failed: false,
            questions: null, oldestWake: "", watch: null, look: null, hosts: {}, canEndHolds: false,
        });
        this.reading = new Map();
        this.changes = new Map();
        this.refreshes = 0;
        useListener(document, "visibilitychange", () => {
            this.visibleSince = undefined;
            this.lookSaved = false;
            this.update();
        });
        this.linkedProduct = Number(new URLSearchParams(window.location.search).get("product"));
        onPatched(() => {
            if (this.linkedProduct && this.home.rows.length) {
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
            this.closeQuestion?.();
        });
        onMounted(() => this.refresh());
    }

    update() {
        if (document.hidden) {
            return;
        }
        this.checkLook();
        this.tick();
        const waited = clock() - this.lastAttempt;
        if (this.refreshing && clock() - this.refreshing.at >= DASHBOARD_INTERVAL) {
            this.missRefresh();
            this.refreshing = null;
        }
        if (!this.refreshing && waited >= DASHBOARD_INTERVAL) {
            void this.refresh();
            return;
        }
        if (!this.refreshing) {
            void this.pollWake();
        }
    }

    checkLook() {
        if (document.hidden || !this.lookAt || this.home.failed || this.recordingLook || this.lookSaved) {
            return;
        }
        const now = clock();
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
        this.home.now = clock();
    }

    async pollWake() {
        if (this.pollingWake || this.home.loading || this.home.failed || this.home.watch) {
            return;
        }
        this.pollingWake = true;
        const received = this.home.received;
        try {
            const wake = await this.orm.call("launchplane.product", "home_wake");
            if (received === this.home.received) {
                this.home.oldestWake = wake;
            }
        } catch {
            if (received === this.home.received) {
                this.home.oldestWake = null;
            }
        } finally {
            this.pollingWake = false;
        }
    }

    get oldestWake() {
        return this.home.oldestWake === null
            ? "Unknown"
            : this.home.oldestWake ? humanAge(this.age(this.home.oldestWake)) : "";
    }

    async refresh() {
        if (this.refreshing) {
            return;
        }
        const attempt = this.refreshing = { at: clock() };
        this.lastAttempt = attempt.at;
        try {
            const args = this.lookBaseline === undefined ? [] : [this.lookBaseline];
            const data = await this.orm.call("launchplane.product", "home_dashboard", args);
            if (this.refreshing !== attempt) {
                return;
            }
            this.lookBaseline ??= data.look?.at || false;
            this.lookAt = data.lookAt;
            this.home.look = data.look || null;
            this.noteChanges(data.rows);
            this.home.rows = data.rows;
            this.home.questions = data.questions;
            this.home.canEndHolds = data.canEndHolds;
            this.home.oldestWake = data.oldestWake || "";
            this.home.watch = data.watch || null;
            this.home.at = Date.parse(data.at);
            // Counted from the question, so a slow answer never makes a check look newer.
            this.home.received = attempt.at;
            this.home.failed = false;
            this.home.loading = false;
            this.tick();
            this.readHosts(data.hosts || []);
            const shown = new Set(this.props.list.records.map(({ resId }) => resId));
            if (data.rows.some(({ id }) => !shown.has(id))) {
                void this.props.list.model.load();
            }
        } catch {
            if (this.refreshing === attempt) {
                this.missRefresh();
            }
        } finally {
            if (this.refreshing === attempt) {
                this.refreshing = null;
            }
            this.checkLook();
        }
    }

    missRefresh() {
        this.home.failed = true;
        this.home.loading = false;
        this.visibleSince = undefined;
        this.tick();
    }

    noteChanges(rows) {
        this.refreshes++;
        const recorded = (row) => new Map([row.testing, row.production, row.preview, ...(row.previews || [])]
            .map((card) => [card?.lane, `${card?.label}/${card?.request?.id}`]));
        for (const known of this.home.rows) {
            const row = rows.find(({ id }) => id === known.id);
            const [before, now] = [recorded(known), recorded(row || {})];
            for (const lane of new Set([...before.keys(), ...now.keys()])) {
                if (before.get(lane) !== now.get(lane)) {
                    this.changes.set(`${known.id}/${lane}`, this.refreshes);
                }
            }
        }
    }

    readHosts(hosts) {
        this.attached = hosts;
        for (const id of Object.keys(this.home.hosts)) {
            if (!hosts.includes(Number(id))) {
                delete this.home.hosts[id];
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
        const [asked, at] = [this.refreshes, clock()];
        try {
            const { name, warning, read, rows } = await this.orm.silent.call("launchplane.product", "home_host", [id]);
            if (this.attached.includes(id)) {
                const good = read ? [] : (this.home.hosts[id]?.answers || []).filter((answer) => answer.read);
                this.home.hosts[id] = { name, warning, answers: [...good, { asked, at, read, rows }] };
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
        return Object.values(this.home.hosts).filter((host) => host.warning);
    }

    // A server's answer counts for a minute, unless the recorded state changed after it was asked for.
    // Answers are judged as of the last refresh, so Home's own silence never becomes a site's problem.
    fresher(id, saved, answers) {
        const counted = answers.filter(({ asked, card }) => card && asked >= (this.changes.get(`${id}/${card.lane}`) || 0));
        const good = counted.find(({ read }) => read);
        const recent = ({ at, card }) => this.home.received - at < MINUTE && !(card["observed"] && this.expired(card["observed"]));
        const fresh = good && recent(good);
        const card = (fresh ? good : counted.find(({ read }) => !read) || good)?.card;
        const checked = saved?.["observed"] && !(fresh && card["observed"]);
        return (card || saved) && { ...card, ...(checked || !card ? saved : {}), serving: good?.card.serving };
    }

    withReadings(saved) {
        const answers = Object.values(this.home.hosts)
            .flatMap((host) => host.answers)
            .map((answer) => ({ ...answer, part: answer.rows.find(({ id }) => id === saved.id) }))
            .filter(({ part }) => part)
            .sort((a, b) => b.asked - a.asked);
        const pick = (card, find) => this.fresher(saved.id, card, answers.map((answer) => ({ ...answer, card: find(answer.part) })));
        const known = saved.previews || [];
        const lanes = new Set([...known, ...answers.flatMap(({ part }) => part.previews)].map(({ lane }) => lane));
        const named = (lane) => (card) => card.lane === lane;
        return {
            ...saved,
            preview: pick(saved.preview, (part) => part.preview),
            previews: [...lanes].map((lane) => pick(known.find(named(lane)), (part) => part.previews.find(named(lane)))).filter(Boolean),
            testing: pick(saved.testing, (part) => part.testing),
            production: pick(saved.production, (part) => part.production),
        };
    }

    expired(value, limit = MINUTE) {
        return this.home.at - Date.parse(value) >= limit;
    }

    get lastRead() {
        return humanAge(this.home.now - this.home.received);
    }

    get sinceTitle() {
        if (this.home.watch) {
            return "Since 8:15 AM";
        }
        if (!this.home.look) {
            return "Updates since last look";
        }
        const date = new Date(this.home.look.at);
        const today = date.toDateString() === new Date().toDateString();
        const format = today ? { hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" };
        return `Since ${date.toLocaleString(undefined, format)}`;
    }

    age(value) {
        return this.home.at - Date.parse(value) + (this.home.now - this.home.received);
    }

    greenExpired(value, label) {
        return label === "Healthy" && !(value["observed"] && this.age(value["observed"]) < MINUTE);
    }

    cell(value, column) {
        const stale = value["observed"] && this.expired(value["observed"]);
        const label = stale ? "Unknown" : value.label;
        const chip = rank({ label }) <= 3;
        const serving = label === "Release failed" && value.serving ? `Still up on ${value.serving}` : value.serving;
        return {
            ...value,
            column,
            label,
            text: statuses[label]?.text || label,
            reason: stale ? `Checked ${humanAge(this.age(value["observed"]))}` : value.reason,
            tone: this.greenExpired(value, label) || (this.home.failed && statuses[label]) ? (chip ? "waiting" : "idle") : statuses[label]?.tone,
            chip,
            what: value.what ?? (column === "Preview" ? value.name : serving),
            age: value.age ?? (value.checked ? humanAge(this.age(value.checked)) : ""),
        };
    }

    backup(row) {
        if (row["backup_valid_until"] && this.expired(row["backup_valid_until"], 0)) {
            return { label: "Backup unread", reason: "Up. No backup report." };
        }
        const reason = row["backup_reason"] || (row.backup ? `Last backup ${row.backup}.` : "No backup.");
        return row["backup_status"] ? { label: row["backup_status"], reason: `Up. ${reason}` } : {};
    }

    get rows() {
        const questions = this.home.questions;
        return this.home.rows.map((saved) => {
            const { incidents = [], holds = {}, waits = {}, ...row } = this.withReadings(saved);
            const previews = (row.previews || []).map((lane) => this.cell(lane, "Preview"));
            const preview = previews.length ? worst(previews) : this.cell(row.preview, "Preview");
            const testing = this.cell(row.testing, "Testing");
            const live = row.production.label === "Healthy" ? { ...row.production, ...this.backup({ ...row, ...row.production }) } : row.production;
            const production = this.cell(live, LIVE);
            const lanes = [preview, testing, production];
            const state = worst(lanes);
            const openQuestions = questions?.by_product[row.id];
            const questionCount = row.questionCount ?? (questions?.total === null ? null : (openQuestions?.count ?? 0));
            return {
                ...row,
                incidents,
                waits: (waits.people || []).map((wait) => ({ ...wait, age: humanAge(this.age(wait.since)), heard: waits.heard })),
                about: [row.kind, row.client].filter(Boolean).join(" · "),
                holds: Object.entries(holds).map(([lane, text]) => ({ lane, text, place: lane === "testing" ? "Testing" : LIVE })),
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

    // Down first, then what waits for the person looking, then other trouble. Order, count and filter all use this.
    place({ production, lanes, questionCount, incidents, waits, state }) {
        if (production.label === "Down") {
            return 0;
        }
        const yours = questionCount || incidents.length || waits.length || lanes.some(({ request }) => request?.needs === "Needs you");
        return yours ? 1 : rank(state) <= 1 || rank(state) === 3 ? 2 : 3;
    }

    // Odoo gives each record a new key at every reload. The site's own number keeps an open row open.
    getGroupsOrRecords() {
        const records = new Map(this.props.list.records.map((record) => [record.resId, record]));
        const order = [...this.sites().values()].sort((a, b) => a.place - b.place).map(({ id }) => id).filter((id) => records.has(id));
        return (order.length ? order : [...records.keys()]).map((key) => ({ key, record: records.get(key) }));
    }

    get dashboard() {
        const rows = this.rows;
        const pinned = rows.filter((row) => rank(row.production) <= 1);
        const attention = rows.filter((row) => rank(row.state) <= 1 || rank(row.state) === 3 || row.questionCount > 0 || row.incidents.length || row.waits.length);
        attention.sort((a, b) => rank(a.state) - rank(b.state));
        const production = rows.map((row) => row.production);
        const checked = production.filter((cell) => cell.label && !["Not live", "Checking"].includes(cell.label));
        const count = (label, word) => {
            const found = checked.filter((cell) => cell.label === label).length;
            return found ? [`${found} ${word}`] : [];
        };
        const trouble = [...count("Down", "down"), ...count("Unknown", "unknown")].join(" · ");
        const state = checked.length ? worst(checked) : null;
        const watching = this.home.watch;
        const notLive = production.length - checked.length;
        const allHealthy = checked.length && production.every((cell) => ["Healthy", "Not live"].includes(cell.label));
        const productionValue = trouble || (allHealthy ? "All up" :
            state?.label === "Healthy" ? `${checked.length} up` : state?.text || "No check yet");
        const serving = checked.filter((cell) => !["Down", "Stuck"].includes(cell.label)).length;
        const look = this.home.look;
        const total = look ? `${look.releases} ${look.releases === 1 ? "update" : "updates"}` : null;
        const releases = watching?.releases || (look?.failed ? `${total} · ${look.failed} failed` : total);
        const awaiting = rows.filter((row) => row.testing.label === "Awaiting approval").length;
        return {
            desktop: [...pinned, ...rows.filter((row) => !pinned.includes(row))],
            attention,
            calm: rows.filter((row) => !attention.includes(row)),
            tiles: [
                { title: "Live sites", value: productionValue, tone: state?.tone },
                { title: this.sinceTitle, value: releases, className: "lp_home_release_count" },
                { title: "Awaiting approval", value: watching ? awaiting : null },
            ].filter((tile) => tile.value !== null),
            held: rows.filter((row) => row.holds.length).length,
            summaryLive: watching ? `${serving} of ${checked.length} up · ${notLive} not live` : "",
            summarySince: watching || look ? `${this.sinceTitle} · ${releases}` : "",
        };
    }

    showQuestions(product, question = null) {
        const { id, path, ...action } = this.home.questions.action;
        return this.action.doAction({
            ...action,
            domain: [...action.domain, ["product_id", "=", product]],
            ...(question === null ? {} : {
                views: action.views.filter(([, type]) => type === "form"),
                res_id: question,
            }),
        });
    }

    endHold(id, lane) {
        const [method, title, body, confirmLabel] = lane === "testing"
            ? ["action_end_testing_hold", "End hold?", "Agents can change the version on Testing again, and its data can be refreshed.", "End hold"]
            : ["action_resume", "Resume updates?", "New versions, going back and key changes can go ahead again.", "Resume"];
        this.closeQuestion = this.dialog.add(ConfirmationDialog, {
            title,
            body,
            confirmLabel,
            cancelLabel: "Cancel",
            confirm: async () => {
                await this.orm.call("launchplane.product", method, [[id]]);
                this.lastAttempt = -Infinity;
            },
            cancel: () => {},
        });
    }

    openSite(id) {
        return this.action.doAction("launchplane.action_products", { props: { resId: id }, viewType: "form" });
    }
}

registry.category("views").add("launchplane_home", { ...kanbanView, Renderer: Home, display: { controlPanel: false } });
