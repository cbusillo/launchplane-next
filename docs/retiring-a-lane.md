# Retiring a lane

`POST /lanes/{product}/{lane}/retire` with the body `{}` retires one lane: the proxy stops sending its web address `{lane}.{product}.test` anywhere, then every background service and every instance of the lane is stopped and removed. A request naming a set-aside first-start pair is refused before the route changes. Its data is kept.

A web address left with no instance is retired by the product and lane it names. For example, `y-z.test-bed-x.test` is `/lanes/test-bed-x/y-z/retire`.

A lane in [maintenance](maintenance.md) is retired the same way: its route to the back soon page is removed, then its stopped parts.

[Prelaunch retirement](../README.md#retire-a-prelaunch-rehearsal) always keeps the data and sets it aside. When a pull request closes, retiring its preview [deletes its data](data-sets.md#retiring-a-lane-with-data). On other disposable lanes, data sets are kept unless one is named in the body as `{"delete_data_set": "<data set>"}`: see [retiring a lane with data](data-sets.md#retiring-a-lane-with-data).

## What it does

It reads the host and the proxy again before every step. The next step is the first of these that applies:

1. If the lane's routes file is unfamiliar, the request fails without changes. Identify and repair the route file before retrying.
2. If the proxy is not running, start it.
3. If the lane's routes file and the proxy disagree about where the web address goes, wait until the proxy has loaded the file. A route the proxy reports as disabled still counts as loaded. When resetting Prelaunch, remove a stale file first. Wait for the proxy to drop the route before stopping any container.
4. If the lane has a routes file, ask [the gate](the-move.md#the-gate) to remove it, as the file exactly as it was just read. If the gate answers that the file is no longer that one, nothing was removed and the retire starts again from step 1. No other lane's file is touched, and what the gate keeps of the lane's releases stays.
5. Retire a background service of the lane.
6. Retire an instance of the lane: Docker sends the stop signal, waits up to 30 s, then removes it.
7. If the body names one of the lane's data sets, delete it. If a part appears twice, the request fails and preserves the data set. See [retiring a lane with data](data-sets.md#retiring-a-lane-with-data).
8. If a running database server of the lane has a [login](data-sets.md#logins) no container holds, remove it. A server whose logins, or whose logins' holders, cannot be read does not stop the retire: the answer lists it in `logins_not_read`.
9. Answer.

The web address goes first so that no new request reaches an instance that is stopping. A request the instance already holds gets its answer only if the product finishes it within 30 s of the stop signal.

| `outcome` | Request result | Meaning |
| --- | --- | --- |
| `retired` | `done` | The route and lane instances are gone. `route_removed_to_container` names the former target observed before removal, or `null` if no target was recorded. `retired_containers` includes parts observed for removal and confirmed absent when the retire finished. Unanswered commands remain identified in the history and in `not_answered`. `kept_data_sets` lists the lane's data sets still on the host. |
| `deleted` | `done` | The data set named in the body was deleted by this request, and `deleted_data_set` names it, also when the attempt that sent the deletion never had its reply. Anything of the lane still running was retired first and is listed as for `retired`. |
| `unchanged` | `done` | The lane had no route, no background service and no instance, and no data set of it was named. |

The Odoo API returns 202 with the request’s Location. A successful poll returns 200 with the [request](requests.md). A failed retire has `stands` set to `failed` and gives the reason in `error` or `answer`.

A refusal from the host or a lane that fails a safety check ends the request. If the named data set is absent and the request cannot prove it deleted that set, the error names the missing and remaining sets. The other retirement steps may already have completed. If the host or proxy cannot be read, or a command has no reply, the request stays working. Its [next attempt](requests.md#the-workers) reads the host and fences any unanswered route removal before continuing. A retire can be [cancelled](requests.md#cancelling) until it removes the route, its first change.

## Known and not fixed

- **A web address of another lane that points at the retiring lane's instance is left pointing at nothing.** It needs a container removed by hand and the same 48 random bits drawn again. Comes back if container names get shorter, or if one web address can ever be sent to another lane's instance.
- **Changes no unit test catches:** accepting an instance address on any port in the proxy's loaded routes, and removing the wait for the proxy to answer after starting it. Comes back when one of them breaks without a test noticing.

## Measured

- Retiring a lane of one idle nginx instance: 2.06 to 2.14 s, mostly Traefik loading the route change. Asking again: 0.07 s.
- With a 5 s request in flight, the request answered 200 with its whole body.
- On November 20, with the route removed by the gate: the removal was done 0.18 to 0.20 s after the retire was asked, where a plain `rm` took 0.11 to 0.12 s. The whole retire took as long as before.
- Killed after the route was gone, while the instance held a 10 s request: the instance kept running with no web address until Launchplane was asked again, the request got its answer, and asking again retired the instance in 0.97 s.

## On the test bed

```
uv run pytest tests/test_bed_retire.py -v
```

It uses the lane `test-bed-site/retiring` with `kennethreitz/httpbin`, pinned by digest, whose `/delay/{n}` holds a request for n seconds. Every test-bed test leaves the test bed as it found it.
