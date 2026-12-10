import { whenReady } from "@odoo/owl";

whenReady(() => document.querySelector("form[data-preview-wake]")?.requestSubmit());
