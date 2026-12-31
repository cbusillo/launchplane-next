import { useBus } from "@web/core/utils/hooks";
import { useEnv } from "@web/owl2/utils";

// When a device turns dark or light, House Standard reloads the page unless something on it holds unsaved words.
export function useKeepDraft(hasDraft) {
    useBus(useEnv().bus, "HOUSE_STANDARD:COLLECT_RELOAD_GUARDS", ({ detail: guards }) => guards.push({ isDirty: hasDraft }));
}
