import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { registry } from "@web/core/registry";
import { FormController } from "@web/views/form/form_controller";
import { formView } from "@web/views/form/form_view";

class RegistrationForm extends FormController {
    getStaticActionMenuItems() {
        const items = super.getStaticActionMenuItems();
        items.archive.callback = async () => {
            const body = await this.orm.call("launchplane.product", "archive_notice", [[this.model.root.resId]]);
            this.dialogService.add(ConfirmationDialog, { ...this.archiveDialogProps, ...(body && { body }) });
        };
        return items;
    }
}

registry.category("views").add("launchplane_registration", { ...formView, Controller: RegistrationForm });
