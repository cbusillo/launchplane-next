import { onPatched, onWillPatch } from "@odoo/owl";
import { HtmlViewer } from "@html_editor/components/html_viewer/html_viewer";
import { HtmlField, htmlField } from "@html_editor/fields/html_field";
import { registry } from "@web/core/registry";

const GROUPS = [".lp_wait_you", ".lp_wait_client"];

class IssueWaitViewer extends HtmlViewer {
    setup() {
        super.setup();
        let product = this.props.config.product;
        let expanded = [];
        onWillPatch(() => {
            const viewer = this.readonlyElementRef();
            expanded = product === this.props.config.product
                ? GROUPS.filter((group) => viewer?.querySelector(group)?.open)
                : [];
            product = this.props.config.product;
        });
        onPatched(() => {
            const viewer = this.readonlyElementRef();
            for (const group of expanded) {
                const details = viewer?.querySelector(group);
                if (details) {
                    details.open = true;
                }
            }
        });
    }
}

class IssueWaitField extends HtmlField {
    static components = { ...HtmlField.components, HtmlViewer: IssueWaitViewer };

    getReadonlyConfig() {
        return Object.assign(super.getReadonlyConfig(), { product: this.props.record.resId });
    }
}

registry.category("fields").add("launchplane_issue_waits", { ...htmlField, component: IssueWaitField });
