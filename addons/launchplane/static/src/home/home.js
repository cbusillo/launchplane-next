import { BusPlugin } from "@bus/services/bus_plugin";
import { Component, onError, onMounted, onPatched, onWillDestroy, proxy, t, useListener, usePlugin, useProps } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useSubEnv } from "@web/owl2/utils";
import { getDefaultConfig, View } from "@web/views/view";

const MINUTE = 60_000;
const DASHBOARD_INTERVAL = 30_000;
const LOOK_DELAY = 10_000;
const LIVE = "Live site";
const OPEN_ROWS = "launchplane.home.open";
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

class QuickLook extends Component {
    static template = "launchplane.QuickLook";
    static components = { View };
    props = useProps({ id: t.number(), view: t.number(), open: t.boolean(), onChanged: t.function() });

    setup() {
        // The form names its page after its record. Its own config keeps that off Home's title.
        useSubEnv({ config: getDefaultConfig(), siteChanged: this.props.onChanged });
        this.form = {
            type: "form",
            resModel: "launchplane.product",
            resId: this.props.id,
            viewId: this.props.view,
            display: { controlPanel: false },
        };
        // Home would wait for a form it draws itself, and stop with it if the read fails.
        this.state = proxy({ mounted: false, failed: false });
        onMounted(() => { this.state.mounted = true; });
        onError(() => { this.state.failed = true; });
        let open = this.props.open;
        onPatched(() => {
            if (open !== this.props.open) {
                open = this.props.open;
                this.env.bus.trigger("LAUNCHPLANE:SITE-SHOWN", this.props.id);
            }
        });
    }
}

class Home extends Component {
    static template = "launchplane.Home";
    static components = { QuickLook };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.dialog = useService("dialog");
        this.ui = useService("ui");
        this.state = proxy({
            rows: [], at: 0, received: 0, now: 0, loading: true, failed: false,
            questions: null, oldestWake: "", watch: null, look: null, hosts: {}, canEndHolds: false,
            quickLook: 0, open: JSON.parse(browser.sessionStorage.getItem(OPEN_ROWS) || "[]"),
        });
        // The next tick refreshes, so a burst of progress costs one read.
        this.refreshSoon = () => { this.lastAttempt = -Infinity; };
        this.reading = new Map();
        this.changes = new Map();
        this.refreshes = 0;
        useListener(document, "visibilitychange", () => {
            this.visibleSince = undefined;
            this.lookSaved = false;
            this.update();
        });
        this.linkedProduct = Number(new URLSearchParams(window.location.search).get("product"));
        if (this.linkedProduct && !this.state.open.includes(this.linkedProduct)) {
            this.setOpen([...this.state.open, this.linkedProduct]);
        }
        onPatched(() => {
            if (this.linkedProduct && this.state.rows.length) {
                document.getElementById(`lp_home_product_${this.linkedProduct}`)?.scrollIntoView({ block: "nearest" });
                this.linkedProduct = 0;
            }
        });
        const timer = window.setInterval(() => this.update(), 1000);
        const unsubscribe = usePlugin(BusPlugin).subscribe("launchplane.progress", this.refreshSoon);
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
        const waited = performance.now() - this.lastAttempt;
        if (this.refreshing && performance.now() - this.refreshing.at >= DASHBOARD_INTERVAL) {
            this.missRefresh();
            this.refreshing = null;
        }
        if (!this.refreshing && waited >= DASHBOARD_INTERVAL) {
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
            ? "Unknown"
            : this.state.oldestWake ? humanAge(this.age(this.state.oldestWake)) : "";
    }

    async refresh() {
        if (this.refreshing) {
            return;
        }
        const attempt = this.refreshing = { at: performance.now() };
        this.lastAttempt = attempt.at;
        try {
            const args = this.lookBaseline === undefined ? [] : [this.lookBaseline];
            const data = await this.orm.call("launchplane.product", "home_dashboard", args);
            if (this.refreshing !== attempt) {
                return;
            }
            this.lookBaseline ??= data.look?.at || false;
            this.lookAt = data.lookAt;
            this.state.look = data.look || null;
            this.noteChanges(data.rows);
            this.state.rows = data.rows;
            this.state.questions = data.questions;
            this.state.canEndHolds = data.canEndHolds;
            this.state.quickLook = data.quickLook || 0;
            this.state.oldestWake = data.oldestWake || "";
            this.state.watch = data.watch || null;
            this.state.at = Date.parse(data.at);
            this.state.received = performance.now();
            this.state.failed = false;
            this.state.loading = false;
            this.tick();
            this.readHosts(data.hosts || []);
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
        this.state.failed = true;
        this.state.loading = false;
        this.visibleSince = undefined;
        this.tick();
    }

    noteChanges(rows) {
        this.refreshes++;
        const recorded = (row) => new Map([row.testing, row.production, row.preview, ...(row.previews || [])]
            .map((card) => [card?.lane, `${card?.label}/${card?.request?.id}`]));
        for (const known of this.state.rows) {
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
        const [asked, at] = [this.refreshes, performance.now()];
        try {
            const { name, warning, read, rows } = await this.orm.silent.call("launchplane.product", "home_host", [id]);
            if (this.attached.includes(id)) {
                const good = read ? [] : (this.state.hosts[id]?.answers || []).filter((answer) => answer.read);
                this.state.hosts[id] = { name, warning, answers: [...good, { asked, at, read, rows }] };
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

    // A server's answer counts for a minute, unless the recorded state changed after it was asked for.
    // Answers are judged as of the last refresh, so Home's own silence never becomes a site's problem.
    fresher(id, saved, answers) {
        const counted = answers.filter(({ asked, card }) => card && asked >= (this.changes.get(`${id}/${card.lane}`) || 0));
        const good = counted.find(({ read }) => read);
        const recent = ({ at, card }) => this.state.received - at < MINUTE && !(card["observed"] && this.expired(card["observed"]));
        const fresh = good && recent(good);
        const card = (fresh ? good : counted.find(({ read }) => !read) || good)?.card;
        const checked = saved?.["observed"] && !(fresh && card["observed"]);
        return (card || saved) && { ...card, ...(checked || !card ? saved : {}), serving: good?.card.serving };
    }

    withReadings(saved) {
        const answers = Object.values(this.state.hosts)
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
        return this.state.at - Date.parse(value) >= limit;
    }

    get lastRead() {
        return humanAge(this.state.now - this.state.received);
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
            tone: this.state.failed && statuses[label] ? (chip ? "waiting" : "idle") : statuses[label]?.tone,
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
        const questions = this.state.questions;
        return this.state.rows.map((saved) => {
            const { incidents = [], holds = {}, ...row } = this.withReadings(saved);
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
        const notLive = production.length - checked.length;
        const allHealthy = checked.length && production.every((cell) => ["Healthy", "Not live"].includes(cell.label));
        const productionValue = trouble || (allHealthy ? "All up" :
            state?.label === "Healthy" ? `${checked.length} up` : state?.text || "No check yet");
        const serving = checked.filter((cell) => !["Down", "Stuck"].includes(cell.label)).length;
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
                { title: this.sinceTitle, value: releases, className: "lp_home_release_count" },
                { title: "Awaiting approval", value: watching ? awaiting : null },
            ].filter((tile) => tile.value !== null),
            held: rows.filter((row) => row.holds.length).length,
            summaryLive: watching ? `${serving} of ${checked.length} up · ${notLive} not live` : "",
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
                this.refreshSoon();
            },
            cancel: () => {},
        });
    }

    isOpen(id) {
        return Boolean(this.state.quickLook) && this.state.open.includes(id);
    }

    // An open row's form says which work is stuck on Testing or the live site.
    problems(row, open) {
        const found = row.lanes.filter((cell) => cell.request);
        return open && found.length === 1 && found[0].label === "Stuck" && found[0].column !== "Preview" ? [] : found;
    }

    toggle(id) {
        if (this.state.quickLook) {
            this.setOpen(this.isOpen(id) ? this.state.open.filter((open) => open !== id) : [...this.state.open, id]);
        }
    }

    // Kept for this tab, so the browser's Back button finds the same rows open.
    setOpen(ids) {
        this.state.open = ids;
        browser.sessionStorage.setItem(OPEN_ROWS, JSON.stringify(ids));
    }

    openSite(event, id) {
        if (event.ctrlKey || event.metaKey || event.shiftKey) {
            return;
        }
        event.preventDefault();
        return this.action.doAction("launchplane.action_products", { props: { resId: id }, viewType: "form" });
    }
}

registry.category("actions").add("launchplane.home", Home);
