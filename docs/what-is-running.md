# What is running

`GET /running` answers what is on the container host, where the proxy sends each web address, and what Launchplane observes for each lane at the moment of asking. The Odoo Lanes list reads the same host when refreshed.

Every call reads the host the same way and judges a lane the same way, so the status call, the page and a call that would act on a lane say the same of it: see [one reading](#one-reading) and [the judgement on a lane](data-sets.md#the-judgement-on-a-lane).

## Status in Odoo

Sign in to Odoo and open the Lanes list at `/odoo/launchplane-lanes`. Refresh to read the host again. A Client sees host resources whose generation belongs to a request for one of their product records. For an older unmarked volume, the stamped network and successful creation records must identify the same registration, data set and volume, and Docker’s creation time must agree. Reassigning that record transfers visibility. Registering its former name creates a separate identity. Staff see all lanes, including marks that have yet to be registered. A canonical address that is still routed keeps its lane visible even after the web container is gone. Serving build is filled only when the product’s configured health path answers successfully through that address and its target is the confirmed running web instance of the lane. For a protected root, the route must identify the instance, its 401 or 403 must agree with the candidate, and the routed health response must match the candidate’s. A responding route with an unconfirmed build leaves Serving build empty. If the registration has been deleted, staff can still see a serving build when its original request identifies the successful check for that exact container and the route still passes it. The list also shows condition, current work and the last move result. A good serving build can appear beside a failed move. Open a lane for its problems. Instances and Data Sets show the host resources of the visible products.

For the JSON inventory at `GET /running`, use a signed-in browser or an authorized Odoo bearer with the `launchplane` scope. The README watch issues its own temporary scoped bearer. An anonymous read returns 401. When the control database is stopped, Odoo returns 503 and an error. A scratch timeout also returns 503.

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
| `data_sets` | `product`, `lane`, `data_set`, `networks` (each `name` and `is_quiet`), `volumes` (names, of the database), `files` (names, of [the files volume](odoo.md#the-data-set)) and `databases` (each `container`, `state`, `networks`, `mounts`, `accepts_connections`, `exit_code`, `image`, `unheld_logins`). An empty list is a missing part and two are two. For [a copy](copying.md#a-copy-on-the-host) also `copy_of`, `generation` and `copies`. |
| `networks` | every network on the host, with `name` and `is_quiet`. |
| `web_addresses` | `web_address`, `product`, `lane`, `sends_to_container`, `answers`, `shows_back_soon_page`, `error`, and what the page shows for it: `says` and `standing`. |
| `lanes` | the judgement on each lane: see [the judgement on a lane](data-sets.md#the-judgement-on-a-lane). |
| `requests` | every [request](requests.md) that has not ended, as `GET /requests` gives it. |
| `cancels` | every request that ended in the last 10 minutes and had a cancel asked of it, however it ended, or was replaced by a newer request. |
| `record_error` | `null` in a successful answer. A control database error returns HTTP 503 when Odoo can answer. |
| `cards` | [Inventory cards](#the-inventory-cards) for each lane. |
| `read_at` | the moment the host was asked. |

- `mounts` lists everything a container has mounted, each with `source` (a volume's name, or a folder of the host) and `path`.
- `receives_visitors_for` is the web address whose visitors the proxy sends to the instance, or `null`.
- `accepts_connections` is asked at that moment of every running database server, and is `null` for one that is not running.
- `unheld_logins` lists the [logins](data-sets.md#logins) on a server that accepts connections which no container on the host holds. It is `{"asked": "…", "why": "…"}` when the server was asked and could not tell, and `null` for a server that does not accept connections, which was not asked. An empty list is a server that was read and has none.
- `exit_code` is the code a stopped database server exited with, and `null` while it is not stopped. `0` is a clean stop. `image` is the image the server runs.
- `sends_to_container` names the loaded route's destination. Launchplane also visits the public address. An address that serves a page has `answers: true`, even if the page is wrong or its build cannot be identified. On an older port-80 route the matching page shows `answering` with a note about the missing instance header. The next move installs that header. A timeout shows `not yet confirmed`. When the probe cannot establish whether the address answers, `answers` is `null`. An HTTP error or a stopped proxy gives `false`. The card and lane findings explain the observation.
- A web address of a lane in [maintenance](maintenance.md) has `sends_to_container` `launchplane-back-soon` and `answers` `false`. `shows_back_soon_page` is `true` while the back soon page's container runs.
- While the proxy is not running every web address has `sends_to_container` `null`, and `error` says the proxy is not running. Each lane's judgement agrees: no instance receives visitors, because the proxy is not running. A stopped proxy leaves maintenance unconfirmed. Its route file still identifies the intended destination.
- `state` is Launchplane's word: `running`, `paused`, `restarting`, or `stopped` for Docker's `created`, `exited`, `dead` and `removing`.

`503` with `error` means the host or the proxy could not be read, an answer did not have the expected shape, or Docker refused a question about a container it had just listed during three reads in a row. The error carries the real cause. It never answers "nothing is running".

## One reading

Every call gets what it knows of the host from one pass, made once for each step it takes, and takes only what it needs of it. The status call makes one pass for its answer. Before every answer but the page, the containers are also listed and described once more for the secrets they hold: see below.

| What is read | Who asks for it |
| --- | --- |
| The routes files, the routes the proxy has loaded, and whether the proxy and the back soon page run. | every call |
| The marked containers, each described once, the marked volumes and every network. The secrets and the database login each container holds come from that same list. | a move, a retire and a maintenance call for their own lane only; the status call for every lane. Ending maintenance on a lane that is not in maintenance reads no part of the lane. |
| Whether each running database server that was listed accepts connections, and its logins. | the same calls, for the same lanes |
| Whether each web address the proxy sends to a product answers. | the status call for every one, and a move for its own lane's |

A call for one lane lists only that lane's containers, so a container of another lane that Launchplane cannot read does not stop it. The status call reads every lane and answers `503` over it.

No answer and no log line repeats a secret a container holds: see [no secret leaves Launchplane](data-sets.md#no-secret-leaves-launchplane). A `503` without `read_at` means Launchplane could not read the secrets and made no answer.

Anything asked of the host has one of four answers: what is there, nothing there, could not be read, or conflicting. The four stay apart from the reading to what a call decides. What could not be read is never taken for no, for nothing or for fine: it is shown as `could not be read` with what was asked and the reason, on the lane, on the part and on the page. Two things where there must be one are shown as `conflicting`, each of them named, and neither is chosen: see [two routers](the-move.md#two-routers-for-one-web-address). What a call does without an answer depends on whether it needs it: see [logins](data-sets.md#logins).

## The inventory cards

The `/running` JSON carries the lane cards. Each has a title, conditions, maintenance time and rows for its route, findings, parts and recent requests. The Odoo views read the same host when refreshed. A failed request remains visible beside the verified serving build.

## Known and not fixed

- **The page reads containers and routes at two moments**, so during a switch it can show the retired instance and no instance receiving visitors for one read.
- **The page does not show where a route to another lane's instance goes.** `/running` answers it.
- **While a start is between making a login and making its container, a reading can find that login held by no container.** A call is at work then, so the page shows it as under way. The removal of logins reads the server first and the containers after, so it never takes that login.
- **A container that Docker keeps refusing to describe stops every call.** Every answer is cleaned of the secrets containers hold, so each call first describes every container, and answers `503` when one cannot be described.

## Measured

- Listing the instances takes about 1 ms, reading the proxy's routes about 30 ms, and asking one web address through the proxy about 30 ms.
- On bed 1, `/running` checked 34 routed web addresses in an inventory of 85 containers. Each visit keeps its 2 s timeout. Up to four visits run at once. If the checks exhaust the inventory’s 15 s budget, the call answers `503` with the reason.
- During a move, a poll every 0.2 s saw the second instance at 0.5 s and the web address pass to it at 5.8 s, so a poll a second shows each stage.
- Reaching Docker over TLS with a 5 s limit: an unreachable host answers in 5.0 s with `Connection to docker-lp-scratch.shiny timed out`, and a stopped Docker at once with `Connection refused`. Over SSH the real error was lost or no answer came within 120 s, so TLS is used.

## How Launchplane reaches the host

The application uses the Docker SDK over mutual TLS. The Compose environment names the scratch API in `LAUNCHPLANE_CONTAINER_HOST`, for example `tcp://docker-lp-scratch.shiny:2376`. Compose mounts the installation’s `tls/` directory at `/run/launchplane/tls` in both roles.

On a fresh test bed, install the Compose files and provision its two PostgreSQL password files under `private/`. Set the paired scratch address in the deployment’s `.env`. Build the Odoo image with `docker compose build odoo` on control, then run `./scripts/issue-certificates` from the checkout with the assigned helper settings. It provisions the Odoo image user’s TLS files and configures the scratch Docker listener. A new listener configuration restarts scratch Docker.

Initialize the control database from the deployment directory before starting the application roles:

```sh
docker compose run --rm -T odoo odoo -c /etc/odoo.conf -i launchplane --without-demo --no-http --stop-after-init
docker compose up -d --no-build odoo worker
```

Apply the bed’s sign-in setup, then confirm a signed-in `GET /running` returns scratch inventory.

## Choosing the test bed

Use the shell helpers, URLs and credentials supplied by the person who assigned the throwaway bed. Use the same control and scratch pair throughout the watch.

| Setting | Used for |
| --- | --- |
| `LAUNCHPLANE_CONTROL_SHELL`, `LAUNCHPLANE_SCRATCH_SHELL` | Running commands on the paired guests |
| `LAUNCHPLANE_SCRATCH_ADDRESS`, `LAUNCHPLANE_VISITOR_URL` | Scratch hostname and optional separate visitor URL |
| `LAUNCHPLANE_ODOO_DEPLOY` | Control Compose directory, normally `/opt/launchplane-odoo/deploy/odoo` |
| `LAUNCHPLANE_URL` | The Odoo HTTP listener, normally port 8701 |
| `LAUNCHPLANE_TEST_BEARER` | A disposable administrator key with the `launchplane` scope |
| `LAUNCHPLANE_CONTROL_CONTAINER`, `LAUNCHPLANE_WORKER_CONTAINER` | Explicit containers for a named deployment when Compose discovery is unsuitable |
| `LAUNCHPLANE_EXECUTOR_PROOF` | Set to 1 with the test-only addon probe loaded in both roles |

```sh
uv run pytest -v tests/test_bed_what_is_running.py
```

The host-cut case isolates the actual web process network and checks that an unreachable scratch returns an error.
