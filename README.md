# Launchplane

Launchplane is the control layer that puts a product's builds onto its sites, keeps their data safe, and records a Client's decision to release. Agents use it through an API.

A product can be maintained without anyone touching Launchplane. That is the test of every change here.

Clients file and discuss issues, see their products, and accept their releases. The full interface comes after the product works.

## Inspect the checkout

On a Mac with `uv` and `jq`, run `uv sync --locked` and `./scripts/inspect`.
The Agent Catalog runs PyCharm on a private copy. It returns 0 for clean, 1 for
findings, or 2 for UNKNOWN. The first run installs its pinned PyCharm build.

With Docker Buildx available, the catalog runs Launchplane's declared Devkit
preparation in its private checkout. The [workspace manifest](workspace.toml)
pins Devkit, and the Compose build and base image identify the Odoo and addon
sources to attach. Preparation requires an unsandboxed session; a sandboxed
inspection returns UNKNOWN.

## Watch Launchplane in Odoo

The isolated lane-lifecycle watch on bed 1 uses control loopback port 8733. From the Studio, run `bash /Volumes/Developer-Artifacts/task-evidence/direction/builder-watch/step-33-correction-proof/watch.sh`. The skeleton deployment uses port 8701 below.

From a fresh shell in this checkout, run the watch on bed 2. It uses the bed helpers, obtains a short-lived Odoo bearer with the `launchplane` scope, and revokes it on exit. The `launchplane-people` Compose project runs on control 2 against scratch 2.

```sh
PATH="/Volumes/Developer-Artifacts/task-evidence/direction/builder-watch/sbin:$PATH" uv run python -m tests.watch --bed 2 --project launchplane-people
```

The watch checks signed-in and anonymous reads, raw JSON cancellation, database and scratch outages, Client isolation through status and direct RPC, and a machine’s testing move and production refusal. It stops and removes the web part of its routed website, checks the broken route in Lanes, and restores the website. It also replaces a synthetic registration while its original resources remain on scratch. The watch removes the temporary people and marked fixtures. Its registered `people-watch-site` website remains available for a repeat.

For a bed using the default `launchplane-odoo` Compose project, omit `--project`.

### Watch a pull request

Use a fresh guest named `launchplane-watch` with Docker Compose, Git, jq and
NGINX built with the HTTP substitution module. Keep the trusted driver checkout
on the guest. Write `/etc/launchplane-watch/settings.json` with the same fields
as the production sign-in example below. Use the watch HTTPS address, the
NPMplus source IP and the existing `launchplane-beds` app with the exact HTTPS
callback registered. Send NPMplus to the guest's port 8780 with request and
error logging disabled. Restrict outbound application traffic on the
`lp-watch-1` and `lp-watch-2` bridges to Authentik.

On the dedicated watch guest, use the trusted driver checkout to run
`sudo ./scripts/watch-launchplane PR_NUMBER FULL_COMMIT`. Copy the full head
commit from the open Launchplane pull request. The guest builds that commit
and checks its own web, worker and sign-in before switching the HTTPS address.
The watch label shows the selected pull request and full commit on each page.
The watch holds that build until `sudo ./scripts/watch-launchplane main`.
Use `sudo ./scripts/watch-launchplane status` to see what the address serves.
The label identifies the application image. The `X-Launchplane-Watch-Driver`
response header identifies the checkout supplying the watch's proxy and
fixture setup. To watch a deployment or recovery change, use its bed run.

The watch guest uses fresh example data for each build. Changes you make
during a watch are kept for that watch and can be discarded on the next switch.
If a candidate fails, the previous build stays available.

## Deploy a checkout to a test bed

From the checkout, run `./scripts/deploy-control` with the assigned `LAUNCHPLANE_CONTROL_SHELL`, `LAUNCHPLANE_SCRATCH_SHELL` and `LAUNCHPLANE_SCRATCH_ADDRESS`. It builds the checked-out source on control, initializes a fresh Odoo database or runs the existing offline upgrade, and prints the verified web and executor names. For the checker, `./scripts/setup-bed-tests -- uv run pytest @bed.args` deploys the checkout, sets up the bed tests and revokes their bearer on exit. [Bed settings and test options](docs/what-is-running.md#choosing-the-test-bed)

## First production install

On the fresh `launchplane` guest, run `sudo ./scripts/deploy-production /path/to/settings.json` from the clean checkout selected for the install. The guest needs the house base with Docker Compose. The seat supplies the HTTPS address, the NPMplus source address as seen by the guest, and the Authentik application. For the first public address, register the exact redirect URI `https://launchplane-production.shinycomputers.com/auth_oauth/signin` and restrict the application to Chris's Shiny account. The shared Odoo sign-in requests `id_token token` and requires a verified email for the first account link.

```json
{
  "web_base_url": "https://launchplane-production.shinycomputers.com",
  "proxy_address": "192.0.2.10",
  "admin_login": "verified-shiny-email@example.invalid",
  "admin_name": "Chris",
  "authentik": {
    "base_url": "https://login.example.invalid",
    "client_id": "production-client-id",
    "application_slug": "launchplane-production"
  }
}
```

Use the real values from the seat. In Authentik, use the application's own issuer and select an RSA signing key for RS256. Launchplane verifies that both tokens belong to this application before looking up the user. NPMplus terminates HTTPS and forwards to port 8780 on the guest, preserving the requested hostname and supporting WebSockets. Turn off request logging on the NPMplus route. The OAuth callback carries tokens in its query. Odoo's web and WebSocket ports listen on loopback. The installer starts the sign-in proxy after setting up Chris's account and the Launchplane product row. Opening the address starts Shiny sign-in and lands on Launchplane Home. The HTTPS address only accepts browser sessions for this install.

Repeat the same command from the same checkout to finish an interrupted install. It reuses the database and filestore and checks the sign-in configuration again.

### Read the host's backup

Set **Host backup binding** on the product form to the name of the host's status file without `.json`. The host's monitor sends its observation to an infrastructure-owned local writer, which atomically replaces the file in `deploy/odoo/private/host-backups/`. Launchplane mounts that directory read-only. The file contains `subject` (the host monitor’s identifier for the production data it checked), `checked_at`, `valid_until` and `newest_at` as timezone-aware timestamps, plus the host's `max_age_seconds` as a positive integer. Set `newest_at` to null when the host found no complete replica. Set the expiry from the monitor's cadence.

Home reads the file again on refresh and compares its subject with the serving production data set. Set `LAUNCHPLANE_CONTROL_DATASET` in the control deployment's `.env` to the host's recorded control data set. An absent, expired, unreadable or mismatched publication shows **Backup unread**, including when the publication expires while Home is open. A readable publication with an overdue or missing copy shows **Backup overdue**. The host owns scheduled backups. Launchplane checks each release's PBS backup separately. Keep the installed control database and filestore mounts and the local archive used by offline upgrade recovery.

## Release production Launchplane

From a clean checkout carrying the release tooling, run `sudo ./scripts/enable-production-release` once on the installed guest. The guest reads public GitHub run and job results without a credential. The publishing job records the digest for its successful attempt. Launchplane pulls it by digest and checks the image labels against that run, attempt and commit. The container package `ghcr.io/cbusillo/launchplane-next` needs public visibility after its first publish.

The timer reads the nightly `bed-suite-passed` branch anonymously to find the main commit that passed the full bed suite. Newer main commits wait for another pass. The candidate must still be on main and descend from the serving revision. The timer polls the public Actions API at most every five minutes. On a verified new build it pulls the image and archives the host files from the same commit. If the control-data lock is held, the timer retries the same commit on a later tick. The release makes a verified local PostgreSQL and filestore backup, updates Odoo and the sign-in setup, and checks the web and worker before opening. A failed private check reopens the previous release and waits for a newer passed commit. An interruption before opening reopens the previous release and retries the same commit. Recovery after opening finishes the selected release on its current data.

Open `/launchplane/release-status` on the production address to see when a release needs a person. Read the release result and its backup path in `journalctl -u launchplane-production-release`. If preflight refuses a release, it waits for a new commit, a changed serving build, or sufficient space when space was the reason. After repairing another preflight condition, stop the timer, clear `offline-backups/preflight-refused`, and restart the timer. The guest keeps the three most recent completed release archives. The host replicates the control guest with zrepl and also backs it up to PBS.

For emergency recovery, stop `launchplane-production-release.timer` and let any active release finish or use its pending upgrade recovery. The recorded production revision is in the installed `deploy/odoo/.env`. The first-install command can be rerun from that revision. The existing Compose stack and `upgrade-offline` remain available on the guest. Restoring earlier Live data requires the Director's decision.

If the signed-out write check closes the door, repair the door with the timer stopped. In the upgrade directory named by `offline-backups/activating`, clear `door-rejected` and use its `serving-image` with `./upgrade-offline`. This repeats the signed-out check on the current data.

### Send Down and recovery alerts

Place the existing Discord webhook URL in `deploy/odoo/private/alerts/discord-webhook` as plain text. Give the worker user read access to the file and keep it private. The worker mounts the directory read-only. A missing file leaves delivery disabled. Remove the old `private/alerts.env` after moving its URL. Notices link to the product's form only when the deployment has a public Launchplane origin. Production uses its configured origin; on a bed, set `LAUNCHPLANE_NOTICE_ORIGIN` to the control site's public origin to include links. Otherwise notices have no link. The worker retries a failed Down delivery while fresh checks still show Down. An interruption after Discord accepts a notice can repeat it on the next run.

The infrastructure seat installs the [address check units](deploy/monitoring) on prox-01 and puts `src/launchplane/down_alert.py` at `/usr/local/lib/launchplane/down_alert.py`. This timer uses the existing heartbeat's Discord credential. The prox-main heartbeat still monitors the host. Look for the address check in `journalctl -u launchplane-address-check`. The last observation and delivery state live at `/var/lib/launchplane-address-check/state.json`.

The public address check reads the release status and expects the sign-in redirect. A closed release is quiet for up to ten minutes from the first observation. A release that needs a person alerts immediately, even when sign-in still works. An unreadable release status counts as a failed sample, not a recovery. prox-01 shares the site's router and ISP. A shared-uplink outage can prevent Discord delivery.

## Odoo on bed 1

Open [the requests](http://launchplane.shiny:8701/requests) or [the host inventory](http://launchplane.shiny:8701/running). Both answer from the installed Community 20 addon. Each inventory request reads scratch over mutual TLS. If scratch cannot be reached, the call returns 503 with the error. Sign in through Authentik to open [Lanes](http://launchplane.shiny:8701/odoo/launchplane-lanes), [Instances](http://launchplane.shiny:8701/odoo/launchplane-instances), and [Data Sets](http://launchplane.shiny:8701/odoo/launchplane-data-sets). Refresh a list to read the host again.

The addon lives in `addons/launchplane`, the project addons path in the house image. Bed 1 starts it independently with `launchplane-odoo.service`. On control, run `./upgrade-offline --guard systemctl restart launchplane-odoo` from `/opt/launchplane-odoo/deploy/odoo` to restart Odoo and its dedicated PostgreSQL. The Compose project keeps database `launchplane_odoo` and the Odoo filestore in separate named volumes. Its `private/` files supply the database passwords and its `tls/` directory supplies the scratch client certificate and key. The factory administrator’s password login is disabled. To apply the bed’s sign-in settings, run `./configure-sign-in` there. It reads `sign-in.json` with `web_base_url` and an `authentik` object containing `base_url`, `client_id`, `admin_group`, and `group_claim`. Chris signs in at [Launchplane on bed 1](http://launchplane.shiny:8701/odoo/launchplane-instances).

## Moves on the Odoo worker

The Odoo web process admits a move for a registered product. A separate worker from the same image reads the committed request and switches the lane through the host gate. Use a bed administrator’s Odoo bearer with the `launchplane` scope for `GET /requests`, `POST /lanes/<product>/<lane>/move`, `GET /requests/<id>` and `POST /requests/<id>/cancel`. Send `{"build":"<image>"}` for a website without a publisher, or `{"run":<number>}` for a published website or Odoo product. The run must verify against the publisher in the product’s Odoo record. A Launchplane Agent may admit a routine publishing run to testing or its verified numbered preview. Under the same lane URL, POST an empty object to `copy`, `maintenance/begin`, `maintenance/end`, or `retire`. Retirement keeps the data unless the body names one `delete_data_set`. Admission returns 202. Poll its Location for the result. The Odoo deployment starts two HTTP workers per available core plus one, separately from the move worker. Replay an `Idempotency-Key` to read the same request. Production release requires its gated path. [Publisher setup and first start](docs/odoo.md#publisher-credentials-for-the-addon)

Launchplane requires a signed-in, authorized caller to read its data. When control PostgreSQL is stopped, `/running` and `/requests` return 503. If PostgreSQL hangs during Odoo dispatch, Launchplane is down.

## Refresh a testing lane

An administrator posts an empty object to `/lanes/<product>/testing/refresh`. The request uses the newest eligible copy of production data and the build currently serving testing. A copy must come from the build, settings and data set now serving production, even when it is less than 24 hours old. When no eligible copy is at most 24 hours old, it needs a fresh capture. Launchplane reads the newest checked PBS archive for the serving LXC and restores the database and files into private testing storage. When a fresh capture is needed, testing waits for it to be checked. The archive age starts at capture. Testing copies are not production rollback points or evidence of a host backup. An administrator can also post an empty object to `/lanes/<product>/production/maintenance/end` to reopen production on its own host.

Testing stays up while the worker scrubs the copy, applies the lane's settings and checks it. The switch may sign people out. The worker retires the displaced data after the new copy serves, except when a hold or override keeps it. A detached snapshot remains available while an existing preview depends on it. Deleting the last dependent preview's data frees that storage.

Staff can set or clear a testing hold with `POST /lanes/<product>/testing/hold` and `{"keep":true}` or `{"keep":false}`. A hold waits for the tester and lets maintenance proceed. An administrator can refresh over a hold by passing `{"override_reason":"The tester finished checking the data."}`. The request records the actor and reason.

Send the settings to change to `POST /lanes/<product>/testing/settings`. A JSON null clears a setting. The Odoo product description supplies the valid parameter values, credential references, scheduled action IDs and approved HTTPS endpoints. Put the approved test credential files in the control deployment's `tls/testing-settings/<product>/testing` directory. The API saves the file names. A refresh applies the selected values. The background service runs the selected jobs after the switch and reaches the declared HTTPS destinations through a separate network.

For staff sign-in, declare test OAuth providers under `odoo.testing.sign_in_providers`, keyed by the installed provider's Odoo external ID. Each declaration gives the test client ID, authorization and validation URLs, and optionally a data URL and scope. The validation and data URLs need matching approved HTTPS destinations with their test IP addresses. Set `sign_in_provider` to the approved external ID. The private copy clears copied login tokens and enables only that provider. The testing web part can reach its approved sign-in destinations after switching.

For the testing-access trial, a service declaration combines a destination, the parts that need it, its test settings and a read-only account check. On a disposable product, add a named entry under `odoo.testing.services` and enable it through testing settings, for example `{"store":true}`. Refresh testing to apply it.

```json
{
  "destination": {"hostname": "sandbox.example"},
  "parts": ["website"],
  "parameters": {"store.mode": "sandbox"},
  "credentials": {"store.api_key": "store-test"},
  "check_model": "example.store.check",
  "check_method": "action_check_connection",
  "account": {"is_sandbox": true, "account_id": "example-test-account"}
}
```

Use the product's read-only Odoo connection check. It opens a result record whose declared fields identify the expected test account. The check runs in a transaction that Launchplane rolls back, so it must leave the commit to its caller. Declare any approved scheduled actions in `jobs` and include the `jobs` part. An outside HTTPS service uses its hostname. For a private data source set `private` to true and give its address and port. Verify the source-side grants for its existing read-only testing login. Only the designated part receives the route. A failed account check keeps the replacement closed. Previews start from the checked copy before testing credentials and jobs are applied.

If a check needs matching Odoo records, list their external IDs in `required_records`. When one is missing from the testing copy, the refresh names the record to restore before it runs the check.

An outside service keeps the addresses resolved when its testing connection starts. Refresh testing if the provider moves the service to other addresses.

Declare product-specific text anonymization under `odoo.testing.anonymize`. For example, `{"res.partner":{"email":"fixture-{id}@example.invalid"}}` replaces stored contact emails, including inactive records. An empty string clears the field. The private copy applies these rules during scrub and checks them again after any update. A new preview inherits the verified copy saved by its product's testing refresh. An existing preview keeps its data.

If an integration stores credentials in its own Odoo model, clear those fields through `odoo.testing.anonymize` or the integration's Odoo neutralization. List known public metadata whose field name resembles a credential under `odoo.testing.safe_fields`, for example `{"x.integration":["x_public_key_label"]}`. The independent check still checks declared fields for credential-shaped values, checks raw database columns, and reports all blocking models. The copy stays closed until it passes. Scrub removes copied passwords, API keys, OAuth tokens, two-factor secrets, trusted devices, IAP accounts and session files. It replaces copied live-chat guest tokens. The filestore stays with the database.

When a product's migration leaves retired columns containing old text or binary data, declare the exact table and column names under `odoo.testing.retired_columns`. The scrub removes those columns from the disposable copy. A declaration that matches an active Odoo field stops the scrub.

On an allocated throwaway bed, `setup-bed-tests` uses the scratch guest's data folder. For testing refresh, prepare the invented production LXC with its existing pool token and PBS binding. Lanes and Requests show testing-copy status, holds and reasons for waiting. Home reads the host's published scheduled-backup status separately.

To ask to release a product, include `"release_changes":"What changed since production"` in its testing move. A signed-in operator requests the release under their own name. To ask an agent to relay it, the Client, report owner or a team member posts the same `build` or `run` and `release_changes` to `/lanes/<product>/testing/release-relay` with the agent's Odoo user number as `agent_id`. The agent includes the returned `release_asked_by_id` and `release_relay_permit` in the testing move within 15 minutes. The review names both people involved in the handoff.

A normal testing move has no release intent. A passing requested build opens the release review after any required testing refresh. The request answer's `release_review` gives the review number, wait and next actor. The Client receives one Odoo inbox notice, regardless of email preference. If the assigned Client changes, request the release again for the new Client. Each Client can see only their own release-related requests. Standing acceptance opens no review and this call never promotes.

The invitation gate reads the source of the checked testing data serving the requested build. If its production data is more than 24 hours old, the gate queues the existing refresh unless staff hold testing. A fresh eligible testing copy is reused without a new capture. When held, the request names the tester; clear the hold and request a refresh. A stale review names the person who acts next rather than starting another release. The acceptance transaction saves the exact checked testing proof and the accepted description with the production request. The worker rechecks the accepted build’s bound testing proof even if testing now serves a newer build. Separately, it reads current host backup status for the serving production data set and verifies the local snapshot of the stopped database and files before switching. If the host status expires during the release, the worker reopens the original and saves the wait across restarts. When the host publishes current status, the same accepted request takes a fresh snapshot and continues. A newer accepted review for another build replaces a request waiting on host status after the original is serving again. The optional `database.address` is a DNS alias on the new data set's isolated network. An accepted alias change keeps the build and takes the same backup path before checking the new connection.

If the public check fails after switching, production goes into maintenance. Launchplane reopens the original only when it can still verify the candidate database's write position from the switch. Otherwise the candidate's data stays available for recovery and the request names the control administrator as next actor.

An interrupted full send resumes from private staging. Testing-copy cleanup is separate from production rollback retention, and keeps recent copies that passed a restore check. A name or network clash is reported on the restore request. Confirmed copy damage is reported until a successful verification clears it.

## Release the control site on bed 3

The installed control site accepts an administrator’s `POST /lanes/launchplane/testing/move` with `{"build":"sha256:<image ID>"}` and returns 202 with the request location. The normal release path is this API call, including a return to an earlier compatible image. `GET /launchplane/build` identifies the web image actually answering. A successful request ends only after the selected web serves through the proxy and the executor from the selected slot has taken over.

The worker backs up its own Odoo database and filestore. The control host opens the backup in an isolated PostgreSQL instance, checks the candidate’s installed modules and attachments, and rehearses the addon update there. The candidate’s own executor must also take up work on the private restore and report the unavailable product host. Only its isolated database socket is supplied for that check. A compatible candidate serves against the original database and filestore, so records committed after the backup survive the switch. A candidate that requires a module or schema migration is refused on this path. The host gate’s atomic route rename selects the new web. The deployment stops the old executor before starting the new one, then retires the previous web.

The deployment account stages eligible artifacts locally on this bed. The tag `launchplane-approved:<64 hex digits>` must resolve to that exact immutable image ID. The deployment host asks Odoo which control release is working before it prepares that image. Both application roles keep their existing scratch connection. The control host’s Docker socket stays on the host. The release answer identifies the backup. Its sealed Odoo archive and restore result live under `deploy/odoo/self-state/sealed` and `deploy/odoo/self-state/results` on control.

For initial enrollment, use a release-capable web and executor image, register the `launchplane` product, and stage the initial image. From the installed `deploy/odoo` directory, run the following as the deployment account. The initial bootstrap keeps the existing database, filestore and address. Repeating it honors the existing gate.

```sh
export PYTHONPATH=/opt/launchplane-odoo/src
./upgrade-offline --guard python3 self/host.py --bootstrap "$INITIAL_IMAGE_ID" \
  --uid "$(docker compose exec -T odoo id -u)" --gid "$(docker compose exec -T odoo id -g)"
install -m 0644 self/launchplane-control-host.service /etc/systemd/system/
systemctl daemon-reload
./upgrade-offline --guard systemctl enable --now launchplane-control-host
```

On an enrolled host, `launchplane-control-host.service` supervises the selected deployment across restarts. `PYTHONPATH=/opt/launchplane-odoo/src python3 self/host.py --active` reads the selected container name from the gate. The independent Compose installation is the operator’s emergency recovery path. Emergency takeover requires stopping the gate supervisor and its application roles first. Restoring a backup over a live database requires the Director’s decision.

## Upgrade the installed control site

Use `deploy/odoo/upgrade-offline sha256:<image ID>` on the assigned control host for a change that needs an addon migration. It stops admission and the executor, writes a paired PostgreSQL and filestore archive in `offline-backups/`, and verifies the files referenced by Odoo before starting the migration. All Launchplane addons are updated with HTTP and scheduled jobs off. The web first answers a health check inside a private container. The public web opens once the backup can no longer be restored by the upgrade command, followed by the matching executor. An enrolled site keeps its address and gate.

If the upgrade fails while its backup is pending, retry with the same image ID or run `./upgrade-offline --restore` from the installed `deploy/odoo` directory. Restore uses the pending upgrade's verified archive and previous image. Both public roles stay stopped across a reboot while the backup is pending. If starting the public roles fails, run the command again with the image it reports to finish opening the site. This command applies to the assigned test bed. Restoring a Live control database requires the Director’s decision.

While an offline upgrade is pending or activating, operator commands that write to the control database or filestore report the upgrade and how to finish or restore it. Run manual control-data commands from the installed directory with `./upgrade-offline --guard` before the command.

On a bed that ran the prototype, the upgrade also stops, disables and removes that service and its installed command. Replace bookmarks and API URLs on port 8700 with the Odoo URL on 8701. The browser opens **Launchplane → Lanes** at `/odoo/launchplane-lanes`. API callers use the same request and inventory paths with a scoped Odoo bearer.

A fresh bed gets its paired scratch attachment through `./scripts/setup-bed-tests`. The web and executor use separate credentials. See [the bed settings](docs/what-is-running.md#choosing-the-test-bed).

## Client issue reports

Open **Helpdesk → My tickets** (or `/my/tickets`) and click **New**. Choose your product in **Team**, enter a subject and description, attach any screenshots and submit. Retrying the same form opens the same ticket. Return to the Helpdesk ticket list to read replies or continue the conversation.

From a lane request, **File an issue** opens the Helpdesk form for that registered product and links the ticket to the request. **Related issues** opens Helpdesk filtered to that request.

Each product has one Helpdesk team. Its team leader owns new reports and receives a to-do. Staff open **Helpdesk → Tickets** to handle reports. Use **External** in chatter to reply to the Client, or add an internal note for staff. Staff can drop files into chatter. Clients can attach files in the ticket form or with the paperclip beside a reply. A ticket and its screenshots require a signed-in viewer with access to the product. A file on an internal note also requires access to that note.

The Authentik groups `Launchplane Clients` and `Launchplane Staff` map to Odoo backend groups. Client model permissions must be explicitly assigned to `launchplane.group_client`. Clients see their own products and reports and the people on them. Staff and administrators who are also Clients keep their staff access. On first company sign-in as a Client, including when the company assigns the Client group after an earlier sign-in, Authentik must supply a verified email matching exactly one existing contact named on a product. The same account uses that contact. Later sign-ins keep the established link. A fallback contact created by Launchplane is removed after relinking only if it has no other references. If the match is missing or ambiguous, sign-in stops without creating a user or contact and staff resolve the link.

## Questions and decisions

Agents submit a question with a subject, recommendation and either a product or a step. In **Needs you**, the Director opens the numbered question and chooses **Answer**. The form records the text as submitted. **Change answer** records a new decision and links it from the old one.

To record a reply from Claude Code, run the capture tool with the scoped `launchplane.capture` bearer in `LAUNCHPLANE_CAPTURE_TOKEN`.

```sh
uv run python -m launchplane.turn_capture <launchplane-url> <transcript.jsonl> <entry-id>
```

The tool returns the turn number. For an agent proposal, the Director chooses **Review source and confirm**, selects the turn and checks the agent's message it answered. Enter the quote's start and end in Unicode characters, counting from zero and leaving the end character outside the quote. The preview shows the exact selection. Only the Director sees turns. Clients see decided records for their products.

### Known limits

Transcript capture stores the full agent message that the turn answered. A credential in that message would be retained in the turn and shown to the Director.

## Words

- **Director:** Chris. Decides design, and holds admin.
- **Client:** the person whose business a product serves. A product records its Client. The Client may be the Director.
- **Product:** one thing a Client uses, such as a website or an Odoo system, with its own repository.
- **Kind:** the type of a product. What a kind needs is defined once, in that kind's shared base. For Odoo that is `odoo-devkit`.
- **Build:** what a product's own repository produces from one commit, today a container image. Launchplane never makes a build and never supplies its inputs. It checks which repository and commit a build came from.
- **Lane:** one place a product runs. There are three kinds.
  - **Production:** what the Client's business runs on.
  - **Testing:** always up, so a Client who goes to test never finds it down. It is built from production's data, with private details removed and keys for outside services removed or replaced with testing keys.
  - **Preview:** a short-lived lane for one pull request. It is built from testing, with data cloned from testing, shared until something changes, and is paused when not in use.
- **Web address:** what a person types to reach a lane, such as `testing.cellmechanic.com`. A lane has one. The proxy sends visits for it to one lane instance.
- **Data set:** a lane's database server, its data and its files. Each product keeps its database in its own LXC.
- **Lane instance:** a build running against one data set. A lane normally has one. During a release it has two for a short time. Called an instance for short where the lane is clear.
- **Web part and background service:** a lane instance has a web part, which answers visitors at the lane's web address, and may have a background service, which does the work that runs by itself, such as scheduled tasks and outgoing mail. Only one background service of a lane runs at a time. Always written in full, never as "service" alone.
- **Active:** the lane instance a web address currently sends visitors to.
- **Maintenance:** a lane is in maintenance when its web address shows the back soon page and its serving data is closed to writes. A release enters maintenance before copying the data and leaves it after the candidate or the original is checked and ready.
- **Live:** a product is Live when its Client uses production for real business. A Live site is the production lane of a Live product.
- **Prelaunch:** a product whose production lane exists but whose Client does not yet run their business on it. Its production is not Live.
- **Acceptance:** a Client's recorded yes to one exact build. It stays good until that build is live.
- **Release:** changes which build runs on production. Needs acceptance.
- **Setting:** something that differs between lanes of the same build: addresses, secrets, sizes. A settings change keeps the same build, goes through the same move, and needs no acceptance. Anything that changes what the product does belongs in the build.

Launchplane manages only products described to it. A system outside it is not Launchplane's to touch.

## What cannot be undone, and what guards it

These protections are never removed. How they are built may change.

**Lost data**

1. A verified backup before production. No release starts without one.
2. A candidate must pass its checks before it can change the serving data. Visitors return only after the release restarts and passes its checks on plain files or the original is ready again.

**A leaked secret**

3. Isolation of secrets. A secret is never shown, logged or shared between products. A testing or preview lane never holds a key that can change a Live system.

**A Live site changed without acceptance**

4. Client acceptance on Client products. Which build a Live site runs changes only from the Client's acceptance of that exact build. For a product whose Client is the Director, the Director's standing direction is the acceptance.
5. No machine promotion. No automated identity gains a right to release. Only the acceptance starts one.

On a Live site the Director may ship a temporary hotfix for breakage before the Client accepts it. The Client then reviews it like any release. A rejection puts back their last accepted build through the same move, on the data as it is now, so nothing written since is lost. If that build cannot run on the current data, nothing switches, and the Director chooses between another fix and restoring the backup.

Restoring a backup onto a Live site loses what was written since it was taken. It is always the Director's decision and never automatic.

## Rules

1. Guard only what cannot be undone. Everything else may fail, says why, and is safe to run again.
2. Look, don't remember. Each running instance reports which product, lane and build it is. Launchplane reads that from the host.
3. Every part points to a step of the finish-line test or to a named protection.
4. One move serves every lane. A check that can stop production has already run on the same build before anyone is asked to accept.

## The move

Start a new instance beside the old one on a writable overlay of the database and files inside the product's LXC. Update and check the candidate with the original data untouched. If the candidate fails, discard the overlay and reopen the original. If the candidate passes, take a snapshot and merge the overlay into the base while the back-soon page is still up. Restart the build on plain files and check it again before opening the site.

Wait for heavy storage jobs before starting a release. Recheck the overlay after a Proxmox upgrade and before the next release on that host. The overlay uses the existing pool token and works within the guest and its existing storage. Qualify it on a full-size restored copy before a product uses it. [Copy decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488325696) · [Merge-back decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488400940)

Going back after a switch uses the earlier build on today's data. If that build cannot run on today's data, the Director decides how to recover.

## What Launchplane stores

1. **What people decided:** product descriptions, Clients, settings and secrets, acceptances, and answers to questions.
2. **What Launchplane did:** a record of every move, with when, which build, the result, the real error, and which backup belongs to it.
3. **What is waiting on a person,** and on whom.

It never stores what is running now. That is always read from the host.

It does not store what should be running either. That is worked out each time from what people decided and from the product's repository: production should run the build of the latest acceptance or of a hotfix the Director started after it, testing the latest build of the main branch, and a preview the latest build of its pull request. The status page compares that with what the host reports.

## What Launchplane asks of a product

Four commands, defined once per kind:

- Two checks: a quiet check, which passes with no way out, and an active check, which passes once the instance has its way out. Both only look and never cause an effect outside. A product with nothing outside it may answer the same for both.
- Back up.
- Restore and scrub.
- Update.

## Who uses it

- **The Director:** everything.
- **Agents:** everything except change which build a Live site runs outside an accepted release, delete Live data, or grant access.
- **Clients:** see their own products and accept or reject a release. A Client can stop a change and can never merge one.

## Also required

These are requirements even though the finish-line test does not show them.

- Search engines are told not to index any lane except real production. A prelaunch production site is not indexed either.
- Sign-in through Authentik lives in shared code, so any product can use it.
- Image scanning belongs to the product's own build. Launchplane does not scan.
- The container host and the git host each sit behind one small piece, so either can be replaced. Nothing outside that piece names Docker, a file system or a particular host.
- A backup can be restored on a different host than the one that made it.
- Launchplane runs as an Odoo 20 Community addon on the house Python 3.14 image, with PostgreSQL.

## Finish line

One command, with nobody touching anything:

- sets up a new website product and a new Odoo product from their descriptions
- sends three changes each from pull request to production
- gives the Odoo product fresh production data on testing before each acceptance request
- fails a fourth change on purpose, and production stays on the last good build with its data
- leaves the status page green before, red during the failure and green after, with nothing cleared by hand
- keeps an acceptance good across a retry

The first step is the one exception to the finish line: it proves the tools. Ruff, the type checker, the tests, CI and inspection each catch a deliberate mistake and pass its fix.

Launchplane must release its own web and worker build on a test bed through the same gated move. Back up its control database before switching and preserve its request history across interruption. The outside deployment path is for emergency recovery.

Not part of this finish line, and not built until Chris says: scheduled backups and disaster restore, telling the Director when a lane goes red, setting up hosts, the full interface, and Client agents.

## Decisions for the rebuild

The direction seat recorded these outcomes on November 28, 2026. Where the record quotes Chris, his words are shown with the outcome.

1. The direction seat confirmed that Chris is the Client of both invented products and that his standing acceptance covers the exact builds. The finish line also proves that a different Client's release waits for their acceptance. [Acceptance in the finish line](https://github.com/cbusillo/direction/issues/194#issuecomment-7244710936)
2. An ordinary data release targets 30 seconds or less on the back-soon page. A longer measured window is shown before acceptance. Chris, November 28, 2026, “lets go with 1”. [Release interruption](https://github.com/cbusillo/direction/issues/194#issuecomment-7243588057)
3. A candidate starts quietly with outbound connections closed and jobs off. It cannot cause a second outside effect while the old instance is serving. This is the direction seat's summary of the quiet-start rule carried into the plan. [Release plan](https://github.com/cbusillo/launchplane-next/issues/83)
4. Launchplane starts a PBS backup of the product's LXC before maintenance and checks its completion. It takes and checks a snapshot in the release window before changing the base. The host runs regular scheduled backups. Launchplane pins the last healthy accepted release's snapshot. [Release backup timing](https://github.com/cbusillo/direction/issues/194#issuecomment-7460452106) · [Snapshot retention](https://github.com/cbusillo/direction/issues/194#issuecomment-7464313444)
5. Each kind supplies one scrub and an independent check. Products declare their integrations. The check runs after every testing update. Only approved test connections may return, outgoing mail stays blocked, and a failed check keeps the candidate closed. Chris, November 28, 2026, “yes”. [Scrub](https://github.com/cbusillo/direction/issues/194#issuecomment-7243840724)
6. A requested build opens an invitation once it passes testing and refresh. A newer requested and ready build can replace an unanswered invitation. The rejection keeps the Client's words, and a retry of the same build reuses its acceptance. Chris, November 28, 2026, “agree”. [Invitations](https://github.com/cbusillo/direction/issues/194#issuecomment-7243979466)
7. People sign in through Authentik and Clients are matched to the product. Agents use individual machine identities and cannot accept. Only the Director marks a product Live. Chris, November 28, 2026, “Agree”. [Identity](https://github.com/cbusillo/direction/issues/194#issuecomment-7243608710)
8. A Live settings change first takes a snapshot. A changed destination is checked privately. The earlier setting remains available. Settings changes need no acceptance. Chris, November 28, 2026, “agree”. [Live settings](https://github.com/cbusillo/direction/issues/194#issuecomment-7244710936)
9. Testing restores the newest checked production backup, then scrubs and checks it. Production data more than 24 hours old at invitation requires a new backup. Retrying the invitation reuses its result. [Fresh testing data](https://github.com/cbusillo/direction/issues/194#issuecomment-7243956607)
10. Testing serves until the replacement passes. The switch may sign testers out and lose unsaved work. Existing previews keep their edits. New previews copy refreshed testing. A hold has no timer. A testing override records who and why and keeps the displaced data. Chris, November 28, 2026, “agree”. [Testing and previews](https://github.com/cbusillo/direction/issues/194#issuecomment-7243871875)
11. An administrator attaches a host. Launchplane proves and switches to the replacement certificate while the existing one is valid. A person acts on renewal failure. Chris, November 28, 2026, “yes”. [Host attachment and renewal](https://github.com/cbusillo/direction/issues/194#issuecomment-7243676901)

## Open, and who settles it

**Chris decides**

12. How a product that cannot run two instances at once is released. Discord Blue holds one Discord connection and one shared state folder. Its new instance may start, but must not connect or write state until the old one has stopped, and then catches up what arrived in the gap. Its health can only be checked once it has connected, so it is checked after the old one stops, and a failed check puts the old one back. That gap is normal and does not turn the status page red. Blocks the release of Discord Blue, or any product like it.

**The builder measures, then Chris decides**

13. How long cloning a database and updating it take at real size, and whether PostgreSQL 18 can clone a database without copying it on this file system.
14. Whether the file store is shared or cloned in a move, and how the database and file store are kept consistent with each other.
15. Whether a container manager such as Dokploy is needed at all, or Docker and a reverse proxy directly are enough. Measure the first move both ways where that is cheap, and report what each needed.
16. How much disk and memory several previews use at once, and what pausing one actually frees.

**The builder proposes in the step that needs it**

17. What a product description contains and where it lives.
18. How the four commands are called, and where they live for a kind other than Odoo.
19. How a running instance reports which product, lane and build it is.
20. How a build proves which repository and commit it came from.
21. What marks which instance is serving after a crash during the switch, and what Launchplane must record to finish or abandon a half-done move.
22. How the status page shows a failed move separately from a lane's health, and what clears it.

## What exists today

The control host runs the Odoo addon with its own PostgreSQL and filestore and a separate executor from the same image. Scratch runs the product containers, proxy and route gate. The test beds use fixture products and invented data. An earlier Odoo build can serve a newer database only if it passes the checks on that data.
