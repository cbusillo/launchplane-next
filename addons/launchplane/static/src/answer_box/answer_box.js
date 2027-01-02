import { PICTURES } from "@launchplane/seat_chat/pictures";
import { AttachmentList } from "@mail/core/common/attachment_list";
import { useAttachmentUploader } from "@mail/core/common/attachment_uploader_hook";
import { groupAttachments } from "@mail/utils/common/attachments";
import { Component, markup, onWillDestroy, proxy, signal, t, useProps } from "@odoo/owl";
import { isMobileOS } from "@web/core/browser/feature_detection";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useSubEnv } from "@web/owl2/utils";
import { FileUploader } from "@web/views/fields/file_handler";
import { standardWidgetProps } from "@web/views/widgets/standard_widget_props";
import { useKeepDraft } from "./keep_draft";

// Odoo's form has no live update, so the page checks for new messages while it is in view.
const REFRESH_INTERVAL = 5_000;
// A change can move the buttons; they ignore taps until the page has settled.
const SETTLE_TIME = 1_500;
// The answer and the box are two placements of this widget; they share one state per form.
const shared = new WeakMap();

const SMALLEST_TABLET = 700;

// Odoo counts a tablet as a phone, and a narrow window says nothing about the device.
export function isPhone() {
    return isMobileOS() && Math.min(screen.width, screen.height) < SMALLEST_TABLET;
}

// Holds the answer and the box to write back. A native form cannot keep "Change answer" open
// without storing a status, and it saves the record before a button runs, which the Director cannot do.
export class AnswerBox extends Component {
    static template = "launchplane.AnswerBox";
    static components = { AttachmentList, FileUploader };
    toDoRef = signal.ref();
    props = useProps({ ...standardWidgetProps, part: t.string() });

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        const model = this.props.record.model;
        shared.set(model, shared.get(model) || proxy({ drafts: {}, changing: {}, newest: {}, busy: false, settling: false }));
        this.state = shared.get(model);
        this.checking = false;
        this.settleTimer = null;
        const resId = this.props.record.resId;
        if (this.props.part !== "answer") {
            this.store = useService("mail.store");
            this.uploader = useAttachmentUploader(() => this.thread, { composer: () => this.thread.composer });
            this.acceptedPictures = PICTURES;
            // Odoo's list then removes a picture at once, as in its own box.
            useSubEnv({ inComposer: true });
            // Paging to another question leaves the first one's words and pictures here.
            useKeepDraft(() => this.threads.some((thread) => thread.composer.attachments.length) || Object.values(this.state.drafts).some((text) => text.trim()));
            return;
        }
        this.newestMessage().then((newest) => (this.state.newest[resId] ??= newest), () => {});
        const timer = setInterval(() => this.refresh(), REFRESH_INTERVAL);
        onWillDestroy(() => {
            clearInterval(timer);
            clearTimeout(this.settleTimer);
        });
    }

    get data() {
        return this.props.record.data;
    }

    get locked() {
        return this.state.busy || this.state.settling;
    }

    get draft() {
        return this.state.drafts[this.props.record.resId] || "";
    }

    set draft(text) {
        this.state.drafts[this.props.record.resId] = text;
    }

    get answerId() {
        return this.data.current_id?.id || false;
    }

    // Change answer stays open only for the answer it was opened on; a new answer closes it.
    get changing() {
        return this.answerId !== false && this.state.changing[this.props.record.resId] === this.answerId;
    }

    set changing(value) {
        this.state.changing[this.props.record.resId] = value ? this.answerId : false;
    }

    async newestMessage(resId = this.props.record.resId) {
        const [row] = await this.orm.read(this.props.record.resModel, [resId], ["message_ids"]);
        return Math.max(0, ...(row?.message_ids || []));
    }

    async refresh() {
        if (this.checking || this.state.busy || document.visibilityState !== "visible" || document.querySelector(".modal")) {
            return;
        }
        this.checking = true;
        const resId = this.props.record.resId;
        try {
            const newest = await this.newestMessage();
            if (this.state.busy || resId !== this.props.record.resId) {
                return;
            }
            if (resId in this.state.newest && newest > this.state.newest[resId]) {
                await this.props.record.load();
                this.settle();
            }
            this.state.newest[resId] = newest;
        } catch {
            // The next check tries again; a dropped connection should not open an error dialog every few seconds.
        } finally {
            this.checking = false;
        }
    }

    settle() {
        clearTimeout(this.settleTimer);
        this.state.settling = true;
        this.settleTimer = setTimeout(() => (this.state.settling = false), SETTLE_TIME);
    }

    async run(method, kwargs = {}, done = () => {}) {
        const { record } = this.props;
        const resId = record.resId;
        this.state.busy = true;
        try {
            await this.orm.call(record.resModel, method, [resId], kwargs);
            done();
            this.state.changing[resId] = false;
        } finally {
            this.state.busy = false;
        }
        await record.load();
        this.state.newest[resId] = await this.newestMessage(resId);
    }

    get toDo() {
        return !this.data.replaced_by_id && this.data.to_do && markup(String(this.data.to_do));
    }

    get choices() {
        const choices = (this.data.choices || []).map((choice, position) => ({ ...choice, position }));
        return choices.sort((first, second) => Number(second.recommended === true) - Number(first.recommended === true));
    }

    async choose(method, kwargs = {}) {
        const context = {
            current_id: this.data.current_id?.id || false,
            reading_id: this.data.reading_id?.id || false,
            older_id: this.data.older_id?.id || false,
            changing: this.changing,
        };
        await this.run(method, { ...kwargs, context });
        await new Promise(requestAnimationFrame);
        this.toDoRef()?.scrollIntoView({ block: "nearest" });
    }

    // Beside the chat each question has its own way there.
    get leadsToChat() {
        return true;
    }

    async showInChat() {
        const found = await this.orm.call(this.props.record.resModel, "find_in_chat", [[this.props.record.resId]]);
        if (!found) {
            this.notification.add(_t("This question doesn't belong to a chat."), { type: "info" });
            return;
        }
        await this.action.doAction({
            type: "ir.actions.client",
            tag: "mail.action_discuss",
            context: { active_id: `discuss.channel_${found.chat}` },
            params: { highlight_message_id: found.message || undefined },
        });
    }

    get thread() {
        return this.store["mail.thread"].insert({ model: this.props.record.resModel, id: this.props.record.resId });
    }

    get threads() {
        return [...this.store["mail.thread"].records.values()].filter(({ model }) => model === this.props.record.resModel);
    }

    get pictures() {
        return this.thread.composer.attachments;
    }

    get pictureGroups() {
        return groupAttachments(this.pictures);
    }

    get canSend() {
        const isUploading = this.pictures.some((picture) => picture.uploading);
        return !this.state.busy && !isUploading && Boolean(this.draft.trim() || this.pictures.length);
    }

    onPaste(ev) {
        const files = [...(ev.clipboardData?.files || [])];
        if (!files.length) {
            return;
        }
        ev.preventDefault();
        const pictures = files.filter((file) => PICTURES.split(",").includes(file.type));
        if (pictures.length < files.length) {
            this.notification.add(_t("Only pictures can go here: PNG, JPEG, WebP or GIF."), { type: "warning" });
        }
        pictures.forEach((file) => this.uploader.uploadFile(file));
    }

    async send() {
        if (!this.canSend) {
            return;
        }
        const [resId, sent, composer] = [this.props.record.resId, this.draft, this.thread.composer];
        const pictures = [...composer.attachments];
        const left = () => this.state.drafts[resId]?.slice(sent.length).trimStart() || "";
        const kwargs = { text: sent, ...(pictures.length && { pictures: pictures.map((picture) => picture.id) }) };
        await this.run("action_write_back", kwargs, () => {
            this.state.drafts[resId] = left();
            pictures.forEach((picture) => composer.attachments.delete(picture));
        });
    }

    // On a computer or tablet Enter sends and Shift+Enter or Alt+Enter starts a line; on a phone return starts a line.
    onKeydown(ev) {
        if (ev.key !== "Enter") {
            return;
        }
        ev.stopPropagation();
        const command = (ev.metaKey || ev.ctrlKey) && !ev.altKey;
        if (ev.isComposing || ev.keyCode === 229 || (!command && (ev.shiftKey || ev.altKey || isPhone()))) {
            return;
        }
        ev.preventDefault();
        this.send();
    }
}

registry.category("view_widgets").add("launchplane_answer_box", {
    component: AnswerBox,
    extractProps: ({ attrs }) => ({ part: attrs.part }),
});
