import { BusPlugin } from "@bus/services/bus_plugin";
import { Component, computed, onError, onMounted, onPatched, onWillDestroy, proxy, t, useListener, usePlugin, useProps, xml } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useSubEnv } from "@web/owl2/utils";
import { KanbanRecord } from "@web/views/kanban/kanban_record";
import { KanbanRenderer } from "@web/views/kanban/kanban_renderer";
import { kanbanView } from "@web/views/kanban/kanban_view";
import { getDefaultConfig, View } from "@web/views/view";

const MINUTE = 60_000;
const READ_EVERY = 20_000;
const LIVE = "Live site";
const statuses = {
    Down: { rank: 0, tone: "danger" },
    "Release failed": { rank: 1, tone: "warning", text: "Update failed" },
    "Check problem": { rank: 1, tone: "warning" },
    Stuck: { rank: 1, tone: "warning" },
    "Backup overdue": { rank: 1, tone: "warning", text: "Backup problem" },
    "Backup unread": { rank: 3, tone: "secondary", text: "Backup unknown" },
    Unknown: { rank: 3, tone: "secondary" },
    Deploying: { rank: 2, tone: "info", text: "Updating" },
    Waiting: { rank: 3, tone: "secondary" },
    Scheduled: { rank: 2, tone: "info" },
    "Awaiting approval": { rank: 3, tone: "secondary" },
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
    // Fresh is what everything should be, so it says nothing.
    if (!minutes) {
        return "";
    }
    if (minutes < 60) {
        return `${minutes} min ago`;
    }
    const amount = minutes < 1440 ? Math.floor(minutes / 60) : Math.floor(minutes / 1440);
    const unit = minutes < 1440 ? "hour" : "day";
    return `${amount} ${unit}${amount === 1 ? "" : "s"} ago`;
}

function timeOrDate(value) {
    const date = new Date(value);
    const isToday = date.toDateString() === new Date().toDateString();
    return date.toLocaleString(undefined, isToday ? { hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric" });
}

// Rows stay open when someone comes back to Home.
const opened = proxy(new Set());
let [elapsed, wall, steady] = [0, Date.now(), performance.now()];

// Counts the time a computer slept, and never runs backward when its clock is set.
function clock() {
    const [nowWall, nowSteady] = [Date.now(), performance.now()];
    elapsed += Math.max(nowWall - wall, nowSteady - steady);
    [wall, steady] = [nowWall, nowSteady];
    return elapsed;
}

class HomeCard extends KanbanRecord {
    // Redraws only when what this row says changes, not when another site answers.
    said = computed(() => JSON.stringify(this.props.record.model.home.sites().get(this.props.record.resId) || null));
    site = computed(() => JSON.parse(this.said()));

    setup() {
        super.setup();
        onMounted(() => {
            const card = this.rootRef();
            card.addEventListener("toggle", ({ target }) => opened[target.open ? "add" : "delete"](this.props.record.resId), true);
            // Odoo's list takes the space bar to select a card. Here it opens a row or presses a button.
            card.addEventListener("keydown", (ev) => { if (ev.key === " ") { ev.stopPropagation(); } });
        });
    }

    onTouchStart() {}

    get renderingContext() {
        return { ...super.renderingContext, site: this.site() };
    }
}

// What needs doing on one site, the worst first. That one leads the box, the rest go under it.
class HomeFacts extends Component {
    static template = "launchplane.HomeFacts";
    props = useProps({ part: t.string().optional("lead"), record: t.any() });

    get facts() {
        const site = this.env.homeSite();
        if (this.props.part === "week") {
            return site?.week ? [{ text: site.week.label }] : [];
        }
        if (this.props.part === "previews") {
            return (site?.previews || []).map(({ href, name, data_age: age }) =>
                href ? { href, link: name, outside: true, details: age && `${href}/details` } : { text: name });
        }
        // The form's own release box and hold lines already tell about these.
        const { data } = this.props.record;
        const told = (fact) => (data["site_release"] && fact.request === data["site_release_request"]) || (fact.hold && "site_hold" in data);
        const facts = (site?.facts || []).filter((fact) => !told(fact));
        // While an update can still be stopped, that leads the box.
        const lead = data["site_stop"] ? 0 : 1;
        return this.props.part === "rest" ? facts.slice(lead) : facts.slice(0, lead);
    }

    openQuestions() {
        const { resModel, resId } = this.props.record;
        return this.env.services.action.doActionButton({ type: "object", name: "action_questions", resModel, resId });
    }
}
registry.category("view_widgets").add("launchplane_home_facts", { component: HomeFacts, extractProps: ({ attrs }) => ({ part: attrs.part }) });

// The top of the site page's own form, laid out for a row.
class HomeSite extends Component {
    static template = "launchplane.HomeSite";
    static components = { HomeFacts, View };

    setup() {
        const { record } = this.props = useProps({ record: t.any() });
        this.site = () => record.model.home.sites().get(record.resId);
        useSubEnv({ config: getDefaultConfig(), homeSite: this.site });
        this.form = {
            type: "form", resModel: record.resModel, resId: record.resId, display: { controlPanel: false },
            context: { form_view_ref: "launchplane.product_quick_look" },
        };
        this.state = proxy({ failed: false });
        onError(() => { this.state.failed = true; });
    }
}
registry.category("view_widgets").add("launchplane_home_site", { component: HomeSite });

class HomeRows extends KanbanRenderer {
    static template = "launchplane.HomeRows";
    static components = { ...KanbanRenderer.components, KanbanRecord: HomeCard };

    setup() {
        super.setup();
        this.props.list.model.home = this;
        this.orm = useService("orm");
        this.home = proxy({
            rows: [], at: 0, received: 0, now: 0, loading: true, failed: false, onlyMine: false,
            questions: null, stuckWake: "", copied: "", today: null, week: "", hosts: {}, backups: {}, canEndHolds: false,
        });
        this.rows = computed(() => this.home.rows.map((saved) => this.row(saved)).sort((a, b) => a.place - b.place));
        this.sites = computed(() => this.shownSites());
        this.reading = new Map();
        this.readingBackups = new Set();
        this.changes = new Map();
        this.refreshes = 0;
        useListener(document, "visibilitychange", () => this.update());
        this.linkedProduct = Number(new URLSearchParams(window.location.search).get("product"));
        onPatched(() => {
            const linked = this.linkedProduct && this.home.at && document.getElementById(`lp_home_product_${this.linkedProduct}`);
            if (linked) {
                linked.scrollIntoView({ block: "nearest" });
                this.linkedProduct = 0;
            }
        });
        const timer = window.setInterval(() => this.update(), 1000);
        const bus = usePlugin(BusPlugin);
        // The next tick refreshes, so a burst of progress costs one read.
        const unsubscribe = bus.subscribe("launchplane.progress", () => { this.lastAttempt = -Infinity; });
        onWillDestroy(() => {
            window.clearInterval(timer);
            this.attached = [];
            unsubscribe();
        });
        onMounted(() => this.refresh());
    }

    update() {
        if (document.hidden) {
            return;
        }
        this.tick();
        const waited = clock() - this.lastAttempt;
        if (this.refreshing && clock() - this.refreshing.at >= READ_EVERY) {
            this.missRefresh();
            this.refreshing = null;
        }
        if (!this.refreshing && waited >= READ_EVERY) {
            void this.refresh();
        }
    }

    tick() {
        this.home.now = clock();
    }

    get stuckWake() {
        return this.home.stuckWake ? this.ago(this.home.stuckWake) : "";
    }

    async refresh() {
        if (this.refreshing) {
            return;
        }
        const attempt = this.refreshing = { at: clock() };
        this.lastAttempt = attempt.at;
        try {
            const data = await this.orm.call("launchplane.product", "home_dashboard", []);
            if (this.refreshing !== attempt) {
                return;
            }
            this.home.today = data.today || null;
            this.home.week = data.week;
            this.noteChanges(data.rows);
            this.home.rows = data.rows;
            this.home.questions = data.questions;
            this.home.canEndHolds = data.canEndHolds;
            this.home.stuckWake = data.stuckWake || "";
            this.home.copied = data.copied;
            this.home.at = Date.parse(data.at);
            // Counted from the question, so a slow answer never makes a check look newer.
            this.home.received = attempt.at;
            if (this.home.loading) {
                data.rows.filter(({ production }) => production.label === "Down").forEach(({ id }) => opened.add(id));
            }
            this.home.failed = false;
            this.home.loading = false;
            this.tick();
            this.readHosts(data.hosts || []);
            const drawn = new Set(this.props.list.records.map(({ resId }) => resId));
            if (data.rows.some(({ id }) => !drawn.has(id))) {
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
        }
    }

    missRefresh() {
        this.home.failed = true;
        this.home.loading = false;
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
                delete this.home.backups[id];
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
                void this.readBackups(id);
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

    // Asked after its server has answered, so a silent backup server holds up nothing else.
    async readBackups(host) {
        // Only the Director sees a site's backups.
        if (this.home.canEndHolds && !this.readingBackups.has(host)) {
            this.readingBackups.add(host);
            const at = clock();
            const sites = await this.orm.silent.call("launchplane.product", "home_backups", [host]).catch(() => null);
            if (sites && this.attached.includes(host)) {
                this.home.backups[host] = { at, sites };
            }
            this.readingBackups.delete(host);
        }
    }

    ownBackup(id) {
        const [newest] = Object.values(this.home.backups).filter(({ sites }) => sites[id]).sort((a, b) => b.at - a.at);
        const old = newest && this.home.received - newest.at >= MINUTE;
        return old ? { "backup_status": "Backup unread", "backup_reason": "Backup unknown." } : newest?.sites[id];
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
        return (card || saved) && {
            ...card,
            ...(checked || !card ? saved : {}),
            serving: good?.card.serving,
            updated: good?.card.updated || saved?.updated,
            data_age: fresh ? good.card.data_age : undefined,
        };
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

    get notes() {
        const held = this.rows().filter((row) => row.held).length;
        return [
            held && `${held} ${held === 1 ? "site" : "sites"} on hold`,
            this.home.copied && `Copied from the live site ${this.home.copied}. A copy can't check Testing or previews`,
        ].filter(Boolean).join(" · ");
    }

    age(value) {
        // A copy stands still at the moment it was taken.
        return this.home.at - Date.parse(value) + (this.home.copied ? 0 : this.home.now - this.home.received);
    }

    // While a site is down, its check time is when that began.
    checked({ checked, observed }, label) {
        if (!this.home.copied) {
            return this.ago(checked);
        }
        return label === "Down" ? `since ${this.ago(checked)}` : `checked ${this.ago(observed || checked)}`;
    }

    ago(value) {
        return this.home.copied ? timeOrDate(value) : humanAge(this.age(value));
    }

    cell(value, column) {
        const stale = value["observed"] && this.expired(value["observed"]);
        const label = stale ? "Unknown" : value.label;
        const chip = rank({ label }) <= 3;
        const { text = label, tone } = statuses[label] || {};
        const reason = stale ? `Checked ${this.ago(value["observed"])}` : value.reason;
        const off = ["Not live", "Paused"].includes(label);
        const old = label === "Healthy" && !(value["observed"] && this.age(value["observed"]) < MINUTE);
        const said = { Preview: value.name, Testing: value.serving, [LIVE]: label === "Release failed" && "Still up" }[column];
        return {
            ...value,
            column,
            label,
            text,
            tone: tone && (old || this.home.failed) ? (chip ? "secondary" : "idle") : tone,
            chip,
            off,
            what: said || (reason || chip || off ? "" : text),
            why: reason === text ? "" : reason,
            age: value.checked && !stale && !off ? this.checked(value, label) : "",
        };
    }

    backup(row) {
        if (row["backup_valid_until"] && this.expired(row["backup_valid_until"], 0)) {
            return { label: "Backup unread", reason: "No backup report" };
        }
        const reason = row["backup_reason"]?.replace(/\.$/, "") || (row.backup ? `Last backup ${row.backup}` : "No backup");
        return row["backup_status"] ? { label: row["backup_status"], reason } : {};
    }

    row(saved) {
        const { incidents = [], holds = {}, waits = {}, ...row } = this.withReadings(saved);
        // A copy knows which previews there were, not how they are. Elsewhere one without a state has no build yet.
        const previews = (row.previews || []).map((lane) => this.cell(lane, "Preview")).filter(({ label }) => label || this.home.copied);
        const trouble = previews.filter((cell) => rank(cell) < 2 || cell.label === "Unknown");
        const first = previews.length ? worst(trouble.length ? trouble : previews) : this.cell(row.preview, "Preview");
        const preview = previews.length > 1 && !trouble.length ? { ...first, chip: false, off: false, what: `${previews.length} previews`, why: "", age: "" } : first;
        const live = row.production.label === "Healthy" ? { ...row.production, ...this.backup(this.ownBackup(row.id) || { ...row, ...row.production }) } : row.production;
        const production = this.cell(live, LIVE);
        const testing = this.cell(row.testing, "Testing");
        for (const cell of row.moved === false ? [preview, testing] : []) {
            cell.what ||= cell.label ? "" : "Not moved";
        }
        const lanes = [preview, testing, production];
        for (const [cell, hold] of [[testing, holds.testing], [production, holds.production]]) {
            cell.why = [cell.why, hold && "On hold"].filter(Boolean).join(" · ");
        }
        const all = [...previews, testing, production];
        const state = worst(lanes);
        const questions = this.home.questions?.by_product[row.id];
        const people = waits.people || [];
        const down = production.label === "Down";
        const asks = (questions?.count || 0) + incidents.length + people.length + all.filter(({ request }) => request?.needs === "Needs you").length;
        return {
            id: row.id,
            name: row.name,
            stage: row.stage,
            about: row.kind,
            client: row.client,
            work: row.work,
            lanes,
            state,
            tone: ["danger", "warning"].includes(state.tone) ? state.tone : "secondary",
            previews: previews.map(({ name, url, label, text, data_age }) => ({
                href: url, name: [name, label !== "Healthy" && text].filter(Boolean).join(" · "), data_age,
            })),
            production,
            week: production.label !== "Not live" && row.week,
            held: Boolean(holds.testing || holds.production),
            facts: this.facts(all, holds, incidents, waits, questions),
            waiting: asks > 0,
            asks: asks || (down ? 1 : 0),
            // Down first, then what waits for the person looking, then other trouble. Order, count and filter all use this.
            place: down ? 0 : asks ? 1 : lanes.some((cell) => cell.chip && rank(cell) !== 2) ? 2 : 3,
            open: opened.has(row.id),
        };
    }

    facts(cells, holds, incidents, waits, questions) {
        const say = (...parts) => parts.filter(Boolean).join(" · ");
        const request = (id) => ({ request: id, href: `/odoo/launchplane-requests/${id}`, link: "Details" });
        const trouble = cells.filter((cell) => cell.request || (cell.chip && rank(cell) !== 2)).sort((a, b) => rank(a) - rank(b));
        return [
            ...trouble.map((cell) => ({
                tone: cell.tone,
                text: say(cell.column, cell.text, cell.what, cell.why, cell.request?.reason !== "Details" && cell.request?.reason, cell.age, cell.request?.needs),
                ...(cell.request ? request(cell.request.id) : {}),
            })),
            ...Object.entries(holds).map(([lane, text]) => ({ hold: true, text: say(lane === "testing" ? "Testing" : LIVE, text) })),
            ...incidents.map((id) => ({ text: "Server didn't answer a rejection · Needs you", ...request(id) })),
            ...(waits.people || []).map((wait) => ({
                text: say(`${wait.who} wrote to the House Assistant`, wait.place, this.ago(wait.since), !waits.heard && "No seat is listening"),
                href: wait.url, link: "Open", outside: true,
            })),
            ...(questions ? [{
                text: questions.count === 1 ? "A question waits for you" : `${questions.count} questions wait for you`,
                href: questions.count === 1 && `/odoo/launchplane-needs-you/${questions.first}`, link: "Questions",
            }] : []),
        ];
    }

    shownSites() {
        // An open row stays, so a window it opened can finish.
        const shown = this.rows().filter(({ place, open }) => !this.home.onlyMine || place <= 1 || open);
        const calm = shown.findIndex(({ place }) => place === 3);
        const trouble = calm < 0 ? shown.length : calm;
        return new Map(shown.map((site, index) => {
            const heading = index === trouble ? `Calm · ${shown.length - trouble}` : index ? "" : `Needs a look · ${trouble}`;
            return [site.id, { ...site, heading }];
        }));
    }

    // Open questions about no site have no row to show them.
    get questionsAboutNoSite() {
        const { total, by_product: bySite } = this.home.questions || { by_product: {} };
        return (total || 0) - Object.values(bySite).reduce((sum, { count }) => sum + count, 0);
    }

    get needsYou() {
        return this.rows().reduce((sum, { asks }) => sum + asks, this.questionsAboutNoSite);
    }

    openQuestions() {
        return this.env.services.action.doAction("launchplane.action_needs_you");
    }

    showMine() {
        if (!this.home.onlyMine && this.questionsAboutNoSite && !this.rows().some(({ asks }) => asks)) {
            return this.openQuestions();
        }
        this.home.onlyMine = !this.home.onlyMine;
        opened.clear();
        if (this.home.onlyMine) {
            this.rows().filter(({ place }) => place <= 1).forEach(({ id }) => opened.add(id));
        }
    }

    // Odoo gives each record a new key at every reload. The site's own number keeps an open row open.
    getGroupsOrRecords() {
        const records = new Map(this.props.list.records.map((record) => [record.resId, record]));
        const order = this.home.at ? [...this.sites().keys()].filter((id) => records.has(id)) : [...records.keys()];
        return order.map((key) => ({ key, record: records.get(key) }));
    }

    get tiles() {
        const rows = this.rows();
        const live = rows.map((row) => row.production);
        const checked = live.filter(({ label }) => label && !["Not live", "Checking"].includes(label));
        const count = (label, word) => {
            const found = checked.filter((cell) => cell.label === label).length;
            return found ? [`${found} ${word}`] : [];
        };
        const state = checked.length ? worst(checked) : null;
        const allHealthy = checked.length && live.every(({ label }) => ["Healthy", "Not live"].includes(label));
        const value = [...count("Down", "down"), ...count("Unknown", "unknown")].join(" · ") || (allHealthy ? "All up" :
            state?.label === "Healthy" ? `${checked.length} up` : state?.text || "No check yet");
        const { today } = this.home;
        const tiles = [{ title: "Live sites", value, tone: state?.tone }];
        if (this.home.week) {
            tiles.push({ title: "Last 7 days", value: this.home.week });
        }
        if (today) {
            const sites = today.sites ? `${today.sites} ${today.sites === 1 ? "site" : "sites"}` : "None";
            tiles.push({ title: "Updated today", ...(today.failed ? { value: `${today.failed} failed`, tone: "danger" } : { value: sites }) });
        }
        return tiles;
    }
}

registry.category("views").add("launchplane_home", { ...kanbanView, Renderer: HomeRows, display: { controlPanel: false } });

// An earlier build can be put back on today's data without an Odoo update. The menu entry stays one it can open.
class Home extends Component {
    static template = xml`<View t-props="this.view"/>`;
    static components = { View };

    setup() {
        const { className } = useProps({ className: t.string().optional("") });
        this.view = { type: "kanban", resModel: "launchplane.product", context: { kanban_view_ref: "launchplane.home_rows" }, className };
    }
}

registry.category("actions").add("launchplane.home", Home);
