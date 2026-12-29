import { Component, onWillStart, usePlugin } from "@odoo/owl";
import { ORM } from "@web/core/orm_plugin";
import { registry } from "@web/core/registry";
import { KanbanRenderer } from "@web/views/kanban/kanban_renderer";
import { kanbanView } from "@web/views/kanban/kanban_view";

class HomeTiles extends Component {
    static template = "launchplane_home_trial.Tiles";
    orm = usePlugin(ORM);

    setup() {
        const { home_day: day } = this.env.searchModel.globalContext;
        onWillStart(async () => {
            this.tiles = await this.orm.call("launchplane.home.trial", "retrieve_dashboard", [day]);
        });
    }

    get needsYou() {
        return this.env.searchModel.getSearchItems((item) => item.name === "needs_you")[0];
    }

    toggleNeedsYou() {
        this.env.searchModel.toggleSearchItem(this.needsYou.id);
    }
}

class HomeRenderer extends KanbanRenderer {
    static template = "launchplane_home_trial.Renderer";
    static components = { ...KanbanRenderer.components, HomeTiles };
}

registry.category("views").add("launchplane_home", {
    ...kanbanView,
    Renderer: HomeRenderer,
    display: { controlPanel: false },
});
