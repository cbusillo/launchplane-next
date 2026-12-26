# What is running

`GET /running` answers what is on the container host, where the proxy sends each web address, and what Launchplane observes for each lane at the moment of asking. The Odoo Lanes list reads the same host when refreshed.

Inventory and lane operations share the same host reading and [lane judgement](data-sets.md#the-judgement-on-a-lane).

## Status in Odoo

Sign in to Odoo and open the Lanes list at `/odoo/launchplane-lanes`. Refresh to read the host again. A Client sees host resources whose generation belongs to a request for one of their product records. For an older unmarked volume, the stamped network and successful creation records must identify the same registration, data set and volume, and Docker’s creation time must agree. Reassigning that record transfers visibility. Registering its former name creates a separate identity. Staff see all lanes, including marks that have yet to be registered. A canonical address that is still routed keeps its lane visible even after the web container is gone. Serving build is filled only when the product’s configured health path answers successfully through that address and its target is the confirmed running web instance of the lane. For a protected root, the route must identify the instance, its 401 or 403 must agree with the candidate, and the routed health response must match the candidate’s. A responding route with an unconfirmed build leaves Serving build empty. If the registration has been deleted, staff can still see a serving build when its original request identifies the successful check for that exact container and the route still passes it. The list also shows condition, current work and the last move result. A good serving build can appear beside a failed move. Open a lane for its problems. Instances and Data Sets show the host resources of the visible products.

For the JSON inventory at `GET /running`, use a signed-in browser or an authorized Odoo bearer with the `launchplane` scope. The README watch issues its own temporary scoped bearer. An anonymous read returns 401. When the control database is stopped, Odoo returns 503 and an error. A scratch timeout also returns 503.

## Site performance

Administrators can open a Live product to see its last complete five minutes and the worst five minutes of each Eastern day in the last seven days. The list below shows the individual readings. The page reads Launchplane's database. A separate thread per host in the lane worker samples the serving containers every 30 seconds, outside the availability check and alert loop.

For Odoo sites, response time adds SQL time to the rest of the time Odoo reports. It excludes work in the browser. “Worst” ranks intervals by total seconds beyond two seconds per request, then by server errors, logged errors and average response time. HTTP 4xx, HTTP 5xx and logged application errors are separate counts. A failed RPC can return HTTP 200. An error can produce more than one log entry. A request appears only when it finishes. Held requests can leave an empty interval and a killed worker can lose the timing entirely.

CPU means average cores used. Memory is the largest working set sampled in the interval, excluding inactive file cache. A second number after a slash is the web, database or job container's memory limit when the Docker sample confirms it. These are observations, not reservations. A peak can fall between samples. Plain websites have container measurements only.

An incomplete interval means measurements were missed, a container changed, the log could not be read or its five minutes exceeded 20,000 lines or 8 MiB. A gap does not establish an outage. The summary says when readings stopped. The collector keeps numbers, not log lines, visitor addresses, request targets, session identifiers or error messages. It does not change the site's own Docker log policy.

## Labels

Only containers carrying `launchplane.product` are Launchplane's. Any other container on the host is not shown. Labels are set when a container is made and cannot change.

| Label | Value |
| --- | --- |
| `launchplane.product` | the product's name |
| `launchplane.lane` | `production`, `testing`, or the preview's name |
| `launchplane.build` | the build it runs |
| `launchplane.part` | `web`, `update`, `background-service` or `database`; a container without it is `web`. `update` is [the build run once to update a copy](odoo.md#a-release-that-updates) |
| `launchplane.data-set` | the data set it runs against or belongs to |
| `launchplane.instance` | on a background service, the container of its instance's web part |
| `launchplane.generation` | on a web part, a background service and a data set's network, the generation of the [release](the-move.md#what-it-does) that made it. One that is not a generation makes that part wrong, and nothing else. |
| `launchplane.secret-variables` | on a web part, background service or database server given a secret, the environment variables that hold one, separated by commas |

Data set networks and volumes carry the product, lane and data set labels too.

## The answer

`200` means the host was read. An empty list means nothing marked is on it.

| Field | Each entry has |
| --- | --- |
| `instances` | `product`, `lane`, `build`, `container`, `state`, `networks`, `mounts`, `data_set`, `generation`, `other_image`, `is_update`, `receives_visitors_for`. An instance is its web part, or with `is_update` the build run once to update a copy, which is no web part: it is on its data set's network alone and never receives visitors. `other_image` is `null` unless [it runs another image than its build's digest](odoo.md#a-build-is-a-publishing-run). A missing lane or build label is `null`. |
| `background_services` | `product`, `lane`, `build`, `container`, `state`, `networks`, `mounts`, `data_set`, `instance`, and `running_for_seconds` by Docker's clock, `null` unless it is running and not restarting or paused. |
| `data_sets` | `product`, `lane`, `data_set`, `networks` (each `name` and `is_quiet`), `volumes` (names, of the database), `files` (names, of [the files volume](odoo.md#the-data-set)) and `databases` (each `container`, `state`, `networks`, `mounts`, `accepts_connections`, `exit_code`, `image`, `unheld_logins`). An empty list is a missing part and two are two. For [a copy](copying.md#standalone-copies) also `copy_of`, `generation` and `copies`. |
| `networks` | every network on the host, with `name` and `is_quiet`. |
| `web_addresses` | `web_address` (the internal name), `public_host` (the loaded visitor hostname, if configured), `product`, `lane`, `sends_to_container`, `answers`, `shows_back_soon_page`, `error`, `says` and `standing`. |
| `lanes` | the judgement on each lane: see [the judgement on a lane](data-sets.md#the-judgement-on-a-lane). |
| `requests` | every [request](requests.md) that has not ended, as `GET /requests` gives it. |
| `cancels` | every request that ended in the last 10 minutes and had a cancel asked of it, however it ended, or was replaced by a newer request. |
| `read_at` | the moment the host was asked. |

- `mounts` lists everything a container has mounted, each with `source` (a volume's name, or a folder of the host) and `path`.
- `receives_visitors_for` is the web address whose visitors the proxy sends to the instance, or `null`.
- `accepts_connections` is asked at that moment of every running database server, and is `null` for one that is not running.
- `unheld_logins` lists the [logins](data-sets.md#logins) on a server that accepts connections which no container on the host holds. It is `{"asked": "…", "why": "…"}` when the server was asked and could not tell, and `null` for a server that does not accept connections, which was not asked. An empty list is a server that was read and has none.
- `exit_code` is the code a stopped database server exited with, and `null` while it is not stopped. `0` is a clean stop. `image` is the image the server runs.
- `sends_to_container` names the loaded route's destination. Launchplane also visits the public address. An address that serves a page has `answers: true`, even if the page is wrong or its build cannot be identified. An older port-80 route may answer without the instance header. The next move installs that header. An unanswered visit shows `not yet confirmed`. A check left incomplete by the inventory deadline shows `not checked yet` on the address, with an unread standing and `answers: null`. An HTTP error or a stopped proxy gives `false`. The lane findings explain the observation.
- A web address of a lane in [maintenance](maintenance.md) has `sends_to_container` `launchplane-back-soon` and `answers` `false`. `shows_back_soon_page` is `true` while the back soon page's container runs.
- While the proxy is not running every web address has `sends_to_container` `null`, and `error` says the proxy is not running. Each lane's judgement agrees: no instance receives visitors, because the proxy is not running. A stopped proxy leaves maintenance unconfirmed. Its route file still identifies the intended destination.
- `state` is Launchplane's word: `running`, `paused`, `restarting`, or `stopped` for Docker's `created`, `exited`, `dead` and `removing`.

`503` with `error` means the host or the proxy could not be read, an answer did not have the expected shape, or Docker refused a question about a container it had just listed during three reads in a row. The error carries the real cause. It never answers "nothing is running".

## One reading

Each step reads the parts of the host it needs. The status call makes one pass for its answer. Launchplane also reads container secrets to clean its answers and logs.

| What is read | Who asks for it |
| --- | --- |
| The routes files, the routes the proxy has loaded, and whether the proxy and the back soon page run. | every call |
| The marked containers, each described once, the marked volumes and every network. The secrets and the database login each container holds come from that same list. | a move, a retire and a maintenance call for their own lane only; the status call for every lane. Ending maintenance on a lane that is not in maintenance reads no part of the lane. |
| Whether each running database server that was listed accepts connections, and its logins. | the same calls, for the same lanes |
| Whether each web address the proxy sends to a product answers. | the status call for every one, and a move for its own lane's |

A call for one lane lists only that lane's containers, so a container of another lane that Launchplane cannot read does not stop it. The status call reads every lane and answers `503` over it.

No answer and no log line repeats a secret a container holds: see [no secret leaves Launchplane](data-sets.md#no-secret-leaves-launchplane). A `503` without `read_at` means Launchplane could not read the secrets and made no answer.

Anything asked of the host has one of four answers: what is there, nothing there, could not be read, or conflicting. What could not be read is shown as `could not be read` with what was asked and the reason. When two parts conflict, the lane shows `conflicting` and names both. See [two routers](the-move.md#two-routers-for-one-web-address) and [logins](data-sets.md#logins).

## Refreshing status

Refresh the Odoo list to read the host again. The Lanes view shows the latest move result beside the verified serving build. The request API shows individual attempts and host actions.

Each web worker checks history against short-lived redaction fingerprints scoped to the viewer and host. A slow refresh keeps the last verified version of the history available in that worker. The worker withholds unverified free-form details and keeps the request's identity and queue information.

## Known and not fixed

- **The inventory reads containers and routes at two moments**, so during a switch it can show the retired instance and no instance receiving visitors for one read.
- **A start can be between making a login and making its container.** The inventory can find that login held by no container while the move is under way. Login removal reads the server before containers to preserve that login.
- **A container that Docker keeps refusing to describe stops every call.** Every answer is cleaned of the secrets containers hold, so each call first describes every container, and answers `503` when one cannot be described.

## Measured

- Listing the instances takes about 1 ms, reading the proxy's routes about 30 ms, and asking one web address through the proxy about 30 ms.
- On bed 1, `/running` checked 34 routed web addresses in an inventory of 85 containers. Each visit keeps its 2 s timeout. Up to four visits run at once. The inventory’s 15 s budget covers scratch, request reads and website checks. When it expires, the call answers `503` and can be retried. The Client bed test allows 20 s end to end for an authenticated inventory with recent request history.
- During a move, a poll every 0.2 s saw the second instance at 0.5 s and the web address pass to it at 5.8 s, so a poll a second shows each stage.
- Reaching Docker over TLS with a 5 s limit: an unreachable host answers in 5.0 s with `Connection to docker-lp-scratch.shiny timed out`, and a stopped Docker at once with `Connection refused`. Over SSH the real error was lost or no answer came within 120 s, so TLS is used.

## How Launchplane reaches the host

The application uses the Docker SDK over mutual TLS with recorded attachments. `LAUNCHPLANE_DEFAULT_HOST` names the attachment for lanes without a host assignment. The web credential can check the listener's identity and availability. A private control host reader supplies the web process with inventory and redaction fingerprints over a Unix socket. The reader checks the caller's recorded request and Launchplane authentication before carrying a cancellation or give-up to the gate. The executor and control host reader keep the Docker executor key in their own mounts.

`./scripts/deploy-control` provisions passwords for a fresh control bed. The test setup command prepares and verifies its paired attachment. Deployment waits up to 60 seconds for another control data operation to finish. The deploy command keeps the installed `.env` settings, private credentials and control data. Existing installs use the [offline upgrade](../README.md#upgrade-the-installed-control-site).

### Attached hosts on throwaway beds

Use `./scripts/prepare-bed-host CONTROL_HELPER SCRATCH_HELPER NAME SCRATCH_ADDRESS CLIENT_DAYS [SERVER_DAYS]` to prepare an assigned scratch host. The helper sets up HAProxy on port 2396 to authenticate the attachment and forward Docker API calls to the local socket. The control administrator runs `./upgrade-offline --guard python3 host_access.py attach NAME` from the installed control directory. That command records the attachment in Odoo and authorizes activation on the control host. The timer verifies both roles before making access available. Assign the host to a product before its first lane request. Existing lanes keep their recorded host.

From the installed directory on control, run `./upgrade-offline --guard python3 host_access.py revoke NAME GENERATION` to revoke a client credential generation. The current generation is the directory named by `tls/hosts/NAME/current`. Revocations run one at a time on each host and wait for renewal. Before cutting off the current credential, control delivers pending revocations for other generations. If the current credential is already denied, another still-trusted generation can deliver its own denial. Other hosts can renew independently. If the named generation becomes current while the command waits, it stops before revoking it. Repeat the command to revoke it and cut off access. Control records the revocation before delivering its leaf fingerprints to scratch. Scratch adds them to HAProxy's denial list and restarts the listener, closing existing Docker API calls. The command waits for enforcement and reports “revocation pending” on timeout. The Hosts card shows the pending revocation while the timer retries. Docker keeps running. Revoking the current generation cuts off control's access to that host.

The Hosts card reads Docker and shows the earlier expiry of the client certificate and the server certificate presented by the Docker API endpoint. It reports the check time, visible products and any part that failed or could not be read. Unregistered products are visible to operators. An administrator also sees renewal failures and when to act. Request history remains available if a product host is unreachable. When some hosts answer, `/running` includes their inventory and reports the other failures in `host_errors`.

The timers renew the web and executor client certificates and the server certificate, including their issuers. Home and Hosts warn if renewal fails, a client certificate is due for renewal, or the server certificate or its issuer has three days left. Refreshing Home clears the warning once the check passes. The Hosts card shows the effective expiry and the server issuer's own expiry. Before showing Healthy, it checks the host, the lane worker and the last renewal result. Normal deployment checks the HAProxy configuration before loading it.

Control keeps one directory per client generation. Both Odoo roles must connect with the replacement before control marks the old generation retired. Scratch checks its denial list first, so a later delivery of an earlier CA bundle leaves denied keys refused. Control exchanges certificate files through a temporary Docker container. Scratch preparation provisions its image. If Docker prunes the image, the next exchange pulls it again or the card names the image Docker could not pull.

Scratch keeps the server key private. It publishes a replacement issuer when the current certificate has ten days left and waits for control to confirm the exact issuer bundle it installed. Scratch switches on confirmation and keeps the old key through the listener reload. Update control before preparing scratch. If contact fails, restore it before expiry. Preparation accepts server lifetimes from ten through thirty days. Control copies the published issuers on each renewal check. On an assigned bed, run `systemctl start launchplane-host-renewal.service` on control to check immediately. To investigate a failure, read the host card and the journal for that service on control or `launchplane-host-trust.service` on scratch.

HAProxy reloads gracefully during routine renewal, and Docker keeps running. Fresh calls using a retired credential are refused. Existing calls can finish for up to 30 minutes. A standalone Docker daemon restart can refuse visitor connections. The bed test records the refusals and longest observed interruption for each site. To check the Launchplane site from outside control, use `/web/health?db_server_status=1` with a request timeout.

## Choosing the test bed

Use the shell helpers, URLs and credentials supplied by the person who assigned the throwaway bed. Use the same control and scratch pair throughout the watch.

Use the booked group runner for a new qualification or a focused Studio proof. It dials the address Proxmox reports for each guest. For a manually assigned bed from the standalone `bed-up` helper, the allocator waits for DNS to confirm that same guest address before writing the shell helper. Retire those manual pairs with `bed-down`.

Product lanes on scratch answer on HTTPS port 443. A direct request to the bed keeps the lane hostname in `Host` and accepts the bed proxy's locally presented certificate. The control site keeps its separate listener.

Run `./scripts/deploy-control` from the checkout to deploy its tracked source to that control. The command prints the serving container names. The standard port is 8701. The control hostnames are `launchplane.shiny` for bed 1, `launchplane-2.shiny` for bed 2, `lp-tb300.shiny` for bed 300 and `lp-tb302.shiny` for bed 302. If the port is bound to loopback, use the Odoo watch or forward it through the assigned helper. For example, run `lp-control-2 -N -L 127.0.0.1:18701:127.0.0.1:8701` in a separate shell and give the tests `http://127.0.0.1:18701`.

With the assigned control URL and shell settings exported, run the checker's assigned split from the checkout:

```sh
./scripts/setup-bed-tests -- uv run pytest @bed-1.args -v --durations=0 --tb=short
```

The command deploys with the executor and first-start probes, prepares the people test site, and obtains a temporary bearer. It checks the pinned TK fixture images on scratch and fetches any missing images with the existing read-only registry credential. Set `LAUNCHPLANE_BED_REGISTRY_ENV` to that file in place, or use `deploy/odoo/private/registry.env` in the checkout. The temporary Docker auth file stays on control and is removed after the pull. Export mode keeps the bearer in an operator-only file. Each process using the bed HTTP helpers verifies both guests before using a mapped address. The generated exports read the bearer file, and `--revoke` removes the key and file. Apply the exports with shell tracing off.

```sh
bed_settings=$(./scripts/setup-bed-tests) || exit
eval "$bed_settings"
trap './scripts/setup-bed-tests --revoke' EXIT
```

Setup checks for a recorded publisher and leftover scratch data before it deploys. If it refuses, use a fresh allocated pair or stop the recorded publisher on the assigned bed. After a successful test command, setup checks that `/running` returns a complete inventory within the bed's deadline before reporting success.

The Studio's full-suite runner uses the same Proxmox booking as the Journey. It holds that booking through each group's allocation, `setup-bed-tests` command, and verified retirement. The final inventory and bearer revocation still run through `setup-bed-tests`. A busy booking stops the run before it allocates.

Testing refresh on a throwaway bed needs an invented production LXC with a checked PBS archive. Use the prepared production host binding and scoped Proxmox token described in [Copying a lane’s data](copying.md#attach-a-disposable-bed). The scratch guest uses its normal data folder.

If a prior migration left the assigned throwaway control bed pending, test setup uses the installed recovery tool to restore its checked pre-upgrade data before trying the new checkout. An upgrade that already reached activation still requires its recorded recovery.

On an existing allocated bed, setup updates the paired scratch attachment to the data folder after checking its identity. The ordinary bed split checks native overlays and PBS restore with invented archive data. A production-like host proof uses the scoped Proxmox token on a disposable LXC.

| Setting | Used for |
| --- | --- |
| `LAUNCHPLANE_CONTROL_SHELL`, `LAUNCHPLANE_SCRATCH_SHELL` | Running commands on the paired guests |
| `LAUNCHPLANE_SCRATCH_ADDRESS`, `LAUNCHPLANE_VISITOR_URL` | Scratch hostname and optional separate visitor URL |
| `LAUNCHPLANE_ODOO_DEPLOY` | Control Compose directory, normally `/opt/launchplane-odoo/deploy/odoo` |
| `LAUNCHPLANE_URL` | The Odoo HTTP listener, normally port 8701 |
| `LAUNCHPLANE_ODOO_URL` | The same URL, for `tests/test_odoo_running.py` |
| `LAUNCHPLANE_TEST_BEARER` | A disposable administrator key with the `launchplane` scope |
| `LAUNCHPLANE_CONTROL_CONTAINER`, `LAUNCHPLANE_WORKER_CONTAINER` | The web and executor names printed by deployment. The default Compose names are `launchplane-odoo-odoo-1` and `launchplane-odoo-worker-1`. |
| `LAUNCHPLANE_EXECUTOR_PROOF`, `LAUNCHPLANE_FIRST_START_PROBE`, `LAUNCHPLANE_PEOPLE_PROOF` | Set by the test setup for interruption, first-start and people cases. Test setup adds a Compose overlay to the existing files. |
| `LAUNCHPLANE_STORAGE_DATASET` | The scratch guest’s delegated folder. Bed setup uses `/srv/launchplane/data`. |

When setup runs a test command, a required skip fails the run. The ordinary split allows these skips when their dedicated fixtures are absent:

- Four production-release cases need a production-shaped install with an isolated publisher and registry.
- One case each needs a pre-upgrade bed and staged image, a cold-fetch control and scratch, a fresh host attachment, a second physical scratch guest, the assigned scratch reboot command, or a provider source bundle.

Use `--public-fixtures` for a selection that can run without TK's private images. A selection that needs those images fails if it cannot fetch them. Export mode preserves supplied fixture settings such as `LAUNCHPLANE_UPGRADE_IMAGE`, `LAUNCHPLANE_COLD_FETCH_PROOF` and `LAUNCHPLANE_SIZE_WATCH`.

```sh
uv run pytest -v tests/test_bed_what_is_running.py
```

The host-cut case isolates the private reader's network and checks that an unreachable scratch returns an error.
