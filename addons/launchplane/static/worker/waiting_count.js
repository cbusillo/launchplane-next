/* eslint-env serviceworker */
/* global handlePushEvent:writable, incrementUnread:writable */

// Odoo adds one to the icon's number for every push. Here the push itself says how much waits for the person.
incrementUnread = async () => {};
const showPush = handlePushEvent;
handlePushEvent = async (notification) => {
    const waiting = notification.options?.data?.waiting;
    if (waiting !== undefined) {
        await navigator.setAppBadge?.(waiting).catch(() => {});
    }
    return showPush(notification);
};
