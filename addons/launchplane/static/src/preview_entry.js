const wake = document.querySelector("form[data-preview-wake]");
if (wake) {
    fetch(wake.action, { method: "POST", body: new FormData(wake) })
        .then((reply) => {
            if (reply.ok && reply.redirected) {
                window.location.replace(reply.url);
            }
        })
        .catch(() => {});
}
