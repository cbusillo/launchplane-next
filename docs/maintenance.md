# A lane in maintenance

A lane is in maintenance when its web address shows the back soon page and nothing can write to its data set. Two calls put a lane in and take it out. [Copying a lane's data](copying.md) takes the same steps in and out within one request, and no release does yet.

Send an empty JSON object to `POST /lanes/<product>/<lane>/maintenance/begin` or its `/end` counterpart, with a scoped Odoo bearer. Admission returns 202. Poll its Location for `stands`, `answer` and `error`. The outcome tables give each result after processing.

Neither call ends over a host it could not read. When a read fails, or a change is sent and its reply is lost, the request stays `working`, keeps its lane, says why in `error`, and is [taken up again](requests.md#the-workers) from what the host shows. So a lane is not left showing the back soon page with a part still running by a host that stopped answering. The Odoo API keeps the Location available across an executor restart.

## The mark

The route file marks intent. During entry, `/running` says `entering maintenance` until the running proxy has loaded the back-soon route, the page is available, and the old site and its data writers have stopped. A running update on a separate release clone can coexist with a stopped original. The maintenance flag is false while the proxy is down. Once maintenance is confirmed, `since` is the time the route file was written.

While the routes file points at the back soon page:

- `move` answers `503` and says to end maintenance first. It starts, replaces and repairs nothing, the proxy included.
- `copy` answers `503` unless it is the request that put the lane there, and changes nothing.
- `retire` works as on any lane: it removes the route, then the stopped background service and web part, and keeps the data set.

## Into maintenance

`POST /lanes/{product}/{lane}/maintenance/begin` takes the first of these that applies:

1. If the lane's routes file is not a route Launchplane writes, stop with `503`, changing nothing. Ending maintenance does the same, also on a lane that is not in maintenance.
2. If the proxy is not running, start it.
3. If the lane's routes file and the proxy disagree, wait until the proxy has loaded the file.
4. If the routes file does not send the web address to the back soon page, start the back soon page if it is not running and ask [the gate](the-move.md#the-gate) to put the route to it in place of the routes file exactly as it was just read. If the gate answers that the file is no longer that one, nothing was changed and the call starts again from step 1.
5. Stop a background service of the lane that is not stopped.
6. Stop a web part of the lane that is not stopped.
7. Stop a database server of the lane that is not stopped.
8. Answer.

Containers are stopped and never removed, and no data is touched. A lane with no data set or no background service goes in with the parts it has. A lane with nothing on the host, no route included, is refused with `503`.

It stops with `503` when everything is stopped and [the judgement on the lane](data-sets.md#the-judgement-on-a-lane) still finds something: the back soon page's container is not running, a part is attached or mounted where it must not be, or the data set has a part twice or a network that is not quiet.

Docker sends each container its image's stop signal and kills it after 30 s, or after 60 s for a database server. For PostgreSQL the signal is a fast shutdown, which ends with a checkpoint.

| `outcome` | Request result | Meaning |
| --- | --- | --- |
| `in maintenance` | `done` | The proxy has loaded the route to the back soon page, every part of the lane was read as stopped, each database server with exit code 0, and the judgement the status page draws found nothing in the lane. A second call changes nothing and answers the same. |
| `database killed` | `failed` | Everything is stopped, and a database server exited with another code than 0: Docker killed it, or it had crashed. `error` names it. Asking again answers the same until maintenance is ended and begun again. |

## Out of maintenance

`POST /lanes/{product}/{lane}/maintenance/end` on a lane in maintenance takes the first of these that applies:

1. Start the proxy, or wait for it to load the routes file, as above.
2. Start the database server and wait up to 60 s until it accepts connections. A missing part of the data set is made again as a [move](data-sets.md#a-move-with-data) makes it.
3. Start the web part.
4. Check the web part as a move checks a new instance, while the web address still shows the back soon page.
5. Start the background service and watch it stay up 3 s. A missing one is made again when the product still has the settings the web part was made with. One read as running for less is watched too, whoever started it.
6. Remove every [login](data-sets.md#logins) no container holds.
7. Ask the gate to put the route to the web part in place of the route to the back soon page exactly as it was just read, and wait until the proxy has loaded it.
8. Answer.

The web address changes first going in and last coming out, so a call killed before step 7 leaves the back-soon route in place. Whatever the judgement still finds before step 7 stops the call there, with the back soon page still showing, so a lane never comes back with something left unsaid, and asking again says the same.

| `outcome` | Request result | Meaning |
| --- | --- | --- |
| `ended` | `done` | This request switched the web address back to the web part, and the judgement the status page draws then found nothing in the lane. A request killed after its change of the route took effect, and before it had the reply, answers this when it is taken up again: the routes file names the request and the attempt that installed it, and the change is [put down to the request](requests.md#a-change-of-the-route). |
| `not in maintenance` | `done` | The lane's routes file did not point at the back soon page, and no change of the route is put down to this request. The current attempt started nothing and read no part of the lane. If the proxy runs and has not yet loaded that file, the call waits until it has, as a move does, and its request stays working if it does not within 10 s. With the proxy down it answers at once. |
| `web part failed` | `failed` | Docker refused to start the web part, or it failed its check. |
| `background service failed` | `failed` | Docker refused to start the background service, or it did not stay up 3 s. |

After either failure everything is stopped again and the back soon page stays: the lane is still in maintenance. The parts are stopped first and the failed part's log is read after. `error` has why and its last log lines, or says that the log could not be read.

Every answer also has `in_maintenance`, and `since` while it is true.

It stops with `503`, leaving the back soon page, when:

- the lane has no instance or more than one, so there is no telling which received visitors. Retire the lane and move it to a build again; its data set is kept;
- the data set has a fault a move would also stop for;
- the web part passed its check and is attached or mounted where it must not be;
- the background service is missing and the product's settings have changed since the web part was made;
- the background service is doubled, of another build, or attached or mounted where it must not be;
- anything else is found about the instance or its data set once everything runs.

Logins that could not be read do not keep the back soon page: the lane comes back, and the answer lists the server in `logins_not_read`.

A back soon page that is not running does not stop it: switching back is what takes visitors off it.

## The back soon page

One container on the host, `launchplane-back-soon`, serves every lane in maintenance. It is Caddy 2.11.9 run as `caddy respond`, attached only to `launchplane-lanes`, with restart policy `always`. Launchplane starts it the first time a lane goes into maintenance and never removes it.

Every path and every method answers `503` with `Retry-After: 60`, `Cache-Control: no-store` and one short page that says the site is being updated. The page is `src/launchplane/back_soon.html`; a change to it reaches the host only when the container is removed and made again.

## What stays stopped

Every web part, background service and database server is made with Docker's restart policy `unless-stopped`. Docker starts one again when it crashes or when Docker or the host restarts, unless it was stopped through Docker. So a lane in maintenance stays in maintenance across a restart of Docker or of the host. The proxy and the back soon page have the policy `always`.

## Sleeping previews

A preview stays awake until its server needs the room. When one has to start or wake and there isn't enough, the preview used longest ago goes to sleep first, one at a time, until there is. Sleep keeps the preview's data. An open review follows the same rule.

- **Room** is what a deployment would find on that server, with the same reserve. Every production and Testing site there counts twice, because its next version starts beside the one that serves. While one of them is stopped, no preview starts.
- **What a preview needs** is its size, or what its product's Testing site uses there now. Where neither is known, it counts as the largest site on the server, or as 4 GB on an empty one.
- **Use** is a visit or a start. A preview visited in the last 3 minutes, or with an Odoo page open, stays awake. Launchplane's own checks don't count.
- **Disk:** no new preview starts with less than 15% of the server's disk free. Sleeping frees no disk, and nothing is deleted until a change closes.
- **Networks:** a new preview waits unless its server can make four private networks: two for the preview, and two for the next version of a site. A sleeping preview keeps its own, because it can't start again without them.

An update that needs a copy of a site's data holds a private network for it while the site is still open. If the server has none left, the update ends there, says "The server has no private network left." and the version that runs keeps serving. Docker's own address pools hold about 30 networks, so set `default-address-pools` in a server's `daemon.json` before Docker first starts on it. Preparing a server without them says so. Setting them later takes a restart of Docker, which stops that server's sites for a moment.

One preview starts at a time on a server. The others say **Waiting for room on the server** and start by themselves. The worker's log says when a preview needs more than its server can give. A new version starts beside the old one. Where both don't fit, the old one stops just before the new one starts, once nobody is looking at the preview. If the new version doesn't pass its checks, the old one starts again.

If a production or Testing site grows into its room, an unused preview goes to sleep within about half a minute. Someone who reads a page that isn't Odoo for more than 3 minutes can find it asleep on the next click.

Open a paused preview from Home or the review while signed in. The page asks Launchplane to start the same lane, check it and serve it again. The **Wake** button also works without JavaScript.

Launchplane keeps one comment on the product's pull request with the preview link and its observed image digest. When the newest version failed there, the comment says so instead, and how to ask for another try. The link uses the control site's configured web address and takes visitors through sign-in. The GitHub App uses its existing pull-request permission to post and edit the comment.

## Old images

Every move fetches an image, so each server gathers them. About every half minute Launchplane looks at each attached server and removes the images of its products that nothing needs. It keeps no list. It reads the server and the requests each time.

An image stays while any of these is true:

- A container uses it, running or stopped. A sleeping preview counts.
- A request that hasn't ended names it, or its lane last moved to it.
- Testing or production last moved to it, or the newest release review offers it.
- It is the build a rollback would return to. After a release that failed, that is the way back of the build that serves again. Where the records can't say which build it is, every build production has run stays.
- A refresh, a check or a preview of its product is being made. That work first starts the build that wrote the data it copies.
- It was fetched in the last hour. Launchplane's own release fetches its image before a request names it.

Only images from the repository a product's description names are removed, archived products included. PostgreSQL, Traefik and anything Launchplane doesn't know stay. A cleanup never holds up other work: a move that needs an image takes it back, and waits only if Docker is already removing that same one. If Docker refuses to remove one, the worker's log says so and the next look tries again. The log also says how many went. When a server can't be looked at, it says why, and that server's images stay until a later look. A build that was removed is fetched again when a move asks for it.

Launchplane [isn't connected to its own server](odoo.md#launchplanes-own-testing-and-previews), so its own release removes old images there. That is its last step, after the release is recorded as done. The version that serves and the one that served before it stay, and so does any image a container uses. A release that failed removes nothing. If an image can't be removed, the release still counts, and the next one tries again. Read the result with `journalctl -u launchplane-control-move.service`. Never add that server to the infrastructure's `docker-image-gc` timer: it would delete the version before the one that serves.

## On the page

- The lane shows `entering maintenance` during entry. Confirmed maintenance shows `in maintenance` and the route write time.
- Its web address row says `shows the back soon page`.
- A stopped part is as intended. A part that is not stopped is wrong, unless a call is at work on the lane just then.
- A database server that did not stop cleanly is wrong.
- With the proxy not running the lane is unfinished, and says the proxy is not running, as its web address row does. Beginning maintenance again starts the proxy.

`/running` says the same in [the judgement on the lane](data-sets.md#the-judgement-on-a-lane).

## Known and not fixed

- **A request the web part already holds when it is stopped** gets its answer only if the product finishes it within 30 s of the stop signal.
- **A container made before restart policies changed has the policy `always`**, and Docker starts it again after a restart even in maintenance. Nothing is converted. A move makes a web part and a background service again; a database server keeps its policy until it is removed and made again.
- **A database server that does not accept connections within 60 s while maintenance ends** leaves the request working: it is asked again every 5 s, with the server running behind the back soon page, for as long as it takes. Cancelling the request stops the server again.
- **If the container host cannot run the web part's check while maintenance is ending**, a host error and not a failed check, the request stays working the same way, with the web part and the database server running behind the back soon page.
- **A back soon page container that is gone while a lane is in maintenance is not started by beginning that lane's maintenance again.** That call answers `503` and says the container is not running, the web address answers the proxy's own error, and the page shows it as wrong. Docker brings the container back after a crash or a restart. Comes back if anything ever removes it.
- **A lane with a second data set that no instance uses, put in maintenance and ended,** comes back, and the call then answers `503` naming that data set's stopped database server. Asked again it answers `not in maintenance`. Ending maintenance starts only the server its instance uses. What a lane with two data sets may be is settled by the release that copies data.
- **A maintenance end recovered after a lost reply answers `ended` from the route alone.** It does not make the last check of the lane that an end that was not interrupted makes, so it can answer `ended` over a part that has since gone wrong. What is wrong on the lane is on the status page.
- **A proxy container removed by hand takes the routes files out of reach** until a call starts the proxy again on the same volume. Until then no lane reads as in maintenance.
- **The test-bed kill tests cannot say at which action the kill landed.** They show that the same call asked again reaches the same end. The unit tests cover each action.
- **Untried:** a paused part, and a lane whose route the proxy reports as disabled.

## Measured

On the test bed, November 16, with the pretend ledger product (a web part, a background service writing a row every 0.2 s, PostgreSQL 18):

- Into maintenance: 2.8 to 3.5 s. Asking again: 0.07 to 0.09 s.
- Out of maintenance: 10.0 to 10.2 s, of which the check is 3 s and the watch on the background service 3 s. Asking again: 0.09 to 0.11 s.
- A plain nginx lane: 2.75 s in and 5.80 s out.
- In maintenance, a `GET` and a `POST` at the web address answered `503` with `Retry-After: 60` and `Cache-Control: no-store`, the row was not stored, and `pg_isready` from a container on the data set's network got no answer.
- After `systemctl restart docker` on the scratch container the lane was still in maintenance: every part stopped, no container of the lane running, the back soon page answering.
- Out again: every row from before was there, no row had been written between the two calls, and a write through the web part and one by the background service arrived.
- PostgreSQL stopped with exit code 0 each time.
- A web part killed with `SIGKILL` on the host was started again by Docker.
- Killed at three points going in and three coming out, then asked again: each reached the same end with its rows.
- busybox `wget` in the proxy's image shows only the status line of a `503`, not its headers, so the back soon page is judged by whether its container runs. The test-bed tests read the headers from outside.

## On the test bed

```
uv run pytest tests/test_bed_maintenance.py -v
```

It uses the lanes `test-bed-ledger/testing` and `test-bed-site/maintenance`, restarts Docker on the scratch container once, and removes what it made. The back soon page container stays.
