"""Enable route timings on a dedicated watch bed, preserving its proxy routes volume."""

from dataclasses import replace

from launchplane.container_host import ContainerHost
from launchplane.proxy import PREVIEW_ACCESS_LOG, PROXY, TraefikProxy

FIELDS = ("StartUTC", "Duration", "RouterName", "ServiceName", "ServiceURL", "DownstreamStatus", "RequestCount")
ACCESS_LOG = [
    "--accesslog=true",
    "--accesslog.format=json",
    "--accesslog.fields.defaultmode=drop",
    "--accesslog.fields.headers.defaultmode=drop",
    *(f"--accesslog.fields.names.{name}=keep" for name in FIELDS),
]
TIMINGS = tuple(f"--accesslog.fields.names.{name}=keep" for name in FIELDS if name != "StartUTC")


def enable() -> None:
    host = ContainerHost.from_environment()
    legacy = [argument for argument in PROXY.command if argument not in PREVIEW_ACCESS_LOG]
    watched = replace(PROXY, command=[*PROXY.command, *TIMINGS])
    old = host.find_container(PROXY.container)
    backup_name = f"{PROXY.container}-before-watch"
    backup = host.find_container(backup_name)
    if old is not None and old.attrs["Config"]["Cmd"] != watched.command:
        if backup is not None or old.attrs["Config"]["Cmd"] not in (legacy, PROXY.command, [*legacy, *ACCESS_LOG]):
            raise RuntimeError("Cannot replace an unfamiliar watch-bed proxy. Inspect its settings first.")
        old.rename(backup_name)
        backup = old
    if backup is not None:
        backup.stop()
    try:
        host.ensure_helper(watched)
        TraefikProxy(host).start()
    except BaseException:
        if backup is not None:
            host.retire_container(PROXY.container)
            backup.rename(PROXY.container)
            backup.start()
        raise
    if backup is not None:
        backup.remove()


if __name__ == "__main__":
    enable()
