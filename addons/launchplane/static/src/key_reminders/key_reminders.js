import { Component, onMounted, onWillDestroy, proxy } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { KanbanController } from "@web/views/kanban/kanban_controller";
import { kanbanView } from "@web/views/kanban/kanban_view";
import { ListController } from "@web/views/list/list_controller";
import { listView } from "@web/views/list/list_view";

class KeyReminders extends Component {
    static template = "launchplane.KeyReminders";

    setup() {
        const orm = useService("orm");
        this.state = proxy({ reminders: [], unavailable: false });
        const refresh = async () => {
            try {
const fields = ["name", "site", "end_date"];
                this.state.reminders = await orm.searchRead("launchplane.key", [["renew", "=", true]], fields, { order: "end_date" });
                this.state.unavailable = false;
            } catch {
                this.state.unavailable = true;
            }
        };
        const restore = (event) => {
            if (event.persisted) {
                refresh();
            }
        };
        onMounted(() => {
            window.addEventListener("pageshow", restore);
            refresh();
        });
        onWillDestroy(() => window.removeEventListener("pageshow", restore));
    }
}

class QuestionListController extends ListController {
    static template = "launchplane.QuestionList";
    static components = { ...ListController.components, KeyReminders };
}

class QuestionKanbanController extends KanbanController {
    static template = "launchplane.QuestionKanban";
    static components = { ...KanbanController.components, KeyReminders };
}

registry.category("views").add("launchplane_question_list", {
    ...listView,
    Controller: QuestionListController,
});
registry.category("views").add("launchplane_question_kanban", {
    ...kanbanView,
    Controller: QuestionKanbanController,
});
