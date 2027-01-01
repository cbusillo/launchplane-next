# The move

`POST /lanes/{product}/{lane}/move` with `{"build": "<image>"}` moves one lane to one build. The call is kept as a [request](requests.md) and answered `202` at once. Poll its Location for the request outcome. The lane answers at the web address `{lane}.{product}.test`. Product and lane are lowercase letters, digits and hyphens.

A move of a product that declares an update, to another build than the one serving, is [a release that updates](odoo.md#a-release-that-updates): it copies the lane's data behind the back soon page, updates the copy, and switches to it. What is below is every other move.

A build is a container image reference, and the instance must answer HTTP on its product’s declared `port` (default 80). A product with a database, a background service or a health path of its own says so in its description: see [a lane with a database](data-sets.md). For [a product of the Odoo kind](odoo.md) a build is given as `{"run": <number>}`, a publishing run of its own workflow, and runs as the image that run published, by digest. Each instance gets a new container name, `{product}-{lane}-` and 12 random hex digits. Which product, lane and build an instance is comes from its labels, never from its name.

## What it does

A move is one **release**, and every release is a **generation**: a number given to the request as it is written and to no other request. It is made from the time and from chance, never counted up, so it does not repeat when Launchplane's record is lost and made again. `GET /requests/<id>` shows it as `generation`. The instance, the background service and the network of a data set a release makes carry it as the label `launchplane.generation`.

Whether a release is real is answered in one place, [the gate](#the-gate) on the container host: for a generation it says `none`, `committed` to one instance, or `abandoned`, and that answer is for good. A move takes one step at a time. Before every step it reads the host and the proxy, and then asks the gate, so the gate's answer is never older than the reading beside it. The gate's answer alone picks what the move does next. The routes file and the proxy's loaded route say where visitors go, and never whether the release happened. A move that has taken 50 steps and is not finished ends nothing: its request stays working and is taken up again.

| The gate answers | The lane as read | The one next action | A cancel |
| --- | --- | --- | --- |
| `none` | the routes file or the proxy names an instance of this release | Wait: that contradicts the gate, and nothing is touched on a contradiction. | is carried to the gate |
| `none` | an instance this attempt started | Check it. One that failed its check goes through the gate and is removed, and the move answers `check failed`. One that passed is switched to, by asking the gate. | is carried to the gate |
| `none` | no such instance | The lane must not be in [maintenance](maintenance.md), its routes file must be one Launchplane writes, and the proxy must run and have loaded it. If the instance receiving visitors already is this build with nothing wrong, the move finishes around it. Otherwise whatever an earlier request or attempt left goes through the gate and is removed, the data set is made ready, and a new instance is started. | is carried to the gate |
| `committed` | the instance the gate names is not on the host | Fail the request and touch nothing else. | too late |
| `committed` | the proxy does not send visitors to it yet | Start the proxy if it is not running. Wait for it to send visitors there. | too late |
| `committed` | the proxy sends visitors to it | Retire the background service of any other instance. Start the new instance's, where the product has one, and watch it. Only once it has stayed up, remove the other instances. Remove the logins no container holds, and answer `switched`. While the logins of its data set cannot be read, wait. | too late |
| `abandoned` | the routes file or the proxy names an instance of this release, or a part's release cannot be read | Wait, and touch nothing. | won |
| `abandoned` | anything of this generation is left | Remove its background service, then take its instance through the gate and remove it. Data stays. | won |
| `abandoned` | nothing of it is left | Remove the logins no container holds, where they can be read, and end as `cancelled`. | won |

- **A release always makes its own candidate.** An instance left by an earlier request, or by an earlier attempt of this request, is never switched to.
- **An instance of a release is removed in one way,** through the gate. The gate is asked about the generation that made it. If it answers that the routes file was renamed to that very instance, the instance stays, and where it is of the release being worked that release is finished as the committed one. Otherwise the gate has taken away every permission to switch to it, and it is removed. An instance an earlier release was renamed to is retired only once this release is committed to another instance and the proxy sends visitors there with the route enabled. An instance whose release cannot be read from its label, or that the routes file or the proxy names, is not removed: the move waits.
- **The proxy's loaded route is used for three things:** to say where visitors go, to wait until the proxy sends them to the committed instance before the old one is retired, and as the guard at the moment of every stop or removal.
- **After an interruption nothing is resumed.** The request is taken up again, reads the host, asks the gate, and goes on from the answer.

**How a request may end** follows the gate too:

| The gate answers | The request may end as |
| --- | --- |
| `committed` | `done` once the switch and checks finish. A confirmed failure ends the request as `failed` and frees the lane. Read `error` and check what serves before requesting a fix. On a failed public check, protected production first tries to return to the earlier build on current data. While that recovery needs a host check, the request stays open to finish it safely. |
| `abandoned` | `cancelled`, once the lane is put back. It stays `working` while the host cannot be read, on Testing or a preview for [10 minutes of tries](#known-and-not-fixed). Otherwise it ends as `failed` only when Docker refused to remove a part of the release, its instance or its background service, and the part is still there, and `error` then says that the cancel won and what could not be removed. |
| `none` | `failed`, `unchanged`, `serving` or `repaired`, and only after the gate has confirmed `none` and refused every switch of this attempt and earlier ones, also one still on its way. Before `failed` is written, the instance the release started is removed, through the gate and the guard, and a fresh reading shows it gone. A background service the move started for the instance that already serves is left: it is live work, and only a cancel takes it back. Where a server's logins could not be read then, `error` says that whether a login was left is not known. A call the host did not answer, a wait, a login list a finished move still needs, two routers for the web address, a guard that refused, or 50 steps is no failure: nothing is ended, and the request is taken up again after 5 s. Only [10 minutes of tries without an answer](#known-and-not-fixed) end it, and then an instance may be left on Testing or a preview, named in `error`. |
| no answer | nothing, however long it lasts. No ending is written. The request is taken up again after 5 s. |

| `outcome` | Status | Meaning |
| --- | --- | --- |
| `switched` | 200 | The gate says the routes file was renamed for this request's generation, and the web address points at a running instance of this build. A request taken up again after a kill answers this too, though another attempt did the rename. |
| `unchanged` | 200 | It already did, and nothing was done. |
| `serving` | 200 | The requested build serves. A prior command has no confirmed reply and is listed in `not_answered`. |
| `repaired` | 200 | It already did, and the move put something right on the lane. `did` lists what, such as an instance left by a move that failed, stopped and removed. A request that renamed the routes file never answers this. A request taken up more than once answers for all its attempts: `did` then lists what each changed, in the words of the request's events, and a request whose last attempt changed nothing still answers `repaired`. |
| `check failed` | 422 | Nothing switched. `error` has the check's error and the instance's last log lines. The instance is gone. |
| `not updated` | 422 | Only for [a release that updates](odoo.md#a-release-that-updates): nothing switched, and the lane serves from its own data again. |
| `background service failed` | 422 | Only for a product with a background service, where nothing was switched or on production after a switch: see [a move with data](data-sets.md#a-move-with-data). After a switch on Testing or a preview the request fails with the service error. |

A move does not answer success while the lane's web address does not answer a request for `/` with success: it answers `503` with the sentence the status call has for it.

`did` lists every change the move made, whatever the outcome. What it did to an instance or a background service is listed command by command, each one Docker answered as done, in the words of its line: `make`, `start`, `stop` or `remove` and the container. They come from the request's saved lines, however many attempts it took. [A command found already as asked, refused or not answered is left out](requests.md#a-command-for-a-part). A switch an earlier attempt sent with no reply, and that the routes file then showed to be that attempt's, [is listed too](requests.md#a-change-of-the-route).

`not_answered` lists each command for an instance or a background service that may have been sent and that Docker did not answer, as a sentence: `remove site-testing-4f2a may have been sent, and Docker did not answer`. A login whose making or removing got no answer is listed the same way, ending `and the database server did not answer`. Neither is in `did`. If the requested build serves and the only possible changes have unanswered commands, the outcome is `serving`. A removal whose reply was lost may have put the lane right. The card shows the same line as `may have been sent, no answer`.

A `503` means the move stopped where it was with nothing switched, the gate has confirmed that, and what the move made is gone. Its request has failed, and it is safe to ask again. A build Docker answers it does not have ends this way; a host that does not answer leaves the request working. A lane's requests are worked one at a time, and a newer one that asks for something else [cancels](requests.md#cancelling) a move whose routes file is not renamed yet: the instance it started is removed and the web address never moves.

**The check.** The proxy requests `http://<instance>:<port><health path>`, the path real traffic takes. The instance passes once it has answered with a 2xx for 3 s without a failure, and fails if it has not passed after 20 s, with the last error. A live-update port is watched beside the page and data checks and must have answered for its last 3 s when they are done. A slower one has 20 s from then. An instance of the Odoo kind must also pass [the check of its kind](odoo.md#the-check), run once inside it. The candidate of [a release that updates](odoo.md#a-release-that-updates), and no other instance, must also be the process that was started: one that has passed all of it still fails if Docker has started it again since, and `error` says how often. Before switching, the candidate must also serve a nonempty product page. Once the new route is loaded, Launchplane visits the public address. It verifies the responding route's instance header, rejects a stock nginx page and compares the page text and script and stylesheet references with the candidate. A wrong page or an unsuccessful HTTP response records `public check failed` with the committed switch and leaves the prior instance intact. The result names the responding container when the response identifies an instance on the lane. If either page cannot be read or the response lacks the instance header, the worker reads the route and probes again. Each reread counts toward the 50-step attempt limit. If the page is still unconfirmed at that limit, the request stays working for the next attempt. A bed publishing its proxy on a different address can set `LAUNCHPLANE_PUBLIC_ORIGIN`. The request still uses the lane's Host header.

**The old instance** is retired once the switch is loaded: Docker sends the image's stop signal, waits up to 30 s, then kills and removes it. A product must finish its requests in flight and exit on its stop signal. A request that needs longer than 30 s after the switch is cut off.

## Which instance receives visitors

The proxy's loaded routes are the only mark. A route sends one web address to one instance by its container name. `GET /running` gives each instance `receives_visitors_for`, and a move answers `container_receiving_visitors`.

A route is written by renaming a new routes file for the lane into place, and Traefik loads it up to 2 s later. Every change of a routes file is made by [the gate](#the-gate): no other command writes or removes one. The first line of the file, which the proxy reads as a comment, says which installation the route is: the generation and attempt that put it in place. So a route put back to the same instance is not the file that was there before. A file with no such line, or with another comment there, is a route all the same.

A routes file that is otherwise not exactly the route Launchplane writes for that web address is that lane's fault and no other lane's: the lane shows it as wrong, and a move of the lane stops and says so. Every other lane is read as before.

A move that finds the file and the loaded route disagreeing before it has switched anything waits for the proxy, or stops with where each sends the web address and the proxy's log. A proxy that cannot be asked, or a loaded route Launchplane did not write, stops the call.

No action of any call stops or removes a container the proxy's loaded routes send visitors to. That is checked on its own at the moment of the action, from the loaded routes and from no stamp or mark, and the request stays `working` and says so. A database server about to be stopped or deleted is checked the same way. While the proxy has two routers for one web address, of any lane, where those visitors go is not known, and nothing is stopped or removed. A retire has removed the route by then, and a move retires the old instance only once the proxy has loaded the switch.

### Two routers for one web address

The proxy must have one router for a web address. When it has loaded two, from a second file in the routes folder, that is a conflict, also when both send the web address to the same instance, and in whatever order the proxy lists them. Neither is taken for where visitors go.

- The lane's `condition` is `conflicting`, with one finding that names each router, the container it sends to and its status. The web address says `conflicting` with the same sentence, and has no `sends_to_container`.
- No call changes anything on that lane. A move stays `working` with the same sentence in `error`, starts, switches and removes nothing, and is taken up again every 5 s. Once the proxy has one router it goes on by itself. A retire and the maintenance calls do the same.
- Nothing puts it right by itself: remove the file Launchplane did not write.

An instance that exists and does not receive visitors is left over from a move cut short. The next move of the lane, to any build, retires it. The web address points at exactly one instance the whole time.

## The gate

The gate is the one place that answers, for a generation, `none`, `committed` or `abandoned`, and the answer is for good. Everything that settles a release is one command, run in the proxy's container while it holds a lock on the folder the routes folder is in. What it decides is kept in the folder `gate` beside the routes folder, as files named for the web address and the generation:

- **The switch proves itself.** Under the lock the staged file is finished and made durable, then the `armed` mark, and then the routes file is put in place by renaming the staged file. While a generation is armed, only that rename takes its staged file away. Armed with the staged file there is `none`. Armed with the staged file gone is `committed` to that candidate. Nothing is written after the rename, and no reply has to arrive: a command killed just after the rename, and one whose reply is lost, are answered `committed` when asked again.
- **A cancel** makes the generation `abandoned` if it has no verdict, then takes its arming away, then removes every staged file of the generation and looks that none is left. Sent again it does the same, also where the arming is already gone.
- **A discard** names the generation, the attempt and the exact candidate. In the one command it either learns that the candidate was renamed to, and the answer is `committed` to it, or it takes away the permission to switch to it, and then the candidate may be removed.
- **A fence** confirms `none` and refuses every switch and every edit of an attempt up to a number, also one still on its way.
- **An edit** is every change of a route that is no release: into [maintenance](maintenance.md), out of it, and the removal by a [retire](retiring-a-lane.md). It names the generation and attempt of its request and the routes file exactly as that request read it. Under the lock it is made only if no fence has reached that attempt and the file is still exactly that one. The new file is staged in the gate's folder, apart from every candidate of a release, and renamed into place; a removal removes the file. It answers `done`, `already` when the file is the one wanted, or `lost` when it changed nothing. On `lost` the request reads its lane again and decides again. An edit gives its generation no verdict and takes nothing from a release.
- **Asking** for a generation's verdict changes nothing on the host, also where nothing was ever kept.
- **A route that is not a file,** such as a folder of that name, is refused before anything is staged: the command fails, and the generation keeps no verdict.

Every command but an edit answers with the verdict as it then holds. Whatever takes permission away keeps the revocation first, then removes the arming, then the staged file, and a command cut short and sent again goes in the same order. A command sent again returns the first verdict and stages nothing. A generation with a verdict is never renamed for again, a discarded candidate is never armed again, and another candidate is armed only by a later attempt.

A file that cannot be looked for is never taken as absent: the command then fails, and its sender has no answer, which is not `none`. A path named `gate` that is there and is no folder gives no answer either.

The gate is a command in the proxy's container, so a move starts a proxy that is absent or stopped before it asks the gate anything.

Nothing is decided inside Launchplane, so a second Launchplane process, and the call that cancels while a worker is at work, are held off by the same lock as the worker. The lock is held for the one command only. Making and checking a candidate never holds it.

**Where the evidence is kept, and for how long.** The folder `gate` is not removed when a lane is retired, and a later release of the lane changes nothing in an earlier generation's files. Nothing removes them yet, and a reading of the routes takes none of them off the host. A generation's files are safe to remove once its request has ended in the record and no command for it can still arrive: no Launchplane process is working it, and no command for it is left running in the proxy's container, which a restart of that container ends.

## The proxy

Traefik runs on the container host as `launchplane-proxy`. It publishes HTTPS on 443 through `launchplane-proxy-outside` with a locally presented certificate. Outside proxies keep the lane hostname in `Host` and skip origin certificate verification for that upstream. Traefik forwards to the application and events listeners on the private `launchplane-lanes` network. Launchplane refuses to start an instance while that network lets attached containers reach out. Retire the lanes and remove the proxy before recreating a network that fails this check.

An administrator can set the Testing or Website address on a
product. Use an HTTPS DNS name unique to that lane. The next move installs it
beside the internal name. A testing refresh that switches an instance also
applies the setting. Clear the field and move the lane to remove the address.
Production address changes appear in the release review and travel through the
gated release path. A build rollback keeps the serving address. Point DNS and the
outside proxy to the lane separately. Configure the outside proxy to pass the
original Host through to the lane proxy, including on WebSocket requests.
It must reach the server over IPv4 from a private address and write its visitor's
address last in `X-Forwarded-For`. The proxy believes that header only from private
networks and adds nothing to it, so a site sees the visitor and not the door. It
doesn't listen on IPv6, where Docker would make any caller look private.
It drops every header whose name has an underscore, because some web servers take
that for a hyphen.
Launchplane verifies the responding page through the lane proxy with that Host
and links to the address once the route is loaded. Before downgrading Launchplane to a version
that expects single-host routes, clear the extra addresses through lane moves.

Previews answer under their product's own preview address, kept on the product as
**Previews**. With `https://shop-preview.example.com` there, preview 17 answers at
`https://pr-17.shop-preview.example.com`. The next move of a preview installs it
beside the internal name. Every product already has this address, its wildcard
name and its certificate at the outside proxy. When a product's previews move to
Launchplane, make one change there: point the existing wildcard at the server that
holds them, and pass the original Host through. Previews still open on the old
server stop answering at that moment, so close them or let them finish first. To
undo it, point the wildcard back. Keep a product's previews on one server. Anyone
who has the address can open a preview, as on Testing. A product without the
address has previews on their internal names only.

- Routes are one file per lane, such as `testing.test-bed-site.test.yml`, in the folder `routes` of the volume `launchplane-proxy-routes`. Retiring a lane deletes its file.
- The gate's folder `gate` is beside `routes` in the same volume, so the gate's rename stays inside one file system. Reading where visitors go fetches the folder `routes` and nothing else, also while the proxy is stopped.
- The proxy's container makes the folder `routes` before it starts Traefik, which watches no folder that is missing when it starts. Its log then begins with `'sh' is not a Traefik command: assuming shell execution`.
- Traefik's API listens on `127.0.0.1:8080` inside its container only. Launchplane asks it by running `wget` inside the proxy container. No new port is opened.
- Its restart policy is `always`.

### Put the lane proxy in front of a serving site

Rehearse on a disposable host. A Live cut needs the Director's window. The
host operator runs the preparation with the current Docker ID, the registered
production address and the names read from the host. For a Swarm service give the service's
name as `web`, not the name of its container, which changes. The ingress and the
web container must already share an attachable overlay. Only this site's
containers and the ingress may run on it, because Launchplane's proxy takes a
visitor's address from anything there. `stage` and `check` refuse and name any
other. Give every rule name
shown for this site by the ingress's existing Traefik API, including its events rule if
it has a separate WebSocket listener. Set `"events": false` if the web listener
handles all paths. If the old rules have different TLS settings, middleware
or path policies, the ingress operator must preserve those in the override.

```json
{
  "product": "example",
  "docker_id": "ID from docker info --format '{{.ID}}'",
  "address": "https://site.example.invalid",
  "web": "example-web",
  "ingress": "legacy-traefik",
  "routers": ["example@file", "example-events@file"],
  "overlay": "legacy-ingress"
}
```

1. Run `uv run python -m launchplane.prepare_serving_route stage site.json > launchplane-example.yml`
   on the assigned host, with the output outside the watched ingress directory.
   The script stages and privately checks the ordinary route. A second run
   verifies the same staging. If it refuses, keep serving the old route.
2. In the approved window the ingress operator atomically moves that file into
   the watched directory. Check sign-in, uploads, WebSockets and the address
   recorded by the application from the outside while the old site serves.
3. Run `uv run python -m launchplane.prepare_serving_route check site.json --worker-origin https://ASSIGNED-HOST`
   before handing off. Use the worker's actual HTTPS origin on port 443. The
   check requires the Launchplane instance header there and at the visitor
   address.
4. Before takeover, remove the same override file to undo the cut and check
   the legacy path from outside. Once takeover starts, leave the override in
   place and use Launchplane's release recovery.

### Proxy updates

The proxy is part of the server, and Launchplane keeps it up to date like the server's other security updates ([Chris, December 30, 2026](https://github.com/cbusillo/direction/issues/194#issuecomment-8243587597)). Between 2:00 and 5:00 AM ET it replaces a proxy whose version or any other setting differs from the one it would make today, one server at a time. Visitors notice a second or two.

1. Servers without a site in use go first.
2. A live server follows once the same proxy has run for a day on one of those that carries sites. With no such server, live ones keep their proxy.
3. A live server's first update waits for the Director's yes under **Needs you**. It is asked once for each server.
4. An update waits while anything works on the server, and on a live server while one of its addresses doesn't answer.

A major version of Traefik never gets this far without the Director. Renovate offers it as a draft pull request of its own, to try on a throwaway server and merge after his yes. Small versions go on meanwhile.

After each update Launchplane checks that every route is loaded, that each public name still answers, and that a bot's port 8787 does. If not, the old proxy comes back by itself. After one that can't start, the old one is back within about five seconds. One that starts but doesn't serve an address is away for up to about 15. Discord gets a message, and that server keeps the old proxy until Launchplane brings a different one. To try the same one again, remove `launchplane-proxy-failed` from the server. Its log says what was wrong: `docker logs launchplane-proxy-failed`. The worker's log names the address that didn't answer, or the exit code of a proxy that stopped, and the new proxy's last lines.

A server that can't be reached is caught up on a later night. **Hosts** shows the version each server runs.

A proxy that another one passes visitors to keeps its local port and its shared network. If the server or Launchplane stops halfway, the old proxy serves again and the update is tried another time. If only the connection between them breaks in the second between stopping one and starting the other, the sites there stay away until it is back.

Launchplane isn't connected to its own server. There, Launchplane's own update replaces the proxy, just before it opens the door again, so people see Back soon and nothing else. The version that is already running does it and brings its own proxy, so that server's proxy is normally one Launchplane update behind. If the new one doesn't work, the old one comes back, the update still finishes and Discord gets a message.

### Shut the old tool out

A tool that ran the site before keeps treating it as its own. It can deploy the old copy, tell the Client that a release
shipped, and turn the old scheduled jobs back on. Do this at the start of the hour in which the site moves, before anything
on the server changes.

1. Hold the site's releases in the old tool. No release or hotfix may still wait for the Client's answer there, so settle
   those before the day.
2. Take the old tool's SSH key out of the server's `authorized_keys`, and keep that line in a private file. Without the key
   the tool can't start a deploy, a rollback or a scheduled job there. Check that the server refuses the key and still
   accepts the host operator's.
3. What the tool had already started keeps running. Wait until none of its sessions or jobs is left on the server.

From here until the new site runs them, nobody runs the site's scheduled jobs. If the move can't finish the same day, call it
off. To call it off, first cancel the release here, so it can't start later. Have the old site running as it did before, with
any swap undone. Then put the line back, and end the hold last. Never put it back once Launchplane has switched the address.

Before the day, end every cleanup that could delete the build the site runs or the one before it, on the server and in the
registry. **Go back** fetches a build the server no longer has, so the registry must keep it. Leave the site in the old
tool's records while a cleanup still asks that tool what to keep.

### Take over a plain website

**A first move that copies a lot of data can send one false alarm.** An Odoo site or a website with its own database is on
Back soon while its data is copied. If that takes longer than about 17 minutes, the Director gets "X has been on Back soon
since T. Needs an agent.", and "X is back." once it serves again. Launchplane can't tell a long planned copy from one that
is stuck. Tell the Director before the move, and follow the move itself.

A website with its own database [moves with its data](copying.md#take-over-a-website-with-its-own-database).
One with no database needs no copy and no pause. Its takeover is an ordinary first production
release, made while the old site's route already serves.

1. Declare its [private settings](../README.md#move-production-settings) and have the host operator place the files.
2. In the hour of the move, [shut the old tool out](#shut-the-old-tool-out).
   Then put the lane proxy in front of the old site, as above, with `web_port`, `health` and `"events": false`
   for its own listener. Rerun `stage` if someone changes the staged route.
3. Register the site as **Live**, the default for a site already in use, with **Host** set to the production server.
   Set the public production address, and any `production_alias`, exactly as staged. Then an administrator posts
   `{"sizing": null}` to `/lanes/<product>/production/settings`. That records where production runs, and nothing
   moves it afterward, so check **Host** first.
4. Assign Testing to another server, because `stage` refuses one that already has a lane. Put the build the old site runs
   there: post `{"run": <number>}` to `/lanes/<product>/testing/move`. Once Testing runs it, request the release with
   `{"run": <number>, "release_changes": "<what changes>"}` to the same address.

Compare the old container's variable names with `production_settings` first. Launchplane refuses a declared file that is
missing. It cannot know about a variable nobody declared, and the page can pass its check while the forms fail.

GitHub keeps a run's publishing manifest for 90 days by default. After that Launchplane cannot verify the run. For an
older build, leave `publisher` out of the description until the takeover is done and send
`"build": "<image>@<digest>"` in place of `run`. Launchplane signs in to the registry only for a run, so have the host
operator pull a private image on the Testing server first. After adding `publisher`, start the next release through the
API too. The site page cannot tell what changed since a build it never saw a run for.

A production host without `uv` can run `stage` and `check` from Launchplane's own image:

```sh
docker run --rm -i --user 0 --network host \
  -v /var/run/docker.sock:/var/run/docker.sock -v /usr/bin/docker:/usr/local/bin/docker:ro \
  --entrypoint /venv/bin/python LAUNCHPLANE_IMAGE \
  -m launchplane.prepare_serving_route stage /dev/stdin < site.json
```

The review holds the old site's exact route and build. If either changes, request a new review. The old site must be one
container on the production host, or a Swarm service that runs one there. Launchplane refuses one that keeps files in a
writable mount, because the new site would start without them.

The old container never stops. The worker starts and checks the new one beside it, then switches the route. If the
public check fails and the old site still answers, the route goes straight back to it. The release can then be requested
again.

After a good takeover the old container still runs without visitors. In an emergency the operator can take the
override file out of the ingress to lead the address straight to it. Hold releases until the file is back, because
Launchplane does not manage what visitors reach meanwhile. Send one form after each change. Remove the old container
once the Client is happy. The next release can roll back to the build taken over.

### Keep a second production name

Set `production_alias` in the product description to one lowercase DNS name,
for example `"production_alias": "staff.example.net"`. Launchplane
checks both names once they are saved. The first one alone decides whether the
site is up. Point the alias proxy at the production
server's own address on 443, preserving the incoming Host and WebSocket
upgrades. Register the exact sign-in callback on that name. Change both names together in a release review.
A rollback or settings change keeps the serving names. An older Launchplane cannot
read a route with an alias and will refuse to manage it.

For takeover, put the same `production_alias` in the private `site.json` used
for staging. Before step 2 above, add an exact router to the staged override
for the old guest proxy. Read the old alias web and WebSocket priorities.
Choose a higher priority for this router. The example assumes both names
have the same TLS and middleware policy. Preserve the alias policy separately
if it differs.

```sh
jq -e --slurpfile site site.json --argjson priority 500 '
  ($site[0].production_alias // error("missing production_alias")) as $alias
  | .http.routers |= (to_entries[0] as $public
    | .[$public.key + "-alias"] = ($public.value
      | .rule = "Host(`\($alias)`)"
      | .priority = $priority))
' launchplane-example.yml > both.yml
```

Install `both.yml` as the one override in step 2. Check that both names return
the same instance header and serve WebSockets. With public DNS unavailable to
the test browser, sign in through the alias and check the return stays on it.
The public check still needs the public site. When the old guest proxy leaves,
the same two names reach the lane proxy directly.

## Known and not fixed

- **A slow reader can lose the end of a large download when the old instance stops.** Measured: a 24 MiB download read at 1.8 MB/s across a move lost its last 2.4 to 2.9 MB in 4 of 4 runs. Comes back if a real product kind shows it.
- **Asking for the old build while its instance is still stopping answers `check failed` for a good build.** Confirmed once, after a kill during retirement. Asking again works, and the web address never moves.
- **Container names are 48 random bits and are not checked against names a route already points at.** A clash with a route to an instance that no longer exists would send that web address's visitors to the new instance before its check. Comes back if names get shorter.
- **A move does not repair a route the proxy reports as disabled or with a warning.** Retiring the lane and moving it again rewrites the route.
- **What a request did across attempts is sorted by how each told line begins.** A request taken up more than once lists as changes the lines of its events that do not begin as a wait, a check, a watch, a log read or a mark at the gate. A change of the route, a command for an instance or a background service, and a login made or removed are the exceptions: each has its own line, which says whether the request made it.
- **Two routers on another lane's web address can stop a retire after its route is removed.** The retire removes its lane's route first, and the guard then refuses to remove any container while any web address has two routers. That lane has lost its visitors, and its retire stays `working` until the other lane has one router.
- **A second router that appears between a move's last reading and its rename does not stop that rename.** The move finds the conflict at its next reading and holds from there, with the routes file already renamed.
- **A router Launchplane cannot make sense of hides a conflict.** A second router for a web address whose target is on another port, or is not an instance, makes the whole reading of the proxy fail: `/running` answers `503` with why, and does not name the two routers.
- **Only a move's cancel is decided at the gate.** A retire and beginning or ending maintenance change the route through the gate, and are cancelled as before, by a mark in the record their worker reads between actions.
- **The gate does not know whose turn a lane is.** It refuses a switch after a cancel of its generation, after its candidate was discarded, and after its attempt was fenced. A worker that lost its lane's turn, and whose attempt nobody has fenced, can still switch, or edit a route that is still exactly as it read it.
- **A routes file changed by hand between a move's planning and its switch is overwritten.** The switch does not compare the route the move read, as an edit does.
- **A change of only the newlines at the end of a routes file is not seen by an edit.** The gate compares the file without them.
- **A gate command waits for the lock for as long as something holds it.** Docker's client gives up after 5 s, and the caller then has no answer: the request stays working and is taken up again. Only a test holds the lock for long.
- **What the gate keeps is never cleaned up.** Each release leaves one or two small files in the folder `gate`, also after its lane is retired. A gate command looks through the whole folder: with 3,188 files a verdict took 0.15 s on the host, 0.1 s more than a command that does nothing.
- **Two gate commands of one Launchplane go one after the other,** by a lock in the process that also keeps a reading of the routes folder from finding a file half put in place. A cancel so waits behind a switch that is waiting for the host's lock.
- **A production release that an error Launchplane doesn't know stops while the site is on the back soon page is tried once more at once.** If that fails too, the release ends as `failed` with the site closed, and its lane is free for a hotfix or another release. The notice of every failed release and key change that closed its site says so, since when, and that it needs an agent. It is sent once a check has seen the page, or after three minutes without a check or while another release already waits, from what is saved, so a restart of the worker doesn't lose it. A restart of the website has no second try and no such notice.
- **A request whose every try ends without the host's answer for 10 minutes ends as `failed`.** When a command is what Docker stays silent about, each try takes 15 minutes, so that request ends after up to 30. `error` names the step, the server and anything that could not be cleaned up, and the request can be asked for again. While that server's secrets can't be read, `error` shows only that Docker gave no answer. Until then it stays `working` and is taken up again every 5 s. It stays `working` until the host answers where the gate does not answer, the switch was made, or the back soon page is on, and on production also where the clean-up or a cancel is unfinished. So does a wait for something that was read as unknown, such as a database's logins or an image that could not be fetched.
- **A routes file or a proxy that names an instance of a release the gate has not committed is waited on for good.** Nothing puts that right by itself.
- **Untried:** HTTPS, long-lived connections, two Launchplane processes at once.

## Measured

- A move from one build to another: 6.2 to 6.4 s. Asking again for a finished move: 0.07 s.
- Five test-bed tests, run three times under a request loop: no request failed.
- Changing one lane's routes file while a second lane's stayed: 120 changes, about 9,300 requests, none failed at the proxy. Each change loaded in 0.64 to 2.27 s. Two requests failed in the Mac's lookup of `docker-lp-scratch.shiny`, before reaching the proxy.
- After `docker restart launchplane-proxy` the lane's web address answered again within 115 ms with the same route.
- Caddy 2.11.9 was tried first. Reloading its routes dropped 3 of 3,407 requests over 30 switches; Traefik dropped 0 of 3,426.
- On November 18, the 111 cases of `tests/test_bed_interruptions.py`, each a move held at one point and interrupted one way, passed in 35 minutes. No probe of a web address failed in any of them, and the lane beside was never touched.
- A cancel sent while a release was held just after its rename was answered `409` while the old build still answered visitors.
- On November 19, all 139 test-bed tests passed in 50 min 7 s, the four of `tests/test_bed_host_answers.py` in 2 min 47 s.
- A repaired background service whose move waited on a refused login read kept one container and wrote 41 beats in 8 s. The request was taken up again every 5 s and ended `done` within 8 s of the read answering.
- A second routes file made the lane `conflicting` within 5 s. A move asked then stayed `working`, and ended `switched` within 25 s of the file being removed.
- On November 20, with 3,174 files in the folder `gate` and none removed: a reading of the routes transferred 8 KiB where it had transferred 3.1 MB, and `/running` answered in 0.37 to 0.49 s where it had taken 0.78 s. Every lane answered after the routes files were moved into `routes`. Ten releases of one lane took the folder from 3,175 to 3,186 files. A switch and a cancel sent twice more for the first of those releases, and for a release cancelled after them, each got the first answer again, `committed` to the same instance and `abandoned`, and changed no file.
- The Docker SDK over the certificate connection gave everything the move needed. Nothing was missing that a container manager such as Dokploy would have given.

## On the test bed

Use the [assigned bed settings](what-is-running.md#choosing-the-test-bed). The probes run inside the installed Odoo web and worker processes. They pause selected calls or drop replies and use the existing gate on scratch. Each request is admitted over HTTP and read through its Location. A kill targets the selected Odoo process while visitors continue to use the proxy. The suite checks the web and worker independently.

```sh
LAUNCHPLANE_EXECUTOR_PROOF=1 uv run pytest -v \
  tests/test_bed_move.py tests/test_bed_interruptions.py tests/test_bed_host_answers.py \
  tests/test_bed_odoo_executor.py tests/test_bed_gate.py
```

The interruption matrix covers the waiting place, candidate creation, check, rename, proxy reload, background service handoff, retirement and saved result. It races cancel on both sides of the rename and counts actual route renames from scratch. An independent visitor reads the serving build throughout. The ledger lane supplies the same evidence while holding data and a second writer.

`tests/test_bed_odoo.py` covers seeded and virgin Odoo lanes and interrupted first start. `tests/test_bed_tk_update.py` exercises the two recorded builds and the two website-bootstrap fixtures. Run both using the Odoo probe and recorded publisher. The latter watch damages the candidate alone, confirms that the original keeps its attachment and writes, then verifies the update runs before the new site first starts. The [size watch](https://github.com/cbusillo/launchplane-next/issues/191) reports visitor downtime from the proxy and an independent caller.
