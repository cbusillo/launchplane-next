# Launchplane

Launchplane is the control layer that puts a product's builds onto its sites, keeps their data safe, and records a Client's decision to release. Agents use it through an API.

A product can be maintained without anyone touching Launchplane. That is the test of every change here.

Clients file and discuss issues, see their products, and accept their releases. Each Launchplane job gets a screen as its API becomes available.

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

On the fresh `launchplane` guest, run `sudo ./scripts/deploy-production /path/to/settings.json` from the clean checkout selected for the install. The guest needs the house base with Docker Compose. The seat supplies the HTTPS address, the NPMplus source address as seen by the guest, and the Authentik application. For the first public address, register the exact redirect URI `https://launchplane-production.shinycomputers.com/auth_oauth/signin` and bind the application only to Chris's Shiny admin group and the `Launchplane Clients` group. The shared Odoo sign-in requests `id_token token` and requires a verified email for the first account link.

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

Use the real values from the seat. In Authentik, use the application's own issuer and select an RSA signing key for RS256. Launchplane verifies that both tokens belong to this application before looking up the user. NPMplus terminates HTTPS and forwards to port 8780 on the guest, preserving the requested hostname and supporting WebSockets. Turn off request logging on the NPMplus route. The OAuth callback carries tokens in its query. Odoo's web and WebSocket ports listen on loopback. The installer starts the sign-in proxy after setting up Chris's account and the Launchplane product row. Opening the address starts Shiny sign-in and lands on Launchplane Home. The HTTPS address only accepts browser sessions for this install. A [seat's call with its key](#reach-launchplane-as-a-seat) and these paths are the exceptions. `/client-bar` tells a Client's Testing site what its [release bar](docs/odoo.md#show-a-release-on-the-clients-testing-site) shows. It only reads, and without that release's pass it says nothing. `/house-assistant` lets a test site say that [someone wrote to its House Assistant](docs/odoo.md#hear-people-who-write-to-the-house-assistant). It takes none of their words. `/mail_resend_inbound/webhook` lets Resend say that [an email has come](#receive-replies). It only adds that email to a list.

The installer builds the image on the guest unless `launchplane-control:COMMIT` is already there. Only a published build can [move to its own release](#move-the-control-site-to-its-own-gated-release) afterwards. So first pull that commit's published image by its digest and tag it `launchplane-control:COMMIT`.

Repeat the same command with the recorded revision and unchanged settings to finish an interrupted install. It reuses the recorded local image ID, database and filestore and checks the sign-in configuration again. Changed settings are refused; they must go through the verified release path. A missing recorded image or a pending offline upgrade refuses the installer; finish the recorded upgrade or recover the exact recorded image first.

### Read the host's backup

Set **Backup file** on the product form to the name of the host's status file without `.json`. The host's monitor sends its observation to an infrastructure-owned local writer, which atomically replaces the file in `deploy/odoo/private/host-backups/`. Launchplane mounts that directory read-only. The file contains `subject` (the host monitor’s identifier for the production data it checked), `checked_at`, `valid_until` and `newest_at` as timezone-aware timestamps, plus the host's `max_age_seconds` as a positive integer. Set `newest_at` to null when the host found no complete replica. Set the expiry from the monitor's cadence.

Home reads the file again on refresh and compares its subject with the serving production data set. Set `LAUNCHPLANE_CONTROL_DATASET` in the control deployment's `.env` to the host's recorded control data set. An absent, expired, unreadable or mismatched publication shows **Backup unknown**. While Home is open, expiry appears only in its normal status update. A readable publication with an overdue or missing copy shows **Backup problem**. The host owns scheduled backups. Launchplane checks each release's PBS backup separately. Keep the installed control database and filestore mounts and the local archive used by offline upgrade recovery. A release keeps the mounts the installed `.env` selects. A staged `private/control-data.yaml` changes nothing until adoption sets `LAUNCHPLANE_CONTROL_DATA_COMPOSE=private/control-data.yaml` there.

## Release production Launchplane

A build that passed the full suite is Launchplane's only ordinary self-release. A pass of the pull request's head counts for its merge when the files are exactly the same ([Chris's decision](https://github.com/cbusillo/launchplane-next/issues/1142#issuecomment-8288010416), and [how it is checked](#run-the-suite-before-the-merge)). The Studio runs the suite and publishes the pass. Then [release the control site through its own gate](#release-the-control-site-through-its-own-gate).

The Launchplane seat installs the Studio launcher from the clean landed checkout under its existing lock. The launcher starts the Studio cases at once, while GitHub is still checking, building and testing the same commit. It looks at GitHub every minute. A failed GitHub job stops the running groups, returns their pairs and names the failed case. A failed Studio case ends the request without waiting for GitHub, whose own jobs run on so that a repeat request can use them. Each Studio run takes one booking on the Studio before allocation and holds it through the last verified retirement. The runner builds a clean image template once from the tested commit. The runner balances the remaining ordinary cases by module into five batches using the available case timings. Cases marked `independent` can go to different batches. Untimed cases still join the run. Each scenario marked `isolated_bed` keeps its own group. Eight workers take the longest remaining batch or isolated group and give each a fresh pair. The template carries images and packages. Each pair sets up its own database, credentials and fixtures. Before setup, the runner waits up to 30 seconds for both guests to answer SSH from the runner and prove their allocation. A test group that fails before its first test starts gets one fresh pair after verified retirement. A final group failure stops new groups while active groups finish.

```sh
watch=/Volumes/Developer-Artifacts/task-evidence/direction/builder-watch
lockf -t 0 "$watch/.nightly.lock" /bin/sh -ec '
    install -m 0755 scripts/nightly-bed-suite "$1/nightly-bed-suite.sh.new"
    mv "$1/nightly-bed-suite.sh.new" "$1/nightly-bed-suite.sh"
' sh "$watch"
cmp scripts/nightly-bed-suite "$watch/nightly-bed-suite.sh"
```

To request a release, run the installed launcher on the Studio, with a commit on main that includes the qualification cutover and the production HTTPS origin. Use the previous launcher under the same lock to qualify an earlier commit with a full Studio run.

```sh
"$watch/nightly-bed-suite.sh" MAIN_COMMIT PRODUCTION_ORIGIN
```

#### Run the suite before the merge

To save the wait after a merge, name the head of a pull request's branch instead. The branch must hold all of main.

```sh
"$watch/nightly-bed-suite.sh" BRANCH_HEAD PRODUCTION_ORIGIN
```

The launcher starts the full hosted trial on that branch, runs the Studio cases and keeps the result on the Studio. It publishes nothing. After the merge, request the merge commit as above. The pass counts without another run when all of this holds:

- The commit merges exactly that head, its files are the same, and nothing landed on main in between that the head didn't hold. The live server checks this again itself.
- CI on main passed, with the DNS cases, and published the image. The hosted groups run on main again. The launcher doesn't wait for them, but one that has failed by then stops the release.
- The published image holds the same files and settings as the image CI published from the head. Only dates, the run and attempt labels, and the commit each image names as its own may differ. The files that name it are compared with the commit taken out.

Otherwise the launcher says why and runs the full suite on the merge commit. A pass is never carried further than that one merge. The serving version decides what it accepts, so while an older one serves, or production doesn't answer, the merge commit gets its own suite.

#### What the launcher checks

Before booking the test servers, the Studio asks the public release-status endpoint for the serving revision. When it answers, the launcher lists the changes and refuses an older or unrelated commit. For a legacy endpoint that answers without revision support, supply the verified serving SHA as the third argument. An unexpected response stops the request. If the endpoint is unreachable or returns an HTTP error, the launcher can still test the repair and publish its passing receipt. It leaves the serving check to `control-move`.

After the Studio cases pass, the launcher waits for GitHub if it is still running, up to 90 minutes from the start. It then reads every GitHub report. GitHub must have completed the hosted groups, the DNS cases in ordinary CI and the production image for that exact push to main. Missing or failed evidence stops the release. When everything has passed, the launcher publishes the receipt. It installs nothing. If GitHub infrastructure fails, use **Re-run failed jobs** on the hosted workflow, or re-run the `tests` job for an ordinary CI report outage. Request the same commit again after the jobs complete. The launcher uses each job's latest attempt and preserves results from untouched jobs on the same commit. A rerun that repeats the hosted planning job must report the groups it planned afresh. A failed Studio case names the case and stops the release. A repeat request for the same commit runs the Studio cases again and uses the completed GitHub results without starting any GitHub jobs. If the test servers are busy, request the same commit again when they are free. The IDE inspection runs independently on a private copy of the tested commit. Its output is in the run’s inspect.txt. A repeat request for a commit that already passed changes nothing. An older request cannot replace a newer qualified commit on main.

The Studio advances the protected `bed-suite-passed` branch after the hosted and Studio checks pass. The receipt's first parent is the commit on main it lets through. `bed-suite-pass` names the tested commit, which is that one or the head it merged. `bed-suite-pass` accounts for all collected cases, including each allowed fixture skip. `bed-suite-image` names the run, attempt and image digest the Studio verified after the tests. `control-move` pulls that digest and checks those labels. It refuses a receipt that doesn't name its image, doesn't report every case, or sits on main itself.

The launcher's terminal `FAILED` line points to the run evidence and follows the attempt to retire its beds. The allocator makes the pairs in a Proxmox pool that holds only test servers, with a key that reaches only that pool. Each test server number has its own fixed IPv4 address and card address, so runs take none from the test network. The allocator accepts SSH only from the host key Proxmox created. The checks keep their bed names for TLS and use the assigned addresses, so a cached DNS answer from an earlier allocation cannot hold up a fresh pair.

For a private proof, collect the cases with `python -m tests.nightly_results --collect COLLECTION REVISION`. Run `python -m tests.nightly_beds POOL_SETTINGS BED_SSH_IDENTITY COLLECTION OUTPUT --group GROUP` through the checkout's uv environment. Collection writes the group plan beside the case list, and the groups GitHub runs. `tests/hosted_bed_plan.py` names the modules GitHub can run. A new or renamed case in one of them runs there without being listed, unless it is marked `studio_only`. Of `test_bed_odoo.py`, only the cases named `test_first_start…` can run there. Every other case runs on the Studio. A group name is the test module, the module and the case with a space between them for a case marked `independent`, the full case name without a parameter suffix for a case marked `isolated_bed`, or the module and the shared name for cases marked `isolated_bed(shared_as=NAME)`. Repeat `--group` to choose several groups on one pair at a time, and add `--reverse` to reverse the order. To time a full private run, use `--qualify REVISION RUN --durations PREVIOUS_TIMINGS` in place of `--group`. This runs up to eight pairs at once and prints the receipt to standard output. The launcher alone publishes it.

`POOL_SETTINGS` is a private JSON file with the Proxmox origin, node, pool, storage, container image, network card, gateway, certificate file and the command that prints the pool's token. Give the gateway with its network size, such as `192.0.2.1/24`, and leave the address out of the network card. The gateway must also answer name lookups, and nothing else on that network may use host numbers 10 to 49 or 200 to 249. A run needs nothing installed on the host: it makes its own template from the stock container image, clones the pairs from it and removes everything at the end. A pair starts only while the host has memory and processor time to spare. If a run dies, or the booking reports a retirement failure, the next run removes what it left before it starts.

Prepare the control binding on the bed with `executor-tls/control/guest.json` and `proxmox-ca.pem` and the assigned bed credential. The binding identifies the Proxmox origin, node, storage, VM ID and hostname. [Control LXC backup decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7465689406)

If an offline recovery of the installed layout closes the door after its signed-out write check, repair the door. In the upgrade directory named by `offline-backups/activating`, clear `door-rejected` and use its `serving-image` with `./upgrade-offline`. This repeats the signed-out check on the current data.

### Move the control site to its own gated release

The Launchplane seat runs this once on the control guest. The installed checkout and the serving image must both carry `launchplane.control_adopt`. The guest needs [its backup binding](#release-production-launchplane) first. Its data disk needs free space for two more copies of the database and one of the attachments.

From `/opt/launchplane-odoo/deploy/odoo`, finish any recorded upgrade, then run:

```sh
sudo ./production/adopt-control
```

People see Back soon while it runs. The command stops the installed site, copies its database and attachments, checks the copy, and starts the web part, the worker, the host reader and Odoo's scheduled jobs on it. Then it points the sign-in door at the private proxy, opens it and compares the answering revision. The old containers and their data stay stopped and unchanged, and Compose no longer starts them, also after a reboot. From then on the server says what it runs every few minutes, which [Launchplane's own Testing](docs/odoo.md#launchplanes-own-testing-and-previews) needs.

While it copies, `sudo ./production/adopt-control --undo` puts the installed site back on its own data. Once the copy is checked and the new parts start, they may write, so undo is refused. Run `adopt-control` again to finish.

### Release the control site through its own gate

Run this on the control guest, with the full commit ID from the suite receipt:

```sh
sudo ./production/control-move MAIN_COMMIT
```

The command checks the publication, sets that commit's own scripts and settings aside, saves the Odoo request and starts `launchplane-control-move.service`. The new containers are made from those settings. Once the new build serves, its scripts and settings replace the ones in `deploy/odoo`, and the sign-in door and boot services are refreshed. If the release goes back or stops, the server's files were never touched. `private`, `tls`, `executor-tls` and `offline-backups` are never replaced, and `.env` doesn't change. A reboot resumes a saved request, and so does the same command. If the reboot comes while the copy is being updated or just after the switch, the release can end on the earlier build with today's data. Ask for the same commit again. Read the result with `journalctl -u launchplane-control-move.service`. A new version that fails after the switch goes back to the earlier build on today's data. If that can't be proved safe, the site stays on Back soon and the request names the control administrator.

Each image adds its commit to Odoo's version, such as `20.0-c89d32220a1b`. So a page that was open during an update shows Odoo's own notice, "The page appears to be out of date", with a **Refresh** button, within about two minutes after it has connected again. An update that changes no page file shows nothing: the image dates each page file by its content, because Odoo compares dates. The update makes the page files at its end, which takes a second or two. If it can't, its log says so, and the notice waits until somebody opens the first fresh page. Testing and previews always wait for that page. Odoo keeps the message for 24 hours, so a page that slept longer doesn't get it.

### Put a good build back by hand

Use this once the control site has moved, when Launchplane is down or a release is stuck and `control-move` can't finish it or go back. A person runs it on the control guest. Nothing starts it by itself. The recovery steps for the installed layout above no longer apply after the move.

From `/opt/launchplane-odoo/deploy/odoo`, list the builds that passed the full suite, then name the full commit of a good one from after the move:

```sh
sudo git -C private/control-release-source.git log --format=%s --grep='^Bed suite passed' bed-suite-passed
sudo python3 production/emergency.py GOOD_COMMIT
```

The list is there after the first `control-move`. Before it changes anything, the tool waits for a new checked PBS backup and snapshot, and refuses without them. Then people see Back soon while it stops the site, puts the build on today's data and checks it. It never puts old data back and runs no Odoo update. A stuck release ends as Failed in Launchplane, and the next release starts with `control-move` as usual. If the command is cut off, run it again. `control-move` waits while it works.

If GitHub can't be reached, the tool uses the suite results and images already on the guest. After a release that worked, those are the version that serves and the one before it.

- **The build can't run on today's data:** Back soon stays up. Another good build may still work. Otherwise Chris decides. Don't restore a backup.
- **A release may have been cut off while its changes were going into the main data:** no build can mend this. The tool changes nothing and starts the release again so it can finish. Follow it with `journalctl -u launchplane-control-move.service`. If it can't finish, Chris decides.
- **Someone who is not signed in could use the site:** the door is closed again. Find out why before you run the command again.
- **Sign-in could not be checked:** the door is open. Check the site from outside right away.

### Send billing papers

The Director adds a sending-only Resend key under **Keys**, in **Resend, billing emails**. It sends only an agreement, invoice or statement that the Director sends by hand, and the signed copy when a Client signs. It never starts the release email below, and the release email's key never starts this one. The same key may sit in both files. The email comes from `billing@` at the domain of the company's email address in Odoo, under the company's name. That domain must be verified in Resend. Replies go to `billing+` and the paper's number at `in.` the same domain, see [Receive replies](#receive-replies). Without the file, a paper says that it was not sent and why. [What the Director sees](docs/odoo.md#billing)

### Receive replies

Replies come in through the shared add-on `mail_resend_inbound`. Before the first paper goes out, do both of these, or replies are returned to the sender or wait at Resend:

1. In Resend, add `in.` at the company's domain with **Receiving** on, and publish the records it shows.
2. Put the key in `deploy/odoo/private/receiving.env` as one line, `RESEND_INBOUND_API_KEY=` and the key. It needs Resend's full access. Root owns the file, and nobody else can read it. Launchplane takes it at its next update.

To have replies within seconds, also add a webhook in Resend for the event `email.received`, to `/mail_resend_inbound/webhook` at the address people sign in at. Put its signing secret in the same file as a second line, `RESEND_INBOUND_WEBHOOK_SECRET=` and the secret, which begins with `whsec_`. This is the only address for it past the sign-in. A call without Resend's signature is refused, and a signed one only adds the email to the list. Without the secret the address answers 404.

Odoo also asks Resend every five minutes, so nothing is missed when a call doesn't arrive. Without the key nothing is fetched, and Resend keeps the mail for 30 days. Testing and previews never fetch. [What happens to a reply](docs/odoo.md#billing)

### Send the release email

The Director adds a sending-only Resend key under **Keys**, in **Resend, release emails**. Only the worker opens it, and it sends only the email that a release waits for a Client. Launchplane has no mail server, so Odoo's own mail stays off. The email comes from `launchplane@` at the domain of the company's email address in Odoo, so that domain must be verified in Resend. Replies go to `launchplane@in.` at the same domain. Without a key nothing is sent. A failed delivery is tried again while the release still waits. To stop these emails, tick **Stop using it** on the key.

A product's recorded Client gets the email even before their first sign-in, so recording a Client on a live product is enough to email them once the key is there. Before a first sign-in, the email goes only to an address that belongs to one such Client, and never to one whose account was archived. Launchplane can't see the `Launchplane Clients` group, so add them to it first, or the link leads to a refused sign-in. Before adding the key, list who could be emailed in the Odoo shell:

```python
from odoo.addons.launchplane.client import client_address

for product in env["launchplane.product"].search([]):
    print(product.name, "|", product.client_id.name, "|", client_address(product.client_id) or "no email")
```

Add the key only when the Director has named every Client on that list and each address is right.

### Send Down and recovery alerts

The Director adds the Discord webhook URL under **Keys**, in **Discord, alerts**. Without it, delivery stays off. The files that held these three keys before are read once, when the worker starts and the key has no value yet. Changing such a file later has no effect. Remove the old `private/alerts.env` after moving its URL. With a public Launchplane origin, managed notices open the product's row on Home and public checks link to the product's form. Production uses its configured origin; on a bed, set `LAUNCHPLANE_NOTICE_ORIGIN` to the control site's public origin to include links. Otherwise notices have no link. The worker retries failed delivery while fresh checks still support the notice. An interruption after Discord accepts a notice can repeat it on the next run. A release that fails sends one message to the same channel. It names the site, links to it and says which version is running, or that Launchplane can't tell. That covers going back, hotfixes and Prelaunch sites too. A release someone cancelled sends none, and a site that went down after the failure sends only its Down message.

The infrastructure seat installs the [address check units](deploy/monitoring) on prox-01 and puts `src/launchplane/down_alert.py` at `/usr/local/lib/launchplane/down_alert.py`. This timer uses the existing heartbeat's Discord credential. The prox-main heartbeat still monitors the host. Look for the address check in `journalctl -u launchplane-address-check`. The last observation and delivery state live at `/var/lib/launchplane-address-check/state.json`. Beside it, `history.json` keeps what visitors got for eight days. prox-main copies it every minute to `deploy/odoo/private/host-backups/launchplane-watch.json`, and Home draws Launchplane's own line from it. A broken or missing history never stops an alert.

The public address check reads the release status and expects the sign-in redirect. A release is quiet for up to ten minutes from the first observation, from Back soon until the site is open again, and one missed look in between changes nothing. A release that needs a person alerts immediately, even when sign-in still works. An unreadable release status counts as a failed sample, not a recovery. When the address answers but Launchplane has stopped checking Live sites for about five minutes, the same Down notice says so, and the usual one follows when checks return. The sign-in redirect carries this in its `X-Launchplane-Checks` header, so it doesn't need the worker. A pause, an update or a site whose jobs are off doesn't count as stopped. prox-01 shares the site's router and ISP. A shared-uplink outage can prevent Discord delivery.

## Odoo on bed 1

Open [the requests](http://launchplane.shiny:8701/requests) or [the host inventory](http://launchplane.shiny:8701/running). Both answer from the installed Community 20 addon. Each inventory request reads scratch over mutual TLS. If scratch cannot be reached, the call returns 503 with the error. Sign in through Authentik to open [Lanes](http://launchplane.shiny:8701/odoo/launchplane-lanes), [Instances](http://launchplane.shiny:8701/odoo/launchplane-instances), and [Data Sets](http://launchplane.shiny:8701/odoo/launchplane-data-sets). Refresh a list to read the host again.

The addon lives in `addons/launchplane`, the project addons path in the house image. Bed 1 starts it independently with `launchplane-odoo.service`. On control, run `./upgrade-offline --guard systemctl restart launchplane-odoo` from `/opt/launchplane-odoo/deploy/odoo` to restart Odoo and its dedicated PostgreSQL. The Compose project keeps database `launchplane_odoo` and the Odoo filestore in separate named volumes. Its `private/` files supply the database passwords and its `tls/` directory supplies the scratch client certificate and key. The factory administrator’s password login is disabled. To apply the bed’s sign-in settings, run `./configure-sign-in` there. It reads `sign-in.json` with `web_base_url` and an `authentik` object containing `base_url`, `client_id`, `admin_group`, and `group_claim`. Chris signs in at [Launchplane on bed 1](http://launchplane.shiny:8701/odoo/launchplane-instances). After the first sign-in, set `admin_login` in the bed’s `sign-in.json` to the Director’s exact Odoo login and run `./configure-sign-in` again. This marks the existing named administrator as `launchplane.production_admin`; it grants no groups and does not mark the factory administrator.

## Moves on the Odoo worker

The Odoo web process admits a move for a registered product. A separate worker from the same image reads the committed request and switches the lane through the host gate. Use a bed administrator’s Odoo bearer with the `launchplane` scope for `GET /requests`, `POST /lanes/<product>/<lane>/move`, `GET /requests/<id>` and `POST /requests/<id>/cancel`. Send `{"build":"<image>"}` for a website without a publisher, or `{"run":<number>}` for a published website or Odoo product. The run must verify against the publisher in the product’s Odoo record. A Launchplane Agent may admit a routine publishing run to testing or its verified numbered preview. Under a testing or preview lane URL, POST an empty object to `copy`, `maintenance/begin`, `maintenance/end`, or `retire`. Retirement keeps the data unless the body names one `delete_data_set`. Bearer requests cannot retire production. Admission returns 202. Poll its Location for the result. Replay an `Idempotency-Key` to read the same request. Use the gated release path for production. Reopen production through the gated release recovery. The Odoo deployment currently starts two HTTP workers per available core plus one, separately from the move worker. [Publisher setup and first start](docs/odoo.md#publisher-credentials-for-the-addon)

Launchplane requires a signed-in, authorized caller to read its data. When control PostgreSQL is stopped, `/running` and `/requests` return 503. If PostgreSQL hangs during Odoo dispatch, Launchplane is down.

## Refresh a testing lane

An administrator or a Seat holding the product posts an empty object to `/lanes/<product>/testing/refresh`. Launchplane restores the newest eligible PBS archive of the running production LXC into private testing storage and uses the build currently serving testing. The archive must match the serving production build, settings and data set. If there is no eligible archive at most 24 hours old, Launchplane takes a new backup first. [Restoring a backup is its check](https://github.com/cbusillo/launchplane-next/issues/728#issuecomment-8124265967), so a new one does not wait for the backup server's own verification. One the server found damaged is never used. Age starts at capture. Production stays open throughout the refresh. Testing refreshes only when a person or an agent asks. A new version, a release request or the age of the data never does it. A testing copy is only for testing and new previews. It cannot prove a release backup or serve as a production rollback point.

The worker scrubs the copy, applies the lane's settings and checks it before switching. A website that isn't Odoo brings [its own cleaning step and check](docs/data-sets.md#clean-a-copy-of-live-data). The switch may sign people out. The worker retires the displaced data after the new copy serves, except when a hold or override keeps it. A detached snapshot remains available while an existing preview depends on it. Deleting the last dependent preview's data frees that storage. The refresh request reports restore conflicts and keeps a failed verification visible until a successful check clears it.

Staff can set a testing hold. A caller who can access that product's testing lane can clear it. Home and the site page show it, and the Director ends it there with **End hold**. Use `POST /lanes/<product>/testing/hold` and `{"keep":true}` or `{"keep":false}`. A hold waits for the tester and lets maintenance proceed. An administrator can refresh over a hold by passing `{"override_reason":"The tester finished checking the data."}`. The request records the actor and reason.

Send the settings to change to `POST /lanes/<product>/testing/settings`. A JSON null clears a setting. The Odoo product description supplies the valid parameter values, credential references, scheduled action IDs and approved HTTPS endpoints. Put the approved test credential files in the control deployment's `tls/testing-settings/<product>/testing` directory. The API saves the file names. An administrator or Launchplane Seat with the product can save approved choices on the testing lane. Sizing still requires an administrator. An explicit testing Deploy applies saved choices on a private copy of checked Odoo testing data, including for the same build. Saving a null and deploying again clears the choice. Automatic moves use the last committed choices. Start a legacy import with empty settings and no background service. The background service runs the selected jobs after the switch and reaches the declared HTTPS destinations through a separate network.

For staff sign-in, declare test OAuth providers under `odoo.testing.sign_in_providers`, keyed by the installed provider's Odoo external ID. Each declaration gives the test client ID, authorization and validation URLs, and optionally a data URL and scope. The validation and data URLs need matching approved HTTPS destinations with their test IP addresses. Set `sign_in_provider` to the approved external ID. The private copy clears copied login tokens and enables only that provider. The testing web part can reach its approved sign-in destinations after switching.

Each preview has its own web address, and a sign-in application accepts only the addresses it lists. To let people sign in to previews, add `preview_client_id` beside `client_id`: the client ID of an application that accepts `https://pr-<number>.<the product's preview address>/auth_oauth/signin` and is open to the same groups as Testing's. From its next version, a preview uses the sign-in Testing runs, through that application. It gets a way out to the sign-in server only. It takes none of Testing's keys, scheduled actions or services. Without `preview_client_id`, previews have no sign-in.

An agent can use Launchplane's own Testing and previews in a browser as the Director can ([Chris, December 30, 2026](https://github.com/cbusillo/direction/issues/194#issuecomment-8230593892)). A copy lets in the agent account in the Authentik group `Launchplane Watch Viewers`, which also opens the sign-in applications of Testing and previews. The group holds one account, and adding another is the Director's decision. The copy makes the account when it first signs in, with the Director's roles, and again after a refresh. Production refuses any account in that group, even if Authentik lets it through. Both applications must send the `groups` claim and the same subject for one account.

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

Declare product-specific text anonymization under `odoo.testing.anonymize`. For example, `{"res.partner":{"email":"fixture-{id}@example.invalid"}}` replaces stored contact emails, including inactive records. An empty string clears the field. The private copy applies these rules during scrub and checks them again after any update. A new preview inherits the verified copy saved by its product's last testing refresh, however old that is. An existing preview keeps its data.

If an integration stores credentials in its own Odoo model, clear those fields through `odoo.testing.anonymize` or the integration's Odoo neutralization. List known public metadata whose field name resembles a credential under `odoo.testing.safe_fields`, for example `{"x.integration":["x_public_key_label"]}`. The check names models with populated credential fields or undeclared columns. Gitleaks scans stored values, including declared safe fields, and reports the matching rule and field names. The copy stays closed until both checks pass.

People keep their passwords and two-factor setup on a copy, so they sign in to Testing and previews as they do on the live site ([Chris, December 30, 2026](https://github.com/cbusillo/direction/issues/194#issuecomment-8226427630)). A changed password reaches Testing at its next refresh, and a preview when it is deleted and opens again. Copies send no email, so where a site asks for a sign-in code by email, a person without an authenticator app can't finish signing in there. Scrub removes API keys except [seats' test keys](#one-key-for-launchplane-one-for-its-copies), OAuth tokens, passkeys, trusted devices, IAP accounts, session files and queued notifications. It removes tokens from copied links and embedded JSON, and replaces copied live-chat guest tokens. The filestore stays with the database.

A plain update of a checked testing copy or preview also clears sign-in tokens, trusted devices, passkeys, API keys, sharing and invitation tokens, browser push subscriptions and queued bus and push notifications before checking the copy. Testers may need to sign in again and request new links. Leads, messages, inbox read state, files and visitor history stay on the copy. Anonymous visitor and chat guest identifiers change.

When a product's migration leaves retired columns containing old text or binary data, declare the exact table and column names under `odoo.testing.retired_columns`. The scrub removes those columns from the disposable copy. A declaration that matches an active Odoo field stops the scrub.

On an allocated throwaway bed, `setup-bed-tests` uses the scratch guest's data folder. For testing refresh, prepare the invented production LXC with its [scoped Proxmox token and PBS binding](docs/copying.md#attach-a-disposable-bed). Lanes and Requests show testing-copy status, holds and reasons for waiting. Home reads the host's published scheduled-backup status separately.

## Move production settings

For Odoo, declare the web part's private file names under `odoo.production_secrets` and the jobs part's under `odoo.production_jobs.settings`.
Each name has a row under **Keys** in the menu and on the site's page. The Director opens it, pastes the key and saves. The change waits there as **New one not applied** until **Apply to the site** or **Discard**.

**Apply to the site** keeps the serving build and takes the production backup before the site briefly goes to the Back soon page.
Launchplane checks the candidate before switching. The web and jobs parts receive their keys from the same saved set.
**Use again** takes an earlier value of one key, and is applied the same way. A release names its set of keys, and the set stays as long as the site does. Going back to an earlier version keeps the keys the site has now.

The list never shows a value. Launchplane locks it as soon as it is saved, and [only the worker can open it](#the-root-key). The site gets its keys as private read-only files at `/run/launchplane-secrets/<name>`.

A key can have an end date. Replacing the key clears it, unless you enter a new one. Starting 30 days before it, **Needs you** shows a line that links to the key.

A website that isn't Odoo names its web part's environment variables under `production_settings`, each with the private file that fills it, for example `{"MAIL_KEY":"mail-key"}`. Its background service names its own under `background_service.production_settings`. Each part gets only what it names. Before the first release, the host operator puts those files in the production settings directory at `<product>/production`. The worker takes them over when it starts. After that, use **Keys**. Launchplane checks that the serving build answers `health_path` with the new values before visitors reach it. With no database, that is a second copy and the site stays up. With one, the site goes to the Back soon page, as an Odoo site does, and keeps its data. Testing and previews never get these values, so a form there with no value of its own should say that it was not sent. Launchplane hides each value wherever it shows text, so keep public settings and short common words in the build.

A key that leads somewhere, such as a mail service, a payment account or another database, is a destination. List its file under `production_destinations` with a check:

```json
{"mail-key": {"command": ["node", "check-mail.js"], "endpoint": {"hostname": "api.mail.example"}}}
```

The check is a command in the website's own build, started through the image's entrypoint. It must only read, and it ends with 0 only when it has confirmed that the key leads where the site means it to. It gets the private values of the part that names the file, or the web part's when both do. It reaches only the database copy and its `endpoint`. Launchplane runs it before visitors reach the site when the key is new, has changed, or fills a different setting. Until the first change saved on **Keys**, it runs at every release, because the host operator can still edit those files. If it fails, the earlier keys keep serving. Launchplane never shows what the check prints.

Whoever writes the product description decides which keys are destinations. A key that leads nowhere, such as a signing key, needs no check. When unsure, list it. A listed key with `null` instead of a check is refused.

Testing for a website with a database gets its own values for the same names. The host operator puts those files in `tls/testing-settings/<product>/testing` in the control deployment. A name with no file there is not set on Testing. A changed file or a removed name reaches Testing with its next version. Never put a live key there.

For Odoo, list destination fields under `odoo.production_destinations`. Each entry names the product's read-only `model` and `method`, with an `endpoint` if the check needs an outbound connection. The method uses the mounted files and returns `True` only when it has confirmed the intended destination. Launchplane runs it on the private candidate data before switching. A changed destination with a missing or failed check leaves the earlier release serving.

When adding a key to a running product, declare it first. On **Keys**, add the missing key, then save and apply the change before releasing the new build. Each build receives only the files it declares. Launchplane checks any newly used destination before opening the new build.


### The root key

Saved keys are in Launchplane's database, [locked](https://github.com/cbusillo/direction/issues/194#issuecomment-8294079262). Anyone with the database can add a key, and only the worker can open one. It uses the root key, a file the worker makes when it first starts: `.root-key` in the volume `odoo-private-settings`, which no other part mounts. The worker never makes a second one. If the file is missing later, saved keys stay locked until it is back. The sites keep running, because each has its keys in its own container.

Keep a second copy of the root key outside the server. To compare the two, run `python -m launchplane.sealed` with each as its input. It prints a fingerprint and never the key. On the server, in the worker's container:

```bash
/venv/bin/python -m launchplane.sealed < /run/launchplane/odoo-private-settings/.root-key
```

Launchplane's own keys for email and alerts are in the same list. The ones it needs to start, to update or to rescue itself show **Kept on the server**.

## Request a release

A new build on the default branch goes to Testing by itself within a few minutes. It waits while Testing is on hold or in maintenance, while a Client is reviewing the last version, and behind work someone asked for. If Testing runs another build when that is over, the newest one replaces it. To keep an older build there, hold Testing. A build that failed there or was stopped is not sent again. A product joins after its first Testing deploy and leaves when Testing is retired. An Odoo version that reaches Testing is then [checked on fresh live data](#check-a-version-on-fresh-data). When that build runs on Testing and passed, a site’s page lists what's new and the Director presses **Release**. The page reads production, Testing, the newest build that passed on the default branch, and the changes merged since the running version. The window says what happens next and reads all of it again. If anything changed since the page read it, the window says so and starts nothing. **Release** in the window opens the same request as the API call below. The page then follows it until it is live. It leaves Testing's version and data alone. When nothing newer is ready, the new version is still being tested or failed on Testing or on fresh data, its pass is more than 24 hours old, work is under way, or updates are paused, the page says so and offers no **Release**. **Check again** checks the version once more. A product without a publishing workflow starts its release through the API.

Routine Testing work that has never started stays queued when a Client accepts or the Director starts a hotfix. Work already underway still blocks them. A completed move retrying its invitation leaves Testing available for a newer deployment. Staff holds and open Client reviews still apply.

To ask to release a product, include `"release_changes":"What changed since production"` in its testing move. Put the build on Testing first. The request moves nothing on Testing. If Testing doesn't run that build, it didn't pass there, or something about Testing is wrong, the request ends and says so. While anything else waits or runs on Testing the request is refused; ask again when that has finished. A check of the version doesn't refuse it. The release waits for the check. Put the name of the release on the first line. A leading `Client change:` is left out of what people read. A Director agent with product access can open the request directly. Include a `release_source` link to the conversation or issue when useful. A [linked pull request's note](docs/odoo.md#merge-a-change) supplies the first line when the release points to that change. **Details** on the review shows the person who asked, when it was sent in the Client's time zone and the exact verified build. The request alone cannot start a release. The [acceptance rules](#what-cannot-be-undone-and-what-guards-it) apply to the exact build.

Under the Director's standing acceptance the answer is the release itself: one request on production, from the ask until the build is live. It waits there until Launchplane has read both servers and recorded the acceptance, and nothing on production changes before that. Until then it holds up no other work. It is refused while other work waits or runs on production. If anything else changes production while it waits, it ends and says so. When the Client must decide, the answer is a request on testing that holds the question, because a Client has up to 24 hours and production must stay free for other work. The release starts with its own request when they accept.

Whoever accepts a release chooses when it goes live: **Now**, **2:00 AM** (the next one, in the Client's time zone) or **Pick a time**. This is the same for websites and Odoo products, for a Client who accepts and for the Director who presses **Release**. The release waits until that time, then makes every release check again and starts. If something else is in the way then, such as other work on the site or a pause, it starts when that ends, for up to an hour. A release more than an hour late doesn't start by itself. Discord gets one message, and the page says why if Launchplane knows, and offers **Change time**. Nothing on the site has changed, and the earlier version keeps running. **Now** has no such limit, and a release that has begun its own work finishes. If the server is running another backup, the release waits, says so and goes on by itself when that ends. The site stays up while it waits. With a picked time, that hour counts here too. With **Now**, it reads as stuck after two hours. Until it starts, whoever accepted it can use **Change time** to move it or start it now. A Client stops it with **Reject**, and the Director with **Cancel**. A newer version can take a waiting release's place. The window then says so and starts from its time. Saying yes ends the waiting one in the same step, so the two can never both go live. Nothing is replaced without that yes, so a release asked for through the API is still refused while one waits.

Under **Release hours** on the Client’s contact card, an administrator can set a business-hours calendar and time zone. Without a time zone, Eastern applies. The hours cover all of the Client’s products and never block or move a release. With hours set, the window says whether the chosen time is during business hours, within an hour of them, or outside them. During business hours and the hour on each side, **2:00 AM** is already chosen. Without hours, **Now** is chosen and nothing is said about the time. A Prelaunch site always starts with **Now**. If a Client's release stopped before it changed anything and is asked for again, it keeps the time the Client picked while that is still ahead.

A release asked for through the API names no time. Under the Director's standing acceptance it waits for the next 2:00 AM if the site is in business hours or the hour on each side. Otherwise it starts right away.

The Accept window shows how long the last successful release paused the site. It records who decided, their choice and any reason. The same release checks apply in every case.

A normal testing move has no release intent. When the Client must decide, a passing requested build opens the release review once it has passed on fresh data. The request answer's `release_review` gives the review number, wait and next actor. A Client who has signed in before receives one Odoo inbox notice, regardless of email preference. Once Launchplane has [its mail key](#send-the-release-email), a Client also gets one short email for each version, with what's new and a link to [their Testing site](docs/odoo.md#show-a-release-on-the-clients-testing-site). A Client who has never signed in gets it too, and their first sign-in opens that release. Until the Client has the notice, the email or a sign-in since, the request says they have not been told. If the assigned Client changes, request the release again for the new Client. Each Client can see only their own release-related requests. The worker releases an accepted build through the production gate. Refreshing Testing continues a release request that is still waiting or under review. It never starts a new one, so after a release or an expired review, request the release again.

If a Client-accepted release fails or is cancelled before sending the switch, request the same build again from testing. Launchplane keeps the Client's decision and runs the production checks again. If production changed or Launchplane cannot confirm where the earlier attempt stopped, the Client gets a new review once Launchplane verifies what is serving production.

An unanswered review expires 24 hours after the original invitation. Testing can move on and the release requester can send a fresh review. The Client can still accept a version they rejected, however late, with **Accept after all** on that version. It is a new answer, checked like any other. If the version needs a new check on fresh data first, which takes a few minutes, the page says so and Launchplane asks the Client once more when it passes. A yes never waits for a check. Once Testing has another version, or a newer release took its place, the page says that it can't go live anymore. Putting the same version on Testing again with the same settings keeps the review.

The Client can change **Accept** to **Reject** until the accepted release starts, or if it ended before the switch. Rejecting cancels a waiting release. While a server is away, a reason can't be checked for passwords and keys, so it isn't saved. A release that waits for its time still stops, and the page says so at once. Any other rejection has to be sent again later. Launchplane keeps both answers with their words, times and exact build. While the release runs and after it is live, the page says it is too late to reject.

Until a Client release is committed, an explicit [Prelaunch](#words) release uses the Director's standing acceptance and the same production checks. Launchplane records the build and releases it without asking the Client. If a hold stopped the request before standing acceptance was recorded, the request ends and says so. Clear the hold and request the release again.

For a product's first prelaunch release, attach a separate empty production host with its LXC backup binding. Request the release from the tested build. Launchplane checks the empty lane, takes and checks the guest's PBS backup and LXC snapshot, then starts the tested build and checks it before opening the route.

For Odoo, the tested build must serve from a data set whose clean first start completed. A testing refresh on a confirmed empty Prelaunch guest reports that there is no production data to restore. After production has data, testing refresh uses the ordinary checked restore.

### Check a version on fresh data

For an Odoo product, or a website that [cleans its own copies](docs/data-sets.md#clean-a-copy-of-live-data), already released through Launchplane, each version that reaches Testing is checked by itself within a few minutes. Launchplane restores a production backup at most 24 hours old beside Testing, removes private details, updates the copy to the version, starts it and checks it. Then it deletes the copy. [Testing keeps what people entered](https://github.com/cbusillo/launchplane-next/issues/728#issuecomment-8127450632), and a testing hold does not stop a check. If no backup is fresh enough, Launchplane takes one. Each check starts from live data as it is, never from a copy another version updated.

A pass counts for that exact version, that backup and the settings Testing has. It stops counting when production switches or Testing's settings change. If production switches first, the version is checked again. If several versions arrive close together, the newest is checked, and one that arrives during a check stops it. Launchplane never repeats a check because the data got older, since each one can take a production backup. **Check again** on the site's page or a new release request does it. A testing refresh is for the people trying the version and doesn't count as a pass.

Previews still start from the copy saved by the last testing refresh. A check saves nothing for them.

### Retire a Prelaunch rehearsal

An Agent or administrator can reset Prelaunch production. Post `{}` to `/lanes/<product>/production/retire` with a bearer and an `Idempotency-Key`. Poll the returned request. Reuse the key to read the same request. After a failure, retry with a fresh key. The worker reads the remaining route, containers and data from the host. Production retirement never accepts a data set to delete.

A hold on production, other production work or a committed Client release prevents retirement. A hold on testing protects testing and stays in place. An Agent can replace a queued Prelaunch testing move with a newer request. A move already running keeps its turn.

Retirement removes the route and application containers, stops initializers and databases, and sets the data aside without deleting it. Retirement never waits for visitors or a backup. If storage is unreadable, the storage operator restores access. If an overlay is mounted or sealed, the host operator checks the interrupted move and lets [merge recovery](docs/copying.md) finish before retrying retirement. Keep the original files and the overlay intact. To rehearse again, request a Prelaunch release from testing. A database rehearsal starts with fresh data. Every release needs the usual checked backup and snapshot.

For a Prelaunch bot, the host operator must stop its production containers before retirement. The next rehearsal reuses the bot’s retained production state volume.

Between rehearsals, Data Sets still lists the retained data. When the assigned host confirms that only the retired data remains offline, Launchplane leaves the site out of the lane and address checks. A confirmed empty Prelaunch host needs no retirement, even if an earlier release succeeded. A new release request for the same build still gets a fresh first release. Live production never qualifies.

### Go live

When the product is ready for real use, the Director sets **Stage** to **Going live** and requests the tested build through the same testing move. That release needs the Client's acceptance of the exact build even if it already serves the Prelaunch site.

Recovery from a failed First live switch can reopen the earlier Prelaunch site. The product stays in Going live until a production switch succeeds, unless the Director picks another stage.

The Director can put a wrong **Stage** right from the same place. Picking a stage releases nothing by itself. A release starts only when its acceptance fits the stage:

| Accepted while the site was | Can start while it is |
| --- | --- |
| Prelaunch, by standing acceptance | Prelaunch |
| Going live | Going live or Live |
| Live | Live |

A waiting release goes ahead as accepted if the stage is put back before its turn. If its turn comes first, it ends without changing the site, and the build has to be requested again. A takeover and a hotfix need Live. A rollback follows the table for the release it returns to. If a release that already switched stops because of the stage, put the stage back and choose **Try again**.

Setting **Live** straight from Prelaunch doesn't open the site to search engines or its Live connections. To do that, set **Going live** and release the build that is already there.

To roll back to an earlier Prelaunch release before going live, finish canceling any pending Client release and have the Director set **Stage** back to **Prelaunch**. A committed Client release keeps the Client acceptance requirement.

For a product with a database, the invitation gate needs a pass of the requested build on [fresh data](#check-a-version-on-fresh-data). If there is none, it queues a check. No review opens and no release starts until that check passes. A website without a database and a bot have no data to check on, so this never holds them. A first Prelaunch release has no production data yet, and a takeover checks its own copy of the old site's data. A temporary hotfix needs no pass. The Client gets the full review window once the build passes. Accepting after a rejection keeps the same proof during the original review window. Acceptance saves the accepted description and the proof with the production request. The worker rechecks that proof even if testing now serves a newer build.

When the Director is the recorded Client, an explicit request from testing records standing acceptance for the exact tested build on both the first live release and later Live releases. The same production checks and release hold apply. A hold stops the next change and never keeps a site closed.

A stateless website's review binds the verified testing build and the current production release. Changing either before acceptance requires a new review. Production still requires a checked PBS backup and LXC snapshot before the switch. See [The move](#the-move) for the release checks.

PBS may prune the archive a check used after the version passes. The recorded restore proof still applies.

If the release backup becomes unreadable before the merge, Launchplane reopens the original and records the wait. The request can continue after it verifies its PBS backup. A newer accepted review for another build can replace the waiting request once the original is serving.

To ship a temporary hotfix, the signed-in Director posts the exact tested image as `build` and the outage reason as `reason` to `/lanes/<product>/production/hotfix`, with a CSRF token and an `Idempotency-Key` header. The hotfix starts right away and uses the same backup and production checks. It needs the build to pass on Testing, but no pass on fresh data. It needs an earlier Client-accepted build to return to unless it replaces a Client-accepted release that switched and became stuck behind Back soon. A hotfix can replace a release that is still waiting for its time. While releases are held, the Director can confirm the current hold for one hotfix. Admission and the worker check that hold. Every other release stays on hold and a waiting release keeps its place. If the Client keeps the hotfix, the waiting release needs a new review against the new production build. After the hotfix ships, Launchplane sends the Client an Odoo inbox notice and shows the Director's reason on the review. **Keep** keeps the hotfix. Reject records the Client's reason and queues the same gated rollback described below if an earlier accepted build is available. Otherwise the fix stays live and Launchplane sends the Director the rejection in Odoo. The rollback checks the earlier accepted build on current production data before opening. It requires the production snapshot and PBS backup.

If a release, hotfix or rollback leaves a database site on Back soon, the Director can start a hotfix from its production lane once the failed attempt has stopped. The same tested build can be tried again if it never switched. A build that failed in public needs a different fix. Launchplane verifies the closed route and current data, backs up the site and checks a fresh copy before switching. The control site uses its own recovery path.

For a rollback, a rejected hotfix or a temporary hotfix, Launchplane stops before merging the Odoo copy if the update removed a populated table or a column with a saved value. Test a fix that keeps those fields and start a hotfix. This check cannot detect deleted records or overwritten values inside surviving columns, including edits to views. Ordinary accepted releases do not run it.

A standalone rollback starts with a new request from the signed-in Director. Launchplane records who started it, and the release worker checks that record before moving production. For a Live product, the earlier release must be verified and accepted by its current Client. Launchplane refuses if there is no such release. A product in Prelaunch can roll back to an earlier verified Prelaunch release. To start, post the production request number as `number` with a CSRF token and an `Idempotency-Key` header to `/lanes/<product>/production/rollback`. The worker uses the earlier release’s recorded build digest and checks a new PBS backup and LXC snapshot. It checks the earlier build before switching and uses an overlay of today's data for a product with data. If the earlier build fails its checks, Launchplane checks and reopens the release that was serving. If it cannot reopen that release safely, visitors see the back soon page. A successful rollback supersedes the undone acceptance. Returning to that build takes a new Client decision. Repeating a completed rollback confirms what serves through the host and public check. The Director can cancel through a signed-in, CSRF-protected POST to `/requests/<number>/rollback/cancel`.

If Launchplane cannot confirm the public page after the switch, it reads the page up to four more times. If the answer is still uncertain, the route stays open and the Director can choose **Try again**. The worker keeps the same request, build and data. It starts no new jobs until the public check passes.

If the public check confirms a failure after switching and before jobs start, production goes back into maintenance. The earlier build can return automatically only if its checks pass and the database position is unchanged. If the position changed, repair the fault and choose **Try again** on the site's page. This retries the same accepted build and settings on the current data, including after a settings-only change. A PostgreSQL restart is safe for this retry when the same database and storage are verified and the log has not gone backwards. A switch recorded without a cluster ID requires the original PostgreSQL process. Missing evidence keeps the site closed.

If scheduled jobs fail to start, the serving site stays open. On the site's page choose **Try again** after repair. You can also request another release, hotfix or rollback. The jobs retry only applies to the current release.

The optional `database.address` sets a DNS alias on the new data set's isolated network. An accepted release that changes the alias follows the same backup and check path. The [confirmed settings decision](#decisions-for-the-rebuild) covers same-build changes separately.

## Upgrade the installed control site

Use `deploy/odoo/upgrade-offline sha256:<image ID>` on the assigned control bed for a change that needs an addon migration. On an installed production control site, a new manual offline upgrade can only use the recorded image ID, for recovery; a different build needs `control-move`. The production recovery also closes and checks the sign-in door. The upgrade stops admission and the executor, writes a paired PostgreSQL and filestore archive in `offline-backups/`, and verifies the files referenced by Odoo before starting the migration. All Launchplane addons are updated with HTTP and scheduled jobs off. The web first answers a health check inside a private container. The public web opens once the backup can no longer be restored by the upgrade command, followed by the matching executor.

To qualify a published image on an existing bed, pull the verified digest, look up its local ID with `docker image inspect --format '{{.Id}}' <image@digest>`, and pass that ID to `upgrade-offline`. This updates the database before launching the matching web and worker. The upgrade finishes after the executor starts serving.

If the upgrade fails while its backup is pending, retry with the same image ID or run `./upgrade-offline --restore` from the installed `deploy/odoo` directory. Restore uses the pending upgrade's verified archive and previous image. Both public roles stay stopped across a reboot while the backup is pending. If starting the public roles fails, run the command again with the image it reports to finish opening the site. This command applies to the assigned test bed. Restoring a Live control database requires the Director’s decision.

While an offline upgrade is pending or activating, operator commands that write to the control database or filestore report the upgrade and how to finish or restore it. Run manual control-data commands from the installed directory with `./upgrade-offline --guard` before the command.

On a bed that ran the prototype, the upgrade also stops, disables and removes that service and its installed command. Replace bookmarks and API URLs on port 8700 with the Odoo URL on 8701. The browser opens **Launchplane → Lanes** at `/odoo/launchplane-lanes`. API callers use the same request and inventory paths with a scoped Odoo bearer.

A fresh bed gets its paired scratch attachment through `./scripts/setup-bed-tests`. The web and executor use separate credentials. See [the bed settings](docs/what-is-running.md#choosing-the-test-bed).

## Client issue reports

Open **Helpdesk → My tickets** (or `/my/tickets`) and click **New**. Choose your product in **Team**, enter a subject and description, attach any screenshots and submit. Retrying the same form opens the same ticket. A Client's ticket opens as an Odoo form at `/odoo/helpdesk.ticket/<id>`, and links to the older page lead there. They read replies there, write with **Send message**, and close the ticket with **Mark as done** or **Cancel ticket**.

From a lane request, **Report a problem** opens the Helpdesk form for that registered product and links the ticket to the request. **Reports** opens Helpdesk filtered to that request. A Client finds **Report a problem** on a release's own form, under **Answers**, once that release is on its way. Rows under **Activity** open the request only for staff and administrators.

Each product has one Helpdesk team. Its team leader owns new reports and receives a to-do. Staff open **Helpdesk → Tickets** to handle reports. Use **External** in chatter to reply to the Client, or add an internal note for staff. What a Client writes reaches the inbox of the staff who follow the ticket, whatever their email preference. A Client gets no notice of a reply. Staff can drop files into chatter. Clients can attach files in the ticket form or with the paperclip beside a reply. A ticket and its screenshots require a signed-in viewer with access to the product. A file on an internal note also requires access to that note.

The Authentik groups `Launchplane Clients` and `Launchplane Staff` map to Odoo backend groups. Client model permissions must be explicitly assigned to `launchplane.group_client`. On production, the sign-in links accounts that already exist. Only someone in the `Launchplane Clients` group whose verified email is a product's Client gets a new one, on the first visit. Someone who is also in another Launchplane group doesn't get in this way. A Client signs in again each day, so taking them out of the group shuts them out within a day. To do it at once, archive their user in Launchplane too. Clients see their own products and reports and the people on them. Staff and administrators who are also Clients keep their staff access. On first company sign-in as a Client, including when the company assigns the Client group after an earlier sign-in, Authentik must supply a verified email matching exactly one existing contact named on a product. The same account uses that contact. Later sign-ins keep the established link. A fallback contact created by Launchplane is removed after relinking only if it has no other references. If the match is missing or ambiguous, sign-in stops without creating a user or contact and staff resolve the link.

## Archive or delete a site

Both are in the menu on a site's registration. **Delete** is for a site added by mistake. Odoo refuses once the site has a lane, a request, a check, a ticket or any other history.

**Archive** is for a site that is finished. The site itself is not touched. Launchplane stops checking it, stops alerting, stops updating Testing and refuses new work, and the confirmation says so when the site is live or still running. Work already running finishes. A release that has not started waits until the site is back, and its Client can't accept it before then. The Client can still answer a hotfix that is already live. The site's Client no longer sees it, but can still read and send reports about it.

An archived site keeps its name and gives up its addresses. To bring it back, filter registration by **Archived**, open the site and choose **Unarchive**. Checks start again by themselves. If another site has taken an address, Odoo says so and the site stays archived.

## Questions and decisions

A Launchplane Seat is an Odoo user with API access. In Odoo Users, clear the Internal Users filter to find a Seat. Assign **Held products** on its **Access Rights** tab. Leave the list empty for a seat that only asks questions. The same scoped key works on the Launchplane bearer routes and JSON-2 at the control API address. Without a login on the control server, a seat calls [Launchplane's normal address](#reach-launchplane-as-a-seat). Seats own their questions and conversations, and their name appears on moves and release requests.

Run the seat command inside the control site's web container, which knows its own configuration. Its key files go to an existing private directory owned by the Odoo user.

```sh
odoo launchplane_seat create example-seat "Example seat" --product example-shop --key-file /private/keys/example-seat
odoo launchplane_seat rotate example-seat --key-file /private/keys/example-seat-next
odoo launchplane_seat test-key example-seat --key-file /private/keys/example-seat-next
odoo launchplane_seat disable example-seat
```

Supply one `--product` per initial assignment. Keys go to new owner-readable files and have no end date. `create` makes two: the seat's own key, and beside it a [test key](#one-key-for-launchplane-one-for-its-copies) in a file ending in `.test`. `rotate` replaces only the seat's own key. `test-key` makes or replaces only the test key. Each revokes the key it replaces. Disabling an account revokes both and preserves its attribution. The upgrade carries the shared account and its current products across. Disable it after its callers have moved to individual seats. Turn capture uses its own user and key. If the shared account also runs capture, move that caller to its own Turn Capture user before the upgrade.

A seat asks the Director a question through the API. It creates a `launchplane.question` with `subject` (the headline), `why`, `choices` (two to four, each with a `label`, an `outcome`, and `recommended` and a `reason` on exactly one), `senior` (what a senior developer would say), optionally `you_do`, `due` and `checked`, and either `product_id` or `step`. `product_id` takes the name of a product the seat holds, or its number. When an answer would change a decision made under another question, send that decision's `id` from `GET /decisions` as `replaces_id`, say what changed and what it costs in `replaces_why`, and add `"keeps": true` to each choice that leaves the older decision as it is. Each field's help, read with `fields_get`, says what belongs there. A question that breaks the form is refused with every problem listed.

A new question rings on each device where the Director allowed notifications, without a sound, with the seat's name and the subject. A tap opens it. Questions within a minute of a ring don't ring again. It rings again when the seat replies to what the Director wrote on it, or sends a reading of it. What a seat adds to a question that already waits for him, or that he has answered, doesn't ring. On an iPad or iPhone, add Launchplane to the home screen, open it there and choose **Enable** beside **Turn on notifications** in the chat menu. Testing and previews never ring, because a copy runs only approved jobs.

Every question that waits for him is also an activity of his, so Odoo's clock counts it on every page, and a press there opens it. It goes when he answers, when he writes back, and when the seat withdraws it. The app's icon shows the clock's number. A new question raises it while the app is closed. An answer on another device lowers it when the app is next opened. A question that didn't ring, because another had just rung, counts from the next ring or the next time the app is opened. Chat messages don't count.

The Director finds it in **Needs you**. Each choice is a button, and `action_choose` records its label as his answer and tells the seat. It does no other work. Once a question has an answer, the page shows it with **Change answer**, and Launchplane refuses a choice that does not come from that change. The box under the conversation writes back instead, with words, pictures or both. He pastes a picture or picks one: PNG, JPEG, WebP or GIF, up to 10 MB. It stands in the conversation, and the seat reads its name, such as `question-2001-812`, after his words. His message is kept exactly as written, never counts as a decision, and moves the question to **With a seat**. A seat with a live conversation hears it there as `Q2001, not an answer yet: …`, or `not a new answer` once the question has one. It returns to **Needs you** when the seat replies with `message_post`, sending only `body` and `message_type` `comment`. A settled question is marked **Answered** or **Withdrawn**. Once a question has an answer, his follow-up moves it to **With a seat** and the seat's reply returns it to **Answered**. Only a new reading brings it back to **Needs you**. A changed answer is a new decision that replaces the old one. **Retract answer** puts nothing in its place: the question waits for him again, and his answer stays on record as retracted. It works however late, and a seat with a live conversation hears of it there. If the answer had replaced an older decision, that one is in force again. It can't undo what a seat already did.

When he answers in his own words, in the seat's chat, typed in its terminal or written on the question itself, the seat closes the question with them. It creates a `launchplane.decision` with `question_id`, `reading` (the answer as one plain sentence that stands without the question) and `words` (his words, copied exactly; a part of his line is enough). It counts at once.

- Launchplane looks for the words in a line of his in that seat's own chat, written after the question was asked and after the last thing he did on it, or else in the newest thing he wrote on the question, signed in. Without such a line nothing counts, and the refusal says so. What a seat reports that he said is the seat's line and never counts here.
- The page shows the sentence, his whole line, and what the seat had said before it. The chat says what was answered, with a link to change or retract it.
- It works only on the seat's own question, and only while that has no answer. A line from a session that an agent started never counts.
- Launchplane can't judge whether the sentence says what he meant.

If a message he wrote on the question only seemed to decide something, the seat asks him with a reading instead: it creates a `launchplane.decision` with its `reading` and the `turn_id` that holds his words. A seat reads the turns he wrote on questions from `launchplane.turn`. The reading shows as a line in the conversation. **That's right** records the reading as his decision. **Not quite** sends it back to the seat. On a question that names an older decision, the reading also says with `replaces`, true or false, whether his words replace it.

The question page shows him what his answer would replace: the older answer, its date, his words then, and what changed. Only his answer links the two, and only a choice or reading that replaces. An older question whose answer was replaced points to the newer one and is changed there. An answer that keeps the older decision decides nothing of its own, so `/decisions` lists only the older one. When his words keep part of it and change part, send a reading with the whole result and `replaces` true. If he changes the newer answer to one that keeps the older decision, that one is in force again. A seat can only name a decision in force, on a product it holds or on no product.

A seat takes back its own unanswered question with `withdraw`, sending `ids` and a plain `reason`. The question leaves **Needs you** and stays readable under **Withdrawn** with the reason, the seat's name and the time. Withdrawing counts once and records no answer or decision, and the choices cannot be picked while the question has no answer. An answered question cannot be withdrawn, nor one on which he wrote something the seat hasn't replied to. If the Director writes back, the question goes to **With a seat**, and the seat's reply returns it to **Withdrawn**. His words from elsewhere can still be recorded with a reading, before or after a withdrawal.

A seat reads the result from the question: `waiting_on` (`you`, `seat`, `answered` or `withdrawn`), `answer`, and `current_id`, the decision in force. Whose turn it is comes from the order of the messages and decisions, so nothing stores it. Only the Director can answer: in a signed-in browser session, or with what he types in [the seat's own terminal](#a-live-conversation-with-one-seat): a numbered answer, or his own words that the seat names. Confirming a seat's reading takes the signed-in page. Clients do not see questions or decisions.

`lines` is the question's conversation as data, oldest first. Each line has `id`, `from` (`seat`, `director` or `launchplane`), `kind`, `text` and `at`. Launchplane's own lines are a `reading`, an `answer`, a `retraction`, a `withdrawal` or a `note`; the rest are a `message`. An `answer` also has its `decision_id`, and `stands`, which is false once that answer was replaced or retracted. An answer that keeps an older decision stands too; `GET /decisions` lists the older one.

### A live conversation with one seat

A seat's Claude Code session can talk with the Director in Launchplane's own chat, through [Discord Blue's Claude client](https://github.com/cbusillo/discord-blue). It is off until the seat is switched on:

```sh
odoo launchplane_seat chat example-seat
odoo launchplane_seat chat example-seat --off
```

This opens one private chat between the Director and the seat. Point the client's `server_url` at `/agent-session/connect` on Launchplane, and its `token_file` at the seat's own key. From outside, the live site takes only a seat's own key there, and a copy only a test key.

- What is typed in the terminal, and each finished answer, shows in the chat. A line that Claude Code's own record marks as written by a person stands under the Director's name, with the small word "terminal" below it. The client has to say so for each line. Anything else that starts a turn, such as a scheduled prompt, and everything from a client that doesn't say, comes from the seat and starts with "Typed in the terminal:". Only a line that the client says a person typed can answer a question. A message from another session isn't shown.
- A finished answer shows its Markdown: headings, lists, tables, code and links. HTML in it stays plain words, and a picture becomes a link, so it can neither run nor load anything. A link to a file on the session's computer is plain words too. The rules for questions read the answer as the session wrote it.
- The Director answers the seat's open questions in its terminal, and it counts at once. The choice alone is enough, such as `yes`, for the question the seat asked last, when that question starts with its Q number, such as `Q2001: Should it ship?` or `Q2001: Keep a month of backups.`. It stays asked through later answers that ask nothing, messages from other sessions and scheduled checks. It ends when the seat asks anything else, in the same answer or a later one, when the session waits for something in the terminal, or when the Director writes. Otherwise the line is nothing but numbers and choices, such as `Q2001 yes` or `2001 yes, 2002 keep 14 days`. A number below 100 needs its Q, because `5 yes` may answer a point in the seat's own list.
- The question says it was answered in the terminal and quotes the words. The chat says what was settled and which older decision that replaced, and links to **Change answer**. When one answer in a line can't count, the others still do, and the chat and that question say why. When a numbered answer comes with other words, none of the line counts, and they say that too. Nothing typed in a session that an agent started answers a question.
- What matters stays in the chat in full, at its place. Between two such messages stands one thin line, "In between · 6:12 to 9:22 PM". Opened, it shows in order of time what the seat wrote there: short texts on its way, gray and indented, and the ends of turns that were routine. They never ring or count as unread. Short texts are no messages: Launchplane keeps them by themselves, checks them for secrets like messages, and deletes them after 30 days.
- The line above the box is always there. It says whether the seat works, since when it's idle or not connected, how many questions and permission prompts wait for the Director, or that none does. Until it knows, it says nothing about them.
- The seat says what is routine. Its program, `chat@launchplane` 1.3.0 or newer, reminds the session at each prompt. An end that starts with "Routine:" folds into the line, without that word, and every other end stays in full. The word never counts in a turn that the Director started or joined. Short texts on the way need 1.4.0.
- For a seat with an older program, who started a turn decides. What the Director started stays in full. What a job, another session or the seat's own timer started folds, and a check without news isn't shown at all. When nobody knows who started it, it stays. So does the first news after an answer to the Director.
- With an older program, a check without news is one that a timer started and that doesn't start in bold.
- A turn stopped in the terminal counts as over once Claude Code has waited at its prompt for a minute. With a program older than 1.4.0, the seat seems to work until its next turn ends.
- The seat's open questions stand beside the chat with their buttons. Where there is no room, the button in the line above the box leads to them, and the list of chats folds away. A numbered answer written in the chat counts by the same rules as one typed in the terminal. The choice alone doesn't count there. An answer pressed on a question, here or on its page, is written into the chat in the Director's name, so the session hears it.
- The Director's seats have their own tab, **Seats**, in Discuss and in the chat menu, in a fixed order by name. They no longer stand under **Chats**. The blue mark beside a seat counts its questions that wait for him, also where he muted the chat.
- Two switches stand at the top of that list. **All seats** shows the questions of every seat, newest first, each with its seat's name; **This seat** is the other way. **All** shows every question, newest first, or why it was withdrawn; **Open** only what waits. The list starts at **This seat** and **Open** each time.
- An answered question becomes one line with its answer, in the same place. What the answer leaves for the Director to do stays below it. A press opens the question again, where the answer can be changed or retracted.
- A picture that the session sends with Claude Code's `SendUserFile` shows in the chat where it was sent, with its caption, and one he pastes in the terminal shows at his own line. In a turn he didn't start, it belongs to that turn's update. PNG, JPEG, WebP and GIF show, by what is in the file, up to 10 MB each. Anything else, and a picture that didn't arrive, shows its name and that it can be opened in the terminal. Each is deleted after 30 days; the words stay. **No client sends them yet.**
- The Director can add pictures to a message: PNG, JPEG, WebP or GIF, up to 10 MB each. The session gets the words and, for each picture, a line that says where to fetch it. Launchplane can't check a picture for secrets, and it deletes each one after 30 days; the words stay.
- A question's number in a seat's answer, such as `Q2001`, leads to the question. **In the chat** on the question's page, and the small button beside each question in the list, lead back: to the first line that names it, or else to where the chat was when it was asked.
- Questions in Launchplane start at 2001, so no number is also that of a decision recorded on GitHub.
- Only the Director, signed in, can write there. A message waits while the session is away and gets Odoo's two ticks once the client has it. When a different session takes over the chat, what waited for the one before isn't handed to it, and the chat says so. What he writes while no session is there goes to the next one. Files other than pictures, messages over 16,000 characters and anything that looks secret are refused, and a sent message can't be changed. When the client refuses a message, the chat says so. Odoo's ticks can't skip one message, so they show on it too once a later one arrives.
- A session that an agent started is refused, and so is one without a label. A copy of Launchplane lets it in, so an agent can try this there. A copy starts switched off.
- One session holds the conversation. Another one with the same key gets it once the first ends, or after two silent minutes. A replaced key is cut off within 30 seconds.
- A session's permission prompt shows [in the chat too](#allow-what-a-session-asks). When it uses Claude Code's own question window, the chat says that it waits in the terminal.
- When another run of the client takes over a conversation that hadn't ended, the chat says so.
- The session also hears when [someone waits for the House Assistant](docs/odoo.md#hear-people-who-write-to-the-house-assistant) on a product the seat holds. That line says it isn't from the Director and doesn't show in the chat.
- Each session hears once about each request on those products that has been at work for 30 minutes: its number, what it is and since when. Time spent waiting in line, for a planned hour or for a person doesn't count. Nothing is stopped, and that line doesn't show in the chat either.

Known limits of the client: it cuts a line at 32,000 characters. A client that offers `event_receipts` numbers its lines and keeps each one until Launchplane confirms it, so a broken connection or a restart loses none and shows none twice. It holds up to 256 in memory, so what waits is lost when the session itself ends first. An older client counts a line as delivered once it is sent, and lines sent into a connection that has just broken are lost from the chat. They stay in the terminal.

### Allow what a session asks

When a seat's session or one of the Director's own asks for permission, its chat shows the session, the folder and the whole command, with **Don't allow** and **Allow once**. The prompt stands in the terminal at the same time, and the first answer counts. So nothing waits for Launchplane.

- For an edit, the file, the old lines and the new lines each stand by themselves. Another tool shows its name and everything it gets, each part by its own name. A number, a yes or no, a list, a group and an empty part say what they are.
- A shell command that is to run in the background, without the sandbox or with a time limit says so. With a setting that Launchplane doesn't know, it's left to the terminal, and so is an edit.
- One press answers that one prompt, for exactly the words on the page. There is no "always allow". Several prompts each have their own buttons.
- Only the Director can press, signed in on the live site. No key can, and words written in the chat or typed in the terminal never count. Testing and previews don't offer prompts.
- The buttons take a press once the card has stood still for a second.
- A prompt is left to the terminal when it is too long to show whole, may have a secret in it, or would change how the session goes on, such as leaving plan mode. So is one that could be read in two ways, or with characters that could mislead: only plain ones and accented letters can be allowed here. The chat then says so and why.
- Nothing is allowed by waiting. A press goes to the session once, within 30 seconds or not at all. If the connection breaks, the session offers again what it got no answer to, and the buttons come back. If it got the answer and only its confirmation was lost, the chat says that it doesn't know, and the terminal does.
- A prompt that comes back with other words under the same number is closed.
- The card stays, with who answered and when.
- A prompt that has waited 20 seconds rings once on the Director's devices, without saying what it is about, also when the chat is muted. An alert stays on the device after the prompt was answered elsewhere.

What it can't prevent: whoever holds the Director's unlocked phone, or can use his signed-in browser, can press. And Launchplane shows what the client says that Claude Code will run.

### The Director's own sessions

The sessions the Director starts himself talk with him in Launchplane too, each in its own chat. They all share one account and one key:

```sh
odoo launchplane_seat create own-sessions "Session" --own-sessions --key-file /private/keys/own-sessions.key
```

Point the client's `server_url` and `token_file` at the same address and at this key. `disable` closes all of these chats to the sessions, and `rotate` replaces the key.

- Any agent on that computer could use the key, so it can only hold these conversations. It reads no record and files or settles no question, and every other address refuses it.
- The launcher says who started a session with `DISCORD_BLUE_SESSION_KIND=director`. Any other label, or none, is refused and makes no chat. This tells sessions apart; it doesn't stop an agent that lies.
- A chat is called after the session's title and its folder, such as `Fix the door (workshop)`. Its first line says where the session runs.
- These chats stand below the seats in the **Seats** tab, the newest first. After `/clear` the same chat goes on, and a line says so.
- When a session ends, or after a day without a sign of it, its chat moves to **Ended** below them. That line is folded, without a number, until the Director opens it. It holds the last ten, the newest first; search still finds the older ones. One in which neither the Director nor the session said a word takes no place there.
- An ended chat can be read but not written to, and says so. Resuming the session brings the chat back up.
- A chat is muted from its first line, so it neither rings nor counts on the app's icon. The bell in the chat turns that off, also for when the session is resumed.
- Turns, updates, Markdown, pictures, waiting messages and permission prompts work [as with a seat](#a-live-conversation-with-one-seat). A picture's name carries a proof, so only the session that was told of it can fetch it.
- A question's answer written or typed here doesn't count. Answer it in its own seat's chat, in that seat's terminal, or on the question.

To record a reply from Claude Code, run the capture tool with the scoped `launchplane.capture` bearer in `LAUNCHPLANE_CAPTURE_TOKEN`.

```sh
uv run python -m launchplane.turn_capture <launchplane-url> <transcript.jsonl> <entry-id>
```

The tool returns the turn number. The seat names it as `turn_id` in its reading, and the page quotes the whole reply. Only the Director sees captured turns.

### Reach Launchplane as a seat

A seat calls Launchplane's normal HTTPS address with its key, from anywhere. A call without a key is treated as a browser's, as always. Keep the key in a private file and put the file's path in the seat's settings, never the key itself. In bash or zsh, this reads the decisions in force without showing the key to other programs:

```sh
LAUNCHPLANE_KEY_FILE=~/.config/launchplane/seat.key
seat_call() {
    local key arg live='^https://launchplane-production\.shinycomputers\.com/'
    local copies='^https://(launchplane-testing|pr-[0-9]+\.launchplane-preview)\.shinycomputers\.com/'
    if [[ $1 =~ $live ]]; then key=$LAUNCHPLANE_KEY_FILE
    elif [[ $1 =~ $copies ]]; then key=$LAUNCHPLANE_KEY_FILE.test
    else echo "Start with a full address on Launchplane, its Testing or a preview." >&2; return 1; fi
    for arg in "${@:2}"; do
        if [[ $arg == http*://* ]]; then echo "One address at a time." >&2; return 1; fi
    done
    if [[ ! -r $key ]]; then echo "This seat has no key in $key. The control operator makes it with launchplane_seat." >&2; return 1; fi
    curl -sS --fail-with-body "$@" -H @<(printf 'Authorization: Bearer %s\n' "$(<"$key")")
}
seat_call https://launchplane-production.shinycomputers.com/decisions
```

### One key for Launchplane, one for its copies

A seat can use Launchplane's own Testing and previews as it uses Launchplane, with its test key. The call above picks the key by the address: the seat's own key goes only to Launchplane, and the test key only to its Testing and previews.

```sh
seat_call https://launchplane-testing.shinycomputers.com/decisions
```

- Launchplane refuses a test key, and a copy refuses a seat's own key. Each says which one to send.
- The test key comes along with every refresh and every new preview, and a new build keeps it. Replacing the seat's own key doesn't touch it.
- A copy made before the test key existed doesn't know it. Refresh Testing, or delete the preview with its data so it opens again. A refresh of Launchplane's own Testing always takes a new backup first, so it knows the key.
- Disabling a seat ends both keys on Launchplane at once. A copy that already exists takes the test key until Testing's next refresh, and an open preview until it is deleted.
- One test key opens every copy of Launchplane. Copies hold real names and tickets, so if a test key leaks, replace it, refresh Testing and delete the open previews with their data.

| Call | What it does |
| --- | --- |
| `GET /decisions` | Every decision in force, newest first: `id`, `question` (its headline), `answer`, `decided_at`, `product` or `step`, and `replaced`: the question, answer and time it took the place of, and `why` when that was another question. |
| `GET /seat-files/…` | A picture for that seat, as a file. `chat-812` is one the Director added in the seat's own chat. `question-2001-812` is one he added on question 2001, only for the seat that asked it. Retracting an answer deletes the picture that came with its words. Each picture goes after 30 days, and the words stay. One of the Director's own sessions gets a longer name. What doesn't exist and what belongs to another seat get the same 404. Anything that is no picture, or is larger than 10 MB, gets a 415. |
| `GET /lanes` | The products the seat holds. |
| `GET /lanes/<product>` | [The state of a product the seat holds.](#read-the-state-of-a-product) |
| `GET /lanes/<product>/release` | Whether a release is offered now, and if not, why. |
| `GET /lanes/<product>/changes/<number>` | Whether a pull request has a preview, and if not, why. A number that is no pull request gets a 404. |
| `GET /lanes/<product>/requests/<number>` | Where one request stands. |
| `POST /people` | [Looks a person up.](#look-a-person-up) |
| `POST /session-pictures/<session>/<name>` | The content of a picture that this session has named in its conversation within the last 10 minutes, as the body. Anything else gets a 404, what is no picture a 415, and more than 10 MB a 413. |
| `GET /agent-session/connect` | [The live conversation](#a-live-conversation-with-one-seat) of a seat that is switched on, or of one of [the Director's own sessions](#the-directors-own-sessions). |
| `POST /json/2/launchplane.question/…` | `create`, `read`, `search_read`, `fields_get`, `message_post` and `withdraw`. A seat reads every question, and writes on and withdraws only its own. |
| `POST /json/2/launchplane.turn/…` | `read` and `search_read`: what the Director wrote on questions. |
| `POST /json/2/launchplane.decision/…` | `create` a reading on the seat's own question, or its answer with the Director's own `words`, and `read` or `search_read` every answer. |
| `POST /json/2/launchplane.assistant.wait/…` | `read_chat` and `answer`: [a person who waits](docs/odoo.md#read-a-question-and-answer-it) for the House Assistant on a product the seat holds. |

Everything else is closed to a call with a key, whatever the key may do at the control API address. The list is at the top of `deploy/odoo/production/door.conf`, and a new route stays closed until it is added. Launchplane's own Testing and previews have no such door. They read the same list from the copy of that file in their image, and refuse a test key everything else in the same words. If they can't read it, they refuse every call with a key.

| Answer | Meaning |
| --- | --- |
| 401 | No key, or one that is wrong, replaced or disabled, or a test key. |
| 403 | A person's key, or a record this seat can't use. |
| 404 | Seats can't make that call here. |
| 413 | The call is larger than 1 MB. |
| 422 | Something in the call is wrong. The answer says what. |
| 429 | Too many calls. Wait a few seconds. |
| 500 | Launchplane didn't answer. |
| 503 | Back soon. Launchplane is being updated. |

Each caller's address may make 5 calls a second with a key, right or wrong, and 20 more in a burst. One caller's wrong guesses don't slow another. A wrong key gets the same 401 whether or not a call exists. The sign-in pages and the few public paths ignore a key and answer as they always do. During an update everyone gets the Back soon page.

What a seat may read, it may search, and the Director's own seats read each other's questions, answers and conversations ([Chris, December 30, 2026](https://github.com/cbusillo/direction/issues/194#issuecomment-8234434435)). So a seat can look for an answer before it asks. To find words in a conversation, call `search_read` on `launchplane.question` with the domain `[["message_ids.body", "ilike", "<words>"]]` and read `conversation`. For its own questions only, a seat adds `["mine", "=", true]`. What the Director said in a chat that no question holds stays unread.

The Seat role is only for the Director's own agents. A Client's agents must get a role of their own, with its own rows in `addons/launchplane/security/decisions/ir.access.csv` that name only their products. `/decisions` refuses every other role until then.

The front proxy must write the caller's address in `X-Forwarded-For`, last if the caller sent one too. The door counts calls by that last address. It logs no key and no address.

### Read the state of a product

A seat reads the state of the products it holds ([Chris, December 31, 2026](https://github.com/cbusillo/launchplane-next/issues/1108): "Yes, read only"). These calls change nothing. A product that the seat doesn't hold gets the same refusal as one that doesn't exist.

```sh
seat_call https://launchplane-production.shinycomputers.com/lanes/example-shop
seat_call https://launchplane-production.shinycomputers.com/lanes/example-shop/changes/12
```

- **All of the seat's products:** `GET /lanes` lists each with `waits_for_agent`, true when one of its requests waits for an agent. It asks no server, so a site that is down doesn't show here.
- **A product:** each lane with its `state` as Home shows it, `address`, `version` and when it was checked. Then the requests that wait or run, and who holds Testing or releases. `version` names the publishing run, and that run's page on GitHub names the commit. `live_site_runs_here` is false while another tool runs the live site. Its state is then only what its public address says.
- **A release:** `can_release` is true only when the product's page offers **Release**, or **Try again** after one that failed. It is null when Launchplane can't tell, for example because GitHub doesn't answer. `why` says what stands in the way, `next` whose move it is, or nothing when nobody has to act or Launchplane can't tell, and `request` is the number of the request it is about. `live` and `testing` each name their `run` and `commit`, and `live` is null before the first release. `testing_commits_ahead` counts the commits on Testing that live doesn't have, or is null. It asks GitHub and the servers, so it takes a few seconds. Asked again within 30 seconds, it may give the last answer, and `read_at` is the time of that one. Only the Director or the Client can release.
- **A change:** `preview` is `Running`, `Asleep`, `Not seen running` or `Unknown`. `why` says what the last request for it did, in the words of the site's page where it has some. `next` says whose move it is, and `solve` what would help. When no preview runs and no request is under way, Launchplane asks GitHub whether the pull request is open, merged or closed. It doesn't say whether the pull request's build passed.
- **A request:** `stands`, what it `waits_for`, who is `next`, and when it failed, `failed`, `reason` and `solve`. `reason` is what stopped Launchplane's own check of the data, such as which tables of a testing copy still hold something. It names models, modules and fields at most, and nothing of the site's. Any other reason stays on the request's page, and then it says so. `page` is its page in Launchplane, which only people can open.

`read_at` is when Launchplane answered. What it could not read says `Unknown`, and `unread_servers` counts the servers that didn't answer. Waits and failures come only in Launchplane's own sentences. The full text can hold a setting's name, a line from the site's log or another product's address, so it stays on the page, and the answer says that Launchplane can't tell it here. These calls cover requests only. A release that waits for the Client's answer doesn't show, so an empty list doesn't mean that nothing waits for the Client.

### Look a person up

A Seat asks who someone is with the same scoped key, at the control API address or [Launchplane's normal one](#reach-launchplane-as-a-seat). Send a name, nickname, GitHub name, Discord ID or email as `who`. Write `@name` for only a GitHub name.

```sh
curl -sS --fail-with-body "$LAUNCHPLANE_URL/people" -H "Authorization: Bearer $LAUNCHPLANE_TOKEN" --json '{"who":"Sam"}'
```

HTTP 200 is the only answer about a person, and its `status` says which:

| `status` | What comes with it |
| --- | --- |
| `matched` | `person`: `name`, `call_them`, `role`, `company`, `github`, `discord` and `client_of`, the products they're the Client of. A fact Launchplane doesn't have is empty. |
| `ambiguous` | `names` to choose from. Ask again with a full name, GitHub name, Discord ID or email. |
| `not_found` | Nothing. Launchplane read Contacts and nobody fits. |

Any other HTTP code means Launchplane didn't answer, so it says nothing about the person. `near_match` is true when only a misspelling or part of a name fits. Confirm who it is before you write to them or act on it. An email, GitHub name or Discord ID has to be exact. One word that is someone's nickname or GitHub name and also in someone else's name returns both.

The answer never holds an email address or phone number. One typed into another field is left out, so a contact with only an email address for a name comes back as `Unnamed contact`. An archived contact isn't found. A company can be, because Odoo doesn't reliably tell it from a person. A Seat can read nothing else in Contacts.

Only the Launchplane Seat role gets an answer. That role is for the Director's own agents. A Client's agents must get a role of their own, and every other role is refused.

**Nicknames** are on the contact's form, separated by commas. The first is what to call the person. The GitHub name and Discord ID are under **External IDs**, each with a link to the profile. A Discord ID is a number of 17 to 20 digits, not the user name. Unlike a name, it never changes. To mention the person in a Discord message, write `<@ID>`.

### Known limits

Launchplane uses Gitleaks to check every question, every message on a question, every reading, and both the reply and the message it answered at capture. A message that looks like it holds a secret is refused with the reason. Send it again without the secret. Messages on a question cannot be edited or deleted, and none sends an email or an inbox notice.

## Words

- **Director:** Chris. Decides design, and holds admin.
- **Client:** the person whose business a product serves. A product records its Client. The Client may be the Director.
- **Product:** one thing a Client uses, such as a website or an Odoo system, with its own repository.
- **Kind:** the type of a product. What a kind needs is defined once, in that kind's shared base. For Odoo that is `odoo-devkit`.
- **Build:** what a product's own repository produces from one commit, today a container image. Launchplane never makes a build and never supplies its inputs. It checks which repository and commit a build came from.
- **Lane:** one place a product runs. There are three kinds.
  - **Production:** the lane where the Client runs the business once the product is Live.
  - **Testing:** always up, except while a bot hands testing to its next build ([decision 12](#decisions-for-the-rebuild)). It is built from production's data, with private details removed and keys for outside services removed or replaced with testing keys.
  - **Preview:** a short-lived lane serving one pull request's own build. Include a plain note about what changed so the Client knows what to check. The preview clones data from testing, shares unchanged data and [sleeps when its server needs the room](docs/maintenance.md#sleeping-previews).
- **Web address:** what a person types to reach a lane, such as `testing.cellmechanic.com`. A lane has one. The proxy sends visits for it to one lane instance.
- **Data set:** a lane's database server, its data and its files. Each product keeps its database in its own LXC.
- **Lane instance:** a build running against one data set. A lane normally has one. During a release it briefly has two, except for [single-instance products](#decisions-for-the-rebuild).
- **Web part and background service:** a lane instance has a web part, which answers visitors at the lane's web address, and may have a background service, which does the work that runs by itself, such as scheduled tasks and outgoing mail. Only one background service of a lane runs at a time. Always written in full, never as "service" alone.
- **Active:** the lane instance a web address currently sends visitors to.
- **Maintenance:** a lane is in maintenance when its web address shows the back soon page and its serving data is closed to writes. A release enters maintenance before copying the data and leaves it after the candidate or the original is checked and ready.
- **Live:** the Director declares that the Client uses production for real business by registering a product already in use, by setting **Stage** to **Live**, or by requesting its [first live release](#go-live). In the last case the product becomes Live only when that release succeeds. Registration defaults to Live. The production lane of a Live product is a Live site and is never disposable.
- **Prelaunch:** before real use, only the Director can set **Stage** to **Prelaunch**. A committed Client release keeps the Client acceptance requirement.
- **Preview approval:** the Client confirms that the change delivers what they asked for. Launchplane checks that the click matches the serving preview and records the pull request, commit and build the Client saw. Approval holds when the default branch moves if the change's own diff stays the same. Any edit to that diff requires another [review](docs/odoo.md#merge-a-change). A decline never counts as approval. Launchplane merges the approved change [by itself](docs/odoo.md#merge-a-change).
- **Acceptance:** the decision to ship one exact build. A retry of that release can reuse its acceptance.
- **Release:** puts a build into production. It requires [acceptance](#what-cannot-be-undone-and-what-guards-it) before the switch unless the Director starts a temporary hotfix.
- **Setting:** something that differs between lanes of the same build: addresses, secrets, sizes. A settings change keeps the same build, goes through the same move, and needs no acceptance. Anything that changes what the product does belongs in the build.

Launchplane manages only products described to it. A system outside it is not Launchplane's to touch.

## What cannot be undone, and what guards it

These protections are never removed. Follow the direction's stop boundaries when changing how they work.

**Lost data**

1. Every product release checks its LXC snapshot and PBS backup before switching. The installed control site has its [own release instructions during the backup transition](#release-production-launchplane).
2. A candidate must pass its checks before it can change the serving data. Visitors return only after the release restarts and passes its checks on plain files or the original is ready again.

**A leaked secret**

3. Isolation of secrets. A secret is never shown, logged or shared between products. A testing or preview lane never holds a key that can change a Live system.

**A Live site changed without acceptance**

4. An ordinary release needs acceptance of the exact build. The Director's standing acceptance covers changes and releases in [Prelaunch](https://github.com/cbusillo/launchplane-next/issues/193) unless a Client release is already committed. From the first live release onward, only the Client can accept. When the Director is the Client, [his standing direction](https://github.com/cbusillo/direction/issues/194#issuecomment-7563715272) supplies that acceptance.
5. No machine promotion. No automated identity gains the right to accept for a Client or promote a build.

On a Live site the Director may ship a [temporary hotfix](https://github.com/cbusillo/direction/issues/194#issuecomment-7563979913) for breakage before the Client accepts it. The Client then reviews it like any release. A rejection puts back their last accepted build through the same move, on the data as it is now, so nothing written since is lost. If that build cannot run on the current data, nothing switches, and the Director chooses between another fix and restoring the backup. When there is no earlier accepted build to return to, Launchplane keeps the hotfix live and records the rejection.

A [standalone production rollback](https://github.com/cbusillo/direction/issues/194#issuecomment-7562017022) requires a fresh, recorded decision by the Director. It runs the earlier build on today's data through the same checks. On a Live site the current Client must already have accepted that build.

Restoring a backup onto a Live site loses what was written since it was taken. It is always the Director's decision and never automatic.

## Rules

1. Guard only what cannot be undone. Everything else may fail, says why, and is safe to run again.
2. Look, don't remember. Each running instance reports which product, lane and build it is. Launchplane reads that from the host using the current provider’s [container labels](docs/what-is-running.md#labels).
3. Every part points to a step of the finish-line test or to a named protection.
4. One move serves every lane. A check that can stop production has already run on the same build before anyone is asked to accept.

## The move

[After an interruption](https://github.com/cbusillo/direction/issues/194#issuecomment-7264022397), the worker reads the host and asks [the gate](docs/the-move.md#the-gate) whether the switch committed. The [loaded routes](docs/the-move.md#which-instance-receives-visitors) show which instance receives visitors.

For a data release, the worker checks a writable overlay inside the product's LXC, merges its changes, and opens the checked build on plain files. See the [release sequence](docs/copying.md) for backup timing, recovery before opening, and storage checks. [Copy decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488325696) · [Merge-back decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488400940)

After the merge, recovery uses the earlier build on today's data. If that build cannot pass its checks on today's data, keep the site closed and let the Director decide how to recover.

## What Launchplane stores

1. **What people decided:** product descriptions, Clients, settings and secrets, preview approvals, release decisions, and answers to questions.
2. **What Launchplane did:** a record of every move, with when, which build, the result, the real error, and which backup belongs to it.
3. **What is waiting on a person,** and on whom.

Launchplane stores neither what runs now nor what should run. The status page compares what the host reports with what people's decisions and the product's repository call for. Production follows the latest acceptance, subject to a later hotfix or rollback. Testing follows the latest build of the main branch and a preview follows its pull request's latest build.

## What Launchplane asks of a product

Each kind supplies its update, its quiet and active checks, and the scrub and independent check for copied data. The quiet check runs with outbound connections closed. The active check runs with the connections the lane uses. Both checks only look and cause no effects outside. A product with no outside connections may use the same check for both.

Launchplane sets `PLATFORM_INSTANCE` on every site container, including jobs, first installs and updates. Production gets `prod`, testing gets `testing`, and every other lane gets `preview`. Product settings cannot override it. An update preparing production data gets `prod` even while isolated. A testing copy gets `testing` from its first cleanup step. A takeover practice runs only a database. Testing and preview containers also get `LAUNCHPLANE_ORIGIN`, Launchplane's own web address (`LAUNCHPLANE_NOTICE_ORIGIN` on the worker). The shared add-ons use it to show a Client's release bar on Testing, and to tell Launchplane that someone wrote to the House Assistant. The live site never gets it. A site that is already running gets it with its next version.

Every site container also gets `ODOO_RELEASE_COMMIT`, the full commit that Launchplane verified for its build. The shared base image puts it in Odoo's version, so pages that were left open offer Refresh after a release. Product settings cannot override it. A build that names no publishing run has no verified commit, and its site gets no such variable. Launchplane's own published image carries its commit itself.

Before switching, Launchplane reads the word back from the candidate's container. If it is missing or wrong, the switch stops. A site already serving before this check was introduced can still reopen. The word describes the lane the container was created for. Copying a server by hand would copy that word too.

## Who uses it

- **The Director:** everything.
- **Agents:** everything except [accept for a Client or mark a product Live](https://github.com/cbusillo/direction/issues/194#issuecomment-7243608710), start a standalone production rollback, change which build a Live site runs outside an accepted release, delete Live data or grant access.
- **Clients:** see their own products, approve or decline changes on previews and accept or reject releases. They read and sign [their own billing papers](docs/odoo.md#billing). A Client can stop a change and can never merge one.

Before merging a Client-visible change to a Live product, get the Client's [preview approval](#words). [Launchplane's merge](docs/odoo.md#merge-a-change) already asks during **Going live**. A change whose own notes say there is [nothing for the Client to test](docs/odoo.md#changes-a-client-would-not-see) merges without asking. Ask last, after CI passes and the independent review has been weighed. Other changes can merge while the Client reviews. When the Director is the Client, his standing direction supplies preview approval. Testing shows the combined changes. The product's tests and Launchplane's checks verify the release. If they miss a break, add a test for it.

## Also required

These are requirements even though the finish-line test does not show them.

- Search engines are told not to index any lane except real production. A prelaunch production site is not indexed either.
- Sign-in through Authentik lives in shared code, so any product can use it.
- Image scanning belongs to the product's own build. Launchplane does not scan.
- The container host and the git host each sit behind one small piece, so either can be replaced. Nothing outside that piece names Docker, a file system or a particular host.
- A backup can be restored on a different host than the one that made it.
- Launchplane runs as an Odoo 20 Community addon on the house Python 3.14 image, with PostgreSQL.

## Finish line

The [Journey command](tests/journey.py) runs the following steps without intervention.

- Set up a new website product and a new Odoo product from their descriptions.
- Take a pull request through preview, merge, testing and production for each product in [one pass](DIRECTION.md#journey). The default branch moves before the Client approves, so Launchplane has to update the change before it merges it.
- Check the Odoo product on a private copy of fresh production data before each acceptance request, and keep what was entered on testing.
- Roll back to the earlier build on current data.

The finish line also requires these automated checks, which the Journey command does not run.

- After a successful release, fail the next change on purpose. Production stays on the last good build with its data.
- Verify the status page is green before, red during the failure and green after, with nothing cleared by hand.
- Retry the same build and verify its acceptance still holds.

The first step is the one exception to the finish line: it proves the tools. Ruff, the type checker, the tests, CI and inspection each catch a deliberate mistake and pass its fix.

Before booking the two-fixture Journey, compare Launchplane’s Live production lanes with the [guest registry](https://github.com/cbusillo/shiny-infra-ops/blob/main/docs/reference/containers.md) and current Proxmox inventory. Stop if a guest serves a Live Client product outside the [approved exception](https://github.com/cbusillo/launchplane-next/issues/235#issuecomment-7675926552). Follow the [bed limits](https://github.com/cbusillo/launchplane-next/issues/235#issuecomment-7634666100) and record one available pair on the Journey issue outside the nightly suite.

Export the assigned control and scratch shells, control URL, scratch address and allocation label from the same bed row. Run `uv run python -m tests.journey --preflight BED_CONFIG RECEIPT.jsonl` before the first pass. Then run the same command with a new receipt path and without `--preflight`. The command holds the nightly bed lock, runs Odoo first and the plain website second, and records each move and cleanup readback.

Keep the site configuration and receipts in task evidence. The configuration names the Proxmox host and origin, node, control bed, spare guest and scratch template, scoped pool and storage, PBS guest and name, datastore and namespace, guest DNS domain, and scratch origin. It also records the GitHub automation helper, the two fixture repositories and the Journey issue. The installed control bed supplies the existing publisher, registry and Proxmox settings privately.

If teardown kept a registry package, give the command `--retry-package-cleanup PRIOR_RECEIPT.jsonl` and a new receipt path. It rechecks the owned private package and publishes only the teardown request. A full run starts from fresh fixtures after that readback.

Launchplane must release its own web and worker build on a test bed through the same gated move. Back up its control database before switching and preserve its request history across interruption. The outside deployment path is for emergency recovery.

## Decisions for the rebuild

1. The direction seat confirmed that Chris is the Client of both invented products and that his standing acceptance covers the exact builds. The finish line also proves that a different Client's release waits for their acceptance. [Acceptance in the finish line](https://github.com/cbusillo/direction/issues/194#issuecomment-7244710936)
2. An ordinary data release may keep the back-soon page up longer than the 30 seconds first chosen. The seat works to about 90 seconds for a site of TK's size, and a longer measured window is shown before acceptance. Chris, December 27, 2026, “I guess we will have to expand the window. At some point we need a faster cutover”. [Longer window](https://github.com/cbusillo/launchplane-next/issues/752#issuecomment-8136347576). The full-size OPW rehearsal measured 76.52 seconds for the successful release and 64.82 seconds to reopen after a refusal. Merging the overlay took 4.11 seconds. [Release interruption](https://github.com/cbusillo/direction/issues/194#issuecomment-7243588057) · [Timing breakdown](https://github.com/cbusillo/launchplane-next/issues/191#issuecomment-7540228576)
3. Start the candidate with outbound connections closed and jobs off. [Release plan](https://github.com/cbusillo/launchplane-next/issues/83)
4. Use the [release backup sequence](docs/copying.md). The host runs regular scheduled backups. Keep the snapshot of the last healthy accepted release. [Release backup timing](https://github.com/cbusillo/direction/issues/194#issuecomment-7460452106) · [Snapshot retention](https://github.com/cbusillo/direction/issues/194#issuecomment-7464313444)
5. Each kind supplies one scrub and an independent check. Products declare their integrations. The check runs after every testing update. Only approved test connections may return, outgoing mail stays blocked, and a failed check keeps the candidate closed. Chris, November 28, 2026, “yes”. [Scrub](https://github.com/cbusillo/direction/issues/194#issuecomment-7243840724)
6. An invitation opens once the requested build passes testing and its check on [fresh data](#check-a-version-on-fresh-data). If the check fails or cannot run, the release waits and says why and who acts. Under the Director's standing acceptance it is the same while the check cannot run. If the check fails there, the release ends and says so, and can be requested again. A newer requested and ready build can replace an unanswered invitation. The rejection keeps the Client's words, and a retry of the same build reuses its acceptance. [Invitations](https://github.com/cbusillo/direction/issues/194#issuecomment-7243979466)
7. People sign in through Authentik and Clients are matched to the product. Agents use individual machine identities and cannot accept. Only the Director marks a product Live. Chris, November 28, 2026, “Agree”. [Identity](https://github.com/cbusillo/direction/issues/194#issuecomment-7243608710)
8. A Live settings change first takes a snapshot. A changed destination is checked privately. The earlier setting remains available. Settings changes need no acceptance. Chris, November 28, 2026, “agree”. [Live settings](https://github.com/cbusillo/direction/issues/194#issuecomment-7244710936)
9. A new version is checked on a private copy of the newest production backup, at most 24 hours old, and the copy is deleted. Testing keeps what people entered and is refreshed only when a person or an agent asks. Chris, December 27, 2026, “This sounds right”. Restoring the backup is its check. Chris, December 27, 2026, “yes”. If the backup is older, Launchplane takes a new one first. [Private copy](https://github.com/cbusillo/launchplane-next/issues/728#issuecomment-8127450632) · [Fresh data](https://github.com/cbusillo/direction/issues/194#issuecomment-7243956607) · [Restoring is the check](https://github.com/cbusillo/launchplane-next/issues/728#issuecomment-8124265967)
10. Except for a bot (decision 12), testing serves until the replacement passes. The switch may sign testers out and lose unsaved work. Existing previews keep their edits. New previews copy testing as of its last refresh. A hold has no timer. A testing override records who and why and keeps the displaced data. [Testing and previews](https://github.com/cbusillo/direction/issues/194#issuecomment-7243871875)
11. An administrator attaches a host. Launchplane proves and switches to the replacement certificate while the existing one is valid. A person acts on renewal failure. Chris, November 28, 2026, “yes”. [Host attachment and renewal](https://github.com/cbusillo/direction/issues/194#issuecomment-7243676901)
12. A [bot](https://github.com/cbusillo/direction/issues/194#issuecomment-7779429022), a product declaring `single_instance: true`, has a testing lane and a production lane and no previews. Each lane has its own Discord identity: the live bot in production, the testing bot in testing. Testing never stops production, and production never blocks testing. Launchplane refuses to start a bot whose Discord identity already runs on its host, so keep a bot's lanes on one host. [Rehearsals](https://github.com/cbusillo/launchplane-next/issues/275#issuecomment-7684890951) leave the live bot and its token untouched. A bot needs a private heartbeat path. Within a lane, verify that the previous copy has stopped before the next connects. Each copy [starts a fresh Discord session](https://github.com/cbusillo/direction/issues/194#issuecomment-7794855921): messages sent while no copy runs are missed, and older buttons expire. The private heartbeat must show a recent Discord acknowledgement. If the candidate fails, the earlier build must pass the same check on current state before recovery counts. Failed checks stay visible. Retire any existing bot using that account before connecting it here.

### Single-instance testing inputs

Testing uses the testing identity from `LAUNCHPLANE_TEST_SETTINGS_DIR/<product>/testing`. The state volume is bound to the testing token and server. A different token, including a rotation, needs a fresh isolated bed. A stopped copy with stale settings cannot restart. Use the [managed server variable names](https://github.com/cbusillo/discord-blue#managed-runtime-compose) for the four required Discord settings and the Discord and bridge credentials. The worker supplies the fixed state directory. It checks the published digest and reads the files before handoff. Each bot container removes its saved Discord session before the image's own start, so every start, Docker's own after a reboot included, opens a fresh session. A bot image therefore needs `sh` and `rm`. The bot reaches the Discord API and the main gateway only. Testing keeps one isolated state volume per product to keep the bot's files between builds. It cannot mount production state.

For an ordinary production lane, the host operator puts that lane's files in `deploy/odoo/private/production-settings/<product>/production/initial/` and makes them readable by the worker. Use the same variable names, with one file per value. Set `DISCORD_BLUE_AGENT_CHANNEL_ID` and `DISCORD_BLUE_OPERATOR_ROLE_NAME` in the lane's bundle when it needs a different main bridge channel or operator role. Leave the files absent to use the bot's defaults. The worker alone mounts this directory. Production uses its own state volume and the product guest needs its checked PBS and snapshot binding. Keep the bot's state volume, inside Docker's data folder, on the guest's root disk or on a mount point from Proxmox storage with `backup=1`: PBS backups leave out other mount points and host folders bound in, so a bot release refuses them. Launchplane can release an existing production bot. It cannot seed a new one. The volume must carry the product and identity labels Launchplane checks and contain bot files beyond the saved session. Neither lane starts while testing's Discord token or bridge token matches one in any production settings folder, even when the other lane is stopped. Each lane reads the other's two keys only to compare them, so both folders must be readable by the worker.

Put a changed set of files in a new sibling directory and keep the earlier directory intact. The signed-in Director can POST `number` (the serving production request) and `settings` (the new directory name) to `/lanes/<product>/production/bot-settings` with a CSRF token and an `Idempotency-Key`. Supply the directory name only. The worker keeps the build, checks the guest backup and snapshot before stopping the writer, and checks the candidate's heartbeat privately before switching. Poll the returned request. Cancel a pending change through a signed-in, CSRF-protected POST to `/requests/<number>/bot-settings/cancel`. After a failed request, check the reason and ask again with a new key. To put an earlier bundle back, select its directory on the request for the build now serving. A build rollback keeps the current settings. The state volume stays bound to its bot token and server.

The proxy keeps single-instance routes on its loopback listener. Only the worker checks the private heartbeat.

A bot's production lane can also take private callers, such as an agent-session bridge, on port 8787 of its host. Declare each caller's exact IPv4 address as `bridge` in the product description, for example `"bridge": ["192.0.2.7"]`. Ranges and IPv6 addresses are refused: Docker hands IPv6 and host-local callers to the proxy from its own network's gateway. Callers from any other address get 403, and a product without `bridge` opens nothing on that port. Testing never opens it. The port carries the bot's own web part, so the bot's token check still applies, and plain `ws://` on it suits a trusted private network only. The source check needs the caller's own address, so it does not work behind a router that rewrites addresses. Only one bot on a host may declare `bridge`; a release of a second one is refused before anything starts. The declaration is part of the accepted release: it takes effect at the bot's next production release, and a rollback returns to the earlier release's declaration. To shut out a caller at once, change the bridge token through the bot settings. A host's proxy started before this change has no port 8787. A release that declares `bridge` waits until it does, and Lanes shows a declared bridge the proxy has not opened as wrong. The [nightly proxy update](docs/the-move.md#proxy-updates) opens the port. To have it sooner, remove the proxy container so Launchplane starts it again; that briefly interrupts every lane on the host.

The host operator supplies the approved testing files. A configured binding in another service does not populate a lane. Never use the live bot in testing.

## Open, and who settles it

**The builder measures, then Chris decides**

- **Container manager.** Whether a container manager such as Dokploy is needed at all, or Docker and a reverse proxy directly are enough. Measure the first move both ways where that is cheap, and report what each needed.
- **Preview cost.** How much disk and memory several previews use at once, and what pausing one actually frees.

**The builder proposes in the step that needs it**

- **Product description.** Beyond the product's integrations and any declared publisher, what belongs in its description and where does it live?
- **Updates and checks.** Where does a non-Odoo kind provide its update, and how does Launchplane call it? Its [cleaning step and check](docs/data-sets.md#clean-a-copy-of-live-data) are commands in its build.
- **Build provenance.** How would another publisher prove the source repository and commit? The [current publisher](docs/odoo.md#a-build-is-a-publishing-run) ties the publishing run and commit to the [verified image digest](https://github.com/cbusillo/direction/issues/194#issuecomment-7249237848).
- **Failed moves.** How the status page shows a failed move separately from a lane's health, and what clears it.

## What exists today

The control host runs the Odoo addon with its own PostgreSQL and filestore and a separate executor from the same image. Scratch runs the product containers, proxy and route gate. The test beds use fixture products and invented data. An earlier Odoo build can serve a newer database only if it passes the checks on that data.
