# An Odoo product

A product whose description has an `odoo` part is of the Odoo kind. Its lane runs a build Launchplane has verified, on a data set of its own: a database server and a files volume. The first product of the kind is TK, `cbusillo/odoo-tenant-tk`, on Odoo 20.

A release that updates installed addons is made on [a copy of the lane's data, updated before the switch](#a-release-that-updates). [A lane's data is also copied](copying.md) by a call of its own. The background service that runs Odoo's scheduled jobs, previews, backups, acceptance, going back after a switch and deleting the data set a release replaced are not built.

## The description

For testing, previews and initial placement, send `{"sizing":{"cpu_millis":2000,"memory_mib":4096}}` to `POST /lanes/<product>/<lane>/settings`. Send `{"sizing":null}` to clear it. New testing and preview lanes inherit an explicit product default. An uncapped Odoo web starts with one HTTP worker and a checked WebSocket route.

On a Live Odoo site the Director uses **Restart** and **Resize** under [Server](ui.md#sites), or calls `product.restart_web()` to restart, or `product.restart_web(workers=3, memory_mib=4096)` to choose the HTTP worker count and web memory independently. Both return the production request number. The suggested worker count is optional. Allow memory for the Odoo master, the HTTP workers and the WebSocket worker. The web CPU limit stays the same. If the requested memory will not fit, the request reports the available MiB before closing the site.

Visitors see Back soon while the web is replaced and checked. The database and scheduled jobs keep running. A failed check brings the original container back. If neither container can pass, check the request, correct the problem and use Restart to retry the original. A later release or rollback takes the web size from the serving container. The product page shows each running part's limits and **Not enforced** when the host or kernel limits cannot be verified.

```json
{
  "health_path": "/web/login",
  "database": {"image": "postgres:18-alpine"},
  "odoo": {
    "repository": "cbusillo/odoo-tenant-tk",
    "workflow": ".github/workflows/build.yml",
    "image": "ghcr.io/cbusillo/odoo-tenant-tk",
    "addons_path": ["/opt/project/addons", "/opt/project/addons/shared", "/opt/launchplane/addons", "/odoo/addons", "/odoo/odoo/addons"],
    "modules": ["launchplane_settings", "disable_odoo_online", "crm", "contacts", "website_crm", "website_livechat", "crm_livechat", "base_automation", "auth_passkey", "tk_website", "tk_listings"]
  }
}
```

| Field | Meaning |
| --- | --- |
| `repository`, `workflow`, `image` | Where a build comes from: a run of this workflow in this repository, which publishes to this image repository. |
| `addons_path` | Where the build keeps its modules. The path in TK's image leaves out its shared modules, so it is declared. |
| `modules` | The modules the check requires installed. TK's are those its build manifest lists as `odoo_install_modules`. |
| `first_start` | Optional. Give `{}` to have an ordinary first move install the modules and lock the factory login. |

A description may still name `attachment`, `sha256` and `first_start.attachment`. Launchplane ignores them, and a description that keeps them keeps its settings revision.

On a build change, Launchplane reads installed addon names from the database and resolves their manifests in the candidate image with Odoo's own resolver. It updates every installed addon from the build's configured addon folders outside Odoo's core folders. On Launchplane's own site it skips `document_knowledge`, which Odoo can't update there because Launchplane's saved access rules name fields that load later. The recorded build and addon version strings do not exclude an addon, so a later build catches up an installed shared addon that an earlier move skipped. A normal move refuses a missing installed addon. Restore its code, or uninstall it in a release that still contains the code.

Before pausing for a production rollback, Launchplane compares the installed addons in the serving database with the earlier image. If an addon is missing, the current build keeps serving. The failed request names the addons and points the Director to a hotfix that keeps their code. This also applies when a Client rejects a temporary hotfix. Launchplane records the rejection before the worker checks the rollback. If the serving addon list is unreadable, the usual backup and candidate checks still apply. The candidate must load the installed addons on its copy before it can switch.

Testing deploys and existing previews reuse their data if the selection is empty and no testing settings need a copy. Refreshes and new previews apply the selection to their restored pair when the source build differs. Production releases retain their checked backup and private copy protections. An empty selection skips the update command.

`database` is as for [any lane with a database](data-sets.md) and must be there. On the addon, create or edit a `launchplane.product` record with the product slug in `name` and the JSON object in `description`. Odoo validates the description. An empty description registers a website that accepts a literal build.

For an Odoo product that serves a public website, set `odoo.website_path` to one public page path, such as `/` or `/shop`. Alongside the homepage check, Deploy and Promote fetch the declared page directly from the updated candidate. The page must answer HTTP 200 and include one canonical link. Testing may keep the production canonical URL. In production the canonical link must use the origin of the product's **Website**. App-only products omit `website_path` and use their existing health and Odoo checks. The production rollback and recovery steps use the existing homepage, health and Odoo checks on the current data.

## First start

On an empty lane, a description with `first_start` installs its declared modules before the web part starts. The build runs with its own restricted database login, its files volume and no network access outside the pair. HTTP and scheduled jobs are off. One final Odoo transaction replaces the factory administrator password with a random value that nobody keeps, and records completion for that pair. The regular checks then read the modules and the files Odoo wrote. No seeded account is created.

First start allows the PostgreSQL databases `template0`, `template1`, `postgres` and `app`. The three connectable databases must have the fresh schema (the built-in `pg_catalog`, `pg_toast`, `information_schema` and empty `public`) and contain no large objects. The files volume must be empty, including hidden entries. A restored or copied data set and data kept by retiring a lane go through the regular checks.

If volume creation stops before initialization, a fresh move finishes the pair and initializes it before starting web. If PostgreSQL restarts before it finishes creating `app` and installing its access rules, the move keeps that incomplete pair and starts on a fresh one. A first-start database that cannot start after an interruption is stopped and set aside if its pair has never served and neither the completion file nor the request history records its initialization. Prior initialization or service leaves an unreadable database for the operator. This also applies to pairs made before the completion file was introduced.

After an interruption, Launchplane stops the initializer, waits for its database sessions to end, and reads the completion row. A committed pair continues to web and checks. An uncommitted pair is **set aside**, and the move starts again on a fresh one. After three pairs the request fails and says so. A kill or a lost database counts as an interruption. An install that ends by itself, such as one with a broken module, fails the request at once with the last lines of its log. A cancellation leaves the route alone. The status page names each set-aside pair, and a later move skips it. Docker labels stay with the original objects, so a separately labelled volume on the same host marks the pair as set aside.

The latest pair in which an install ran and did not finish stays for a look. The next install deletes it once its own pair exists, so the lane keeps at most one. Don't put anything in it. Any other set-aside pair stays on the host, including when the lane serves from a fresh pair: one the install didn't find empty, or whose PostgreSQL was never set up. [Retiring a lane](retiring-a-lane.md) stops the site. Retiring with data kept preserves an unfinished pair and leaves a committed pair available for ordinary checks on reuse.

### Watch first start on a throwaway bed

Install the test addon in `tests/odoo_probe` as `launchplane_probe` alongside Launchplane. Set `LAUNCHPLANE_FIRST_START_PROBE=1` in web, worker and the test runner. Mount the control directory `/opt/launchplane-odoo/deploy/odoo/first-start-holds` into both containers and set their `LAUNCHPLANE_HOLDS` to that mount. The ordinary deployment leaves the probe out.

With the bed URL, both bed shells, scratch address, web container name and scoped bed bearer set, run `uv run pytest -vs tests/test_bed_odoo.py -k first_start`. Each case registers a fresh product through the ORM. The description case tries the factory login at the lane address. The interruption cases kill the worker or initializer, cancel at the final commit, and restart PostgreSQL during setup.

The runner accepts an invented Odoo product description as JSON in `LAUNCHPLANE_FIRST_START_DESCRIPTION`. Its configured publisher must answer the fixture run and its image must be available to scratch. This lets the first-start watch run independently of the private-registry cold-fetch watch.

## A build is a publishing run

`POST /lanes/{product}/{lane}/move` with `{"run": <number>}` names a run of the product's workflow. With an empty reader directory, a non-preview move uses the same anonymous verification as [Launchplane's release](../README.md#release-production-launchplane). The named run must be a successful push to `main` from the declared repository and workflow. Its exact attempt must have one successful `publish-production` job for that commit with one successful step named `Production image sha256:<64 lowercase hex digits>`. Publish the digest returned by the push of the declared image. GitHub exposes public job steps anonymously but requires authentication to download the artifact ZIP. A run without the public digest cannot qualify this way.

With the reader App installed, Launchplane reads the run and its artifacts from the git host and requires all of:

- the run is of the described repository, and so is its commit: a run for a pull request from a fork is refused
- it is a run of the described workflow, and it ended in `success`
- it has the artifact `artifact-manifest-<its attempt>`, which holds `artifact-manifest.json`. A merge-train run passes without publishing and has none
- the manifest's `source_commit` is the run's commit, its `image.repository` is the described one, and its `image.digest` is a SHA-256

The request is then kept with its `run` and the build `<image>@<digest>`, and the move runs that. A call sent again with its `Idempotency-Key` is answered with its request before anything is read from the git host, whatever the run publishes later. A literal digest and two different runs publishing that digest each get their own request and retry key. A run that is not such a build is answered `422` with each fact that differs. A git host that cannot be read, or a manifest that cannot be read as one, is answered `503`. Nothing is kept either way. `{"build": "..."}` is answered `422` for any product with a declared publisher, and `{"run": ...}` for one without a publisher.

A website declares the same three source fields under `publisher` at the top of its product description. For example:

```json
{"publisher":{"repository":"cbusillo/sellyouroutboard","workflow":".github/workflows/build.yml","image":"ghcr.io/cbusillo/sellyouroutboard"}}
```

Odoo keeps its existing declaration under `odoo`. Declare the source once. A website without a publisher still accepts a literal build.

### Place an empty testing or preview lane

A preview needs no placement. It opens on the server its product's Testing uses, or on the product's **Host** when
Testing has none. If neither is set and there is no default server, as on production, no server is chosen and the preview
waits until an administrator sets one.
Assign a preview only to put it somewhere else.

On a saved Product form, use **Placement**. Enter `testing` or a numbered lane
such as `preview-17`, select an attached host, and choose **Assign**. This assigns that lane only.

A Seat can assign an empty lane for a held product. Its destinations are hosts already visible through
its held products or unused hosts. An administrator can perform placements outside that selection.

An operator using the Launchplane bearer can send `POST /lanes/example-shop/testing/host` with
`{"host":"testing-worker"}`. Repeating an explicit placement keeps the deployed lane intact. Retire any remaining instance, service
or route, clear the lane's data, and finish its requests before changing hosts. An agent cannot choose
a host that serves Live production. A single-instance product keeps testing on its production host and
has no previews.

### Publisher credentials for the addon

For artifact lookups, previews and event intake, mount the existing GitHub App identity. In the Compose deployment, place its numeric App ID in `deploy/odoo/private/reader/app-id`, numeric installation ID in `installation-id` and signing key in `private-key.pem` in that directory. Keep the files private to the operator and the processes that use them. Each publishing lookup requests Actions read access to the one repository. GitHubKit signs the request and renews installation tokens. A missing directory or partial App setup fails closed. A literal move and a known-key replay need no App lookup.

### Ask a Client about a change

Open the site and its **Changes** tab, and choose **Ask Client** beside the change. This works on production for every registered product with a publisher and a separate Client. Launchplane reads the change with its read-only GitHub App and takes the repository from the product's description. That App can't read a change's checks, so the worker reads them with the merge App below when the change is behind the default branch or GitHub calls it blocked. Without that App, updating the change helps only if it is just behind. If the repository was renamed, correct the publisher first.

A seat asks for a product it holds with `POST /lanes/<product>/changes/<number>/ask` and `{"head":"<the 40-character head it reviewed>"}`. Ask only after weighing the outside review of that head. The worker checks that the change is ready and green, starts its preview and then asks the Client. `GET` on the same address says what was done, what it waits for and who acts next. A push to the change ends a waiting ask. A version the Client said isn't right can't be asked about again.

### Merge a change

When the Client says a change looks right, the worker merges it by itself, with every check below and no page open.

- **Behind the default branch:** the worker brings the change up to date, waits for its checks and build, and merges it if its own content is the same. If the update changed the content, the Client is asked again. If someone pushed something new, its author asks again. Launchplane updates one change of a product at a time, because each merge puts the others behind.
- **Checks still running, or GitHub not answering:** the worker looks again after each GitHub event for the repository, and every five minutes.
- **A conflict, a failed check or a missing review:** the worker looks again at the next event and about once an hour.
- **Taken back:** the Client can press **Undo** on the change or under **Answers** until the merge is sent. The question then comes back.
- **"Not right":** it stands for every version with the same content, also after an update from the default branch, until the Client takes it back or the content changes. Nobody can ask that Client about it before then.

The merge record names the approval it rests on. To merge by hand, open the site and its **Changes** tab, and choose **Merge** beside the change. If the change is only behind the default branch, or another change lands while it is checked, one press is enough. Launchplane updates it, waits for its checks and build, and merges it with the reason you gave. If someone pushes something new first, press **Merge** again. The window asks the worker, which alone holds the merge credential. A signed-in administrator can also send a CSRF-protected form POST to `/products/<product>/changes/<number>/merge` with `head` and `reason`. For an internal change, include the reason it is internal. For any other change, supply only the current head. The reply reports the outcome, reason and next actor. After a dropped connection, an open change first shows **Merge outcome unknown**. Press **Merge** again after 30 seconds. If the change has left the list, it was merged or closed. Launchplane verifies a landing at the repository's next merge. An unchanged open change can be retried, and a verified landing reports **Already merged**.

Launchplane reviews or merges a change only when one registered product owns the repository. Before it records a review or reserves a merge, it asks GitHub for the numeric ID behind every product's publisher. GitHub follows a renamed repository's old name, so two names for one repository count as one. Launchplane then locks the product list and checks that nothing changed since it asked. If GitHub can't find a product's repository, reviews and merges wait for every product, and the window names the repository to correct. The control product never qualifies. Merges without a Client, with a written reason, need [Prelaunch](../README.md#words) or a product whose Client is the Director. On any other product, a change merges without the Client only when [its notes say there is nothing to test](#changes-a-client-would-not-see).

**On production,** the merge App is **Launchplane Merge**. Put its numeric App ID in `deploy/odoo/private/merge-app/app-id`, its numeric installation ID in `installation-id` and its signing key in `private-key.pem`. Give the worker user read access and keep them private. Only production's worker mounts that folder, in place of a test bed's. For each request the worker asks GitHub for a short-lived token limited to that one repository. The **Changes** list and opening the **Merge** window ask for read access only. A merge, and removing the merged branch, ask to write contents, pull requests and workflow files. Without the key, the list still shows and says what Launchplane can't do. Production ignores a test bed's token.

For each new product:

1. The Director installs the App on that repository. That alone merges nothing.
2. An agent adds the App to the bypass list of the two rulesets that stop anyone else from updating the default branch: **Only the owner and automation update the default branch** and **Only the owner and automation change branches**. Leave **Code-owner review for DIRECTION.md** and the classic branch protection as they are. The second ruleset also covers deleting the merged branch.

3. Once nothing else merges there, an administrator turns on **Merge finished changes** under **Administration**, **Registration**. It is off until then, and turning it off stops what still waits. It doesn't apply to Launchplane, which never merges its own changes.

This fits a default branch with classic protection. A repository with rulesets only can't merge through Launchplane yet, because that check needs an empty bypass list.

**On a test bed,** `deploy/odoo/private/merge-fixture/installation-token` holds a short-lived installation token restricted to the product's disposable repository. A bed never gets the App's key, and ignores one. The bed watch controls edits to the fixture's default branch and change targets.

The proof is the change's newest verified build, chosen the same way as for its preview. A product's pull request build must check out the pull request's own head commit, the one its manifest names as `source_commit`, and not GitHub's test merge. Launchplane requires the change to contain the current tip of the default branch and GitHub's test merge to have exactly the change's files. Launchplane checks the target and base again just before sending the expected-head merge, then reads back the target and resulting commit. GitHub compares only the head during the write. If a retarget races with the write and lands elsewhere, Launchplane names the branch and asks the Owner to act.

GitHub calls a change blocked when a rule lets only named accounts update the default branch, even after everything passed. Launchplane then reads the change itself. It goes on when everyone asked to review it has approved, no required review is waiting, no check is failing or pending, and every check the default branch requires ran and succeeded on that exact head. Only the newest run of each workflow counts, so one cancelled when a description is edited doesn't stop the change once the next run passes. A required check that was skipped or never reported counts as not passed. GitHub can still refuse the merge.

If the numbered preview records a failed module update for that build, the merge waits. Open the preview request for the error, fix the update, and rerun the preview before merging.

Merge reads the default branch's classic branch protection when enabled and its rulesets otherwise. Either must require pull requests and strict up-to-date checks. Classic protection must include administrators. Rulesets read this way must have an empty bypass list.

#### Say a change is ready

Where the Director is the Client and **Merge finished changes** is on, a finished change needs no press. The seat that holds the product says it is ready with `POST /lanes/<product>/changes/<number>/ready` and `{"head":"<the 40-character head it reviewed>"}`. Say it after weighing the outside review of that head. Launchplane brings the change up to date if needed and merges it once every check below passes. `GET` on the same address answers `Ready`, `Merged` or `Stopped`, what it waits for and who acts next. This only merges. A release still needs its own acceptance.

- **Say it again** after someone pushes to the change, after a conflict, after it was closed or made a draft, or after GitHub refused the merge. An update that only brings in the default branch doesn't need it, and neither does a failed check that later passes.
- **Renovate's patch, minor and digest updates** need nobody. Launchplane takes them up by itself. A major update, a minor one before version 1, or one that anybody else changed waits until someone says it is ready.
- **On a product with its own Client,** only an administrator can start a merge without that Client.

#### Changes a Client would not see

An administrator can merge a change without asking its Client when the whole section under `## Client test notes` is one line: `Nothing for the Client to test:` and the reason. Bare links may follow it. **Changes** says that the Client isn't asked and why. The merge still needs every other check, and Launchplane reads the notes again just before it sends the merge.

The Client is asked about everything else:

- The notes are missing, say anything more, or are worded differently, or the description mentions a "Client change" or the "Client test notes" anywhere else.
- Renovate opened the change. It writes the same words on every update before anyone has read it.
- The Client was already asked about the change. From then on only their answer counts, whatever the notes say.

#### Ask, then merge

For a product with a separate Client, wait for the change’s CI to pass and weigh the independent review. Then select **Ask Client**. The numbered preview serves the pull request’s own verified build. Other changes can merge throughout review.

Preparing review wakes an idle preview. After **Ask Client** on the **Changes** tab, the worker asks the Client once the preview serves the verified build. A caller of the API retries preparation then. A press or a call also starts a preview again whose start was cancelled. A verified move to an idle preview also wakes it. When the move reports that it is waking, retry with the same idempotency key after it opens. A new pull request build waits for a wake while the preview is idle.

Put the change's name in everyday words on the first line under `## Client test notes` in the pull request. That is the first line the Client sees. For example, write "Order totals now include shipping." Then say where it came from ("Justin asked for this" or "Our idea") and what to try. Launchplane reads the section live, up to the next level-one or level-two heading. The Client's site page shows the first line as it was when they were asked. A missing or unavailable note leaves both decisions available. A `claude.ai` link on a line of its own is left out.

When a release request names a pull request in its `release_source`, link directly to the pull request in the product's publishing repository. The release screen reads the same first line live. If the linked note is missing or unavailable, it uses the release note's first line. A line appears only once.

The Client opens the change from [their site's page](ui.md#sites) or from a link to it. When the preview has a web page, **Open preview** also wakes it after an idle pause. It opens the first page the [change's notes link to](#show-a-release-on-the-clients-testing-site), and the front page if they link to none or GitHub can't be read.

Approving records the change number, reviewed head and serving build. A stale tab cannot approve a different build. Approval has no deadline. Declining the reviewed change needs no running preview. On the form the Client has to say what is wrong. A call to `/change-reviews/<number>/decline` may send that as `reason`, in up to 2,000 characters. Approval still requires the reviewed build to serve. An administrator can prepare the current preview again.

Launchplane compares each version against its own merge base. It checks Git file identities and modes. When the default branch also edits a text file in the change, Launchplane checks whether the same edits still apply to the corresponding lines. A difference, including whitespace or binary content, or an unverified comparison requires a fresh review. Retrying a merge uses the same approval and checks the current test merge. Production still requires acceptance of one exact build and follows the Client’s calendar.

During onboarding, set the calendar and time zone under **Release hours** on the product's Client card. Take the hours from the product's Odoo company calendar and cross-check them with staff hours in People. The test bed uses its own fixture calendars.

For private images, provide the executor with `deploy/odoo/private/registry.env` containing `LAUNCHPLANE_REGISTRY` (registry hostname), `LAUNCHPLANE_REGISTRY_USER` and `LAUNCHPLANE_REGISTRY_PASSWORD` (read-only package credential). Recreate the worker after changing that file. The worker sends this login only for a verified publishing run on the matching registry. A cache hit makes no registry request. Before maintenance the worker fetches the image, checks it by digest and logs elapsed pull time. If the registry can't be reached or the pull passes its 180-second deadline, the request waits, says why and tries again while the previous site continues to serve. If the registry doesn't have the image or denies it, the request ends.

On the addon, admission and same-key replay answer 202 with a Location. Read that location for the verified run, digest and eventual outcome. The description's optional integer `port` (1–65535, default 80) names the product listener next to `health_path`. The published website in the watch specifies port 3000.

On the assigned throwaway bed, set the control URL, both outer bed shells, scratch hostname and web container name. Run `uv run python -m tests.cold_watch`. The launcher starts the installed image against a separate PostgreSQL database, worker, and empty scratch daemon. Each replay replaces only this watch's dedicated fixtures. The anonymous literal pull of the private digest must fail while outside visits still get the original build-specific page. A move by verified run then uses the worker's normal registry login. Both published products must switch, and outside visitors must get the website's pinned revision and homepage, and Odoo's login page. The factory login must be refused.

**What runs is held to the digest.** At every reading, an instance whose build names a digest is compared with the image the host has for that digest. One that runs another image, or whose image the host no longer has, shows as wrong with `runs <image>, which is not its build`. A move to that build replaces it, and no move switches to it.

## How an instance runs

Defined once for the kind, in `src/launchplane/odoo.py`. The product declares only what is in its description.

| | |
| --- | --- |
| Command | A one-line shell script that ends in `/odoo/odoo-bin`, as the user `ubuntu` |
| Log | The script writes a log layout to `/tmp` and tells Odoo to use it. A request keeps only its status, size and timing, because a sign-in callback carries tokens in its address. If the layout can't be written, Odoo starts with its normal log. Launchplane's own site also names the page and the data call, without anything after the `?` and with `*` for a part of the path that could be a secret |
| Settings | From the environment alone, with `ODOO_RC=/dev/null`: no Odoo configuration file is written |
| Database | The instance's own [login](data-sets.md#logins), through `PGHOST`, `PGPORT`, `PGDATABASE=app`, `PGUSER` and `PGPASSWORD`, which Odoo reads itself. `PGDATABASE_SYSTEM=app`, because Odoo looks whether its database exists at every start, and the login may connect to `app` alone |
| Port | 80 on every address, as every instance |
| Files | The data set's files volume at `/volumes/data`. Odoo keeps attachments under `filestore/app` there |
| Scheduled jobs | Off: `ODOO_MAX_CRON_THREADS=0`. They belong to the background service |
| Database manager | Off: `ODOO_LIST_DB=False` |
| Way out | None. Its networks are quiet, and it is given no key to anything |

## The check

A candidate must answer `health_path` with success for 3 s, as any instance. On an updated copy, the update has already completed, so Odoo’s own shell can check the registry and files while the proxy checks HTTP. Both must pass on the candidate’s first process. On other moves the shell runs after the steady HTTP check. The shell loads the registry for the lane's database as the server does, and the check fails unless:

- every declared module is installed
- no more than one in ten of the files the database's attachment rows name is absent from the files volume, where Odoo keeps them
- no more than one in ten of up to sixteen of those files, spread evenly across the volume, cannot be read or holds other bytes than its rows' checksum describes

Every Odoo lane gets this one check: first start, restore, release, rollback and a site [taken over from elsewhere](copying.md#rehearse-and-request-adoption). It asks for nothing a person made up.

The file part catches a files volume that is missing, empty, unreadable, incomplete or paired with other data. It lists the volume's folders and reads no file but the sixteen. In an emulated x86 container on a laptop, with the cache warm, a volume of 1,024,000 empty files took 1.2 s to list and match, and the process peaked at 430 MiB. A cold disk and a real site were not measured.

A site may hold a few rows whose file was lost long ago. A faithful copy of it passes while no more than one in ten is lost. A site with fewer than ten files may have lost none. Four things therefore pass that the check cannot tell from a correct pair:

- a copy that lost no more than one in ten of its files. The overlay copy, the verified backup and the takeover's load each prove their own copy.
- damage in a file the check did not read.
- the volume of another site that holds nine in ten of the same files, as two new sites of one build do.
- any volume, when the database names no file, as when its attachments are kept in the database.

A failure answers `check failed` with what the check read, the candidate is removed, and the lane keeps what it served. It fails this way on a database that has only `base` installed, although `/web/login` answers `200` there, and on a files volume that holds none of the database's files.

## A release that updates

Current releases [merge the checked overlay into the base](copying.md) and
serve from it. The linked copy steps and cleanup rules describe the earlier
per-volume copier.

A build change with installed local addons is made on a copy taken inside the release's own freeze. Visitors get the back soon page from before the lane is stopped until the release switches or gives up. The first move of a new lane and a move to the build already serving use [the ordinary move](the-move.md) unless a separate protection or settings change requires a copy.

It reads the host and the proxy before every step, asks [the gate](the-move.md#the-gate), and takes the first of these that applies.

1. **Freeze and copy,** as [a copy of a lane's data][earlier-copy-steps] does it, steps 1 to 5: the copy's two volumes are made, the web address is sent to the back soon page, the background service, the web part and the database server are stopped, and each volume is copied and compared. The lane must have exactly one instance, receiving visitors, with nothing found about it.
2. **Give the copy a network and a database server.** Verify the mounted clone’s origin, generation and both volume bindings before starting a server on it.
3. **Update, once, before anything of the new build serves.** The new build is run once, to its end, on the copy: `timeout 600 /odoo/odoo-bin --update <modules> --stop-after-init --no-http`, in a container of its own named `<product>-<lane>-<12 hex digits>-update` and marked `launchplane.part=update`. It runs as an instance of the build does, with the kind's settings, a login of its own to the copy's database server and the copy's files volume, and no scheduled job. It is on the copy's network alone, which has no way out and where the proxy sends nobody, and Docker never starts it again. Neither volume of the data set that was copied is mounted in it or reachable from it. Launchplane waits for it to end, reads its exit code and its last 20 lines, and removes it. It is sent once by a request and never again.
4. **Start the candidate,** once, and only after the update has ended with code 0: the new build's own start, `/odoo/odoo-bin`, on the copy's database server through a login of its own, the copy's files volume, the copy's network and the lane's. Whatever that start does before it answers, it does on data the build has updated. Until here the host has had no web process of the new build.
5. **Check the candidate,** with [the check](#the-check) whole: it answers `health_path` for 3 s, every declared module is installed, the database's files are in the files volume, and Docker has not started it again since it was started. A candidate whose first process ended fails, also when what Docker started in its place passes everything else. This is asked of this candidate alone: the original coming back, and the instance of a first move or of a release that does not update, are checked as on any move, however often Docker has started them again.
6. **Switch,** by asking the gate, once. With the earlier per-volume copier, the replaced instance was removed and its data set kept with both volumes and its stopped database server. The page showed the server as `exited`, the note `Kept: the last release replaced it.`, and the lane as `good`. The release then [deleted older copies of the lane][earlier-copy-removal].

**Giving up.** If the copy is given up, the update ends with an error or runs out of time, the check fails, or a cancel wins at the gate, what the release started on the copy is taken through the gate and removed, the copy's database server is stopped, and the lane is brought back as [ending maintenance](maintenance.md#out-of-maintenance) does: the original database server, the original instance, its check, and last the route. Only then does the request end. After an update that did not end with code 0, no candidate was ever started. The copy is never used again. On Testing and previews Launchplane then deletes it, with any older copy a release left. What the server won't delete goes with the next update. A live site's copy stays, with its network and its stopped server, until a new version serves.

| `outcome` | Status | Meaning |
| --- | --- | --- |
| `switched` | 200 | The web address sends visitors to the new build. `data_set` names the serving data set. |
| `not updated` | 422 | Nothing was switched, and the lane serves from its own data again. `error` says why: what the update wrote last, why the copy was given up, or that an earlier attempt did not finish. |
| `check failed` | 422 | The update ran and the candidate failed its check. Nothing was switched, and the lane serves from its own data again. `error` has what the check read. |

A clone with its network and no database server can still be prepared. The worker rereads its origin and volume bindings before creating the server. If an inventory reply is lost later, the working attempt rereads the host before updating, starting the candidate or switching. A lost reply to the update command itself still leaves its outcome unknown. Recovery never uses that copy and brings back the original. A new request makes a fresh copy.

**While the original cannot be brought back** the request does not end. It stays `working`, the back soon page stays, `error` says what it waits for, and it is taken up again every 5 s. Docker's refusal of a step behind the back soon page does the same, with one exception. If Docker refuses the copy a network or a database server three times in a row, the copy is given up and the original serves again: `not updated`, with Docker's reason in `error`. That holds only until the switch is decided. An answer that never came is not a refusal.

## The data set

The data set of an Odoo lane has a files volume beside the database's: `launchplane-data-<data set>-files`, labelled like the database volume and with `launchplane.part=files`. It is made after the database volume and before the server, shows in `GET /running` as the data set's `files`, and is deleted with the data set. An instance that does not have it mounted shows as wrong.

**A description without `first_start` uses the manual bed fixture.** Launchplane makes its data set and installs nothing in it. The first move of a new lane therefore answers `check failed` with Odoo's `Database app not initialized`, and leaves the data set. `python -m tests.bed_odoo seed <product> <lane>` then installs the declared modules with Odoo's own `--init`, with invented data only, from a container on the data set's network that holds a login Launchplane removes at the next move.

## Launchplane's own Testing and previews

Launchplane is the product `launchplane`. Its Testing and previews are ordinary lanes on a test server, made from [its own published builds](#a-build-is-a-publishing-run). Three things stay different, on production only: it [updates itself](../README.md#release-the-control-site-through-its-own-gate) from its own server, it doesn't merge its own changes, and nothing else may ask to change its production. **Restart**, a release request and going back all answer "Launchplane updates itself."

**Its data.** Launchplane is not connected to its own server. `launchplane-control-source.timer` there writes `private/host-backups/launchplane.serving.json` every few minutes, saying which build and data serve. It expires after ten minutes. A refresh reads it before it picks a backup, takes one or switches, and waits while it is missing. A self-release takes the file back and then goes ahead. While one runs, a refresh waits, and a self-release asked for while a refresh is taking a backup or switching says to ask again in a minute. The control site has to be [moved to its own gated release](../README.md#move-the-control-site-to-its-own-gated-release) first. The move starts the timer.

**What a copy keeps.** It gets the cleaning every Odoo copy gets, and keeps names, tickets, files, what Clients wrote and conversations. Unfinished requests are cancelled, House Assistant chats waiting on other sites are dropped, and the live web address goes.

**What a copy can do.** It has no worker and no key. A button that would change a site, and a page that reads a server, both answer "This is a test copy. It can't look at or change a site." Home shows every site as it was when the copy was taken, in its usual colors, and one line says when that was. Versions, Testing and daily backups come from the servers, so a copy leaves them out. Changing a record works in the copy only. Links still open the real sites. The copy holds real people's details, so never publish a picture of one.

## Billing

The Director bills Clients with Odoo's own Sales and Invoicing. They install with Launchplane, in the `launchplane_billing` addon, and his account gets the roles for both. New lines start without a tax. No payment service is connected, so invoices show no payment button.

**A Client signs in to see a paper.** Odoo's emails lead to the sign-in and then to that agreement or invoice, also on a Client's first visit. Only the Client it is addressed to can open or sign it, and Launchplane refuses to send one nobody could open, such as one addressed to a company ([Chris, December 31, 2026](https://github.com/cbusillo/direction/issues/194#issuecomment-8255061920)). A link that is passed on opens nothing for anyone else. The email itself still shows the amount, and an invoice email carries the PDF. A Client finds the rest at `/my/quotes`, `/my/orders` and `/my/invoices`. A Client needs their sign-in before they can sign a first agreement: they must be recorded on a product and be in the `Launchplane Clients` group.

**Sending.** **Send** on an agreement or invoice emails it to that paper's Client, with the PDF and a button to the paper. **Send statement** on an invoice emails a message with a statement. It opens with the newest PDF on that invoice that has "statement" in its name, or you attach one. When a Client signs, they get the signed agreement by email, as a PDF. Nothing else is emailed: no messages, answers or reminders, and nothing at a planned time. If the signed copy can't be sent, the signature still counts, and the agreement says **Not sent** and why. Every later PDF of a signed agreement is that same file, also after you change the agreement. For new terms, make a new agreement and have it signed. What a Client writes on a paper reaches the Director's Odoo inbox, and Odoo's clock shows it until it's marked done.

The worker sends within about a minute. The paper then says **Sent** and when, or **Not sent** and why, or that Resend didn't answer. **Try again** can't send it twice. An invoice wears Odoo's SENT only once Resend has taken the email. If the connection fails, the worker tries three times. One press never sends twice, also after a restart: Resend knows the email by its key for a day. If Launchplane was cut off longer than that, the paper says to ask the Client. On a copy nothing is sent. The paper shows the email that would have gone out, and to whom.

**Replies.** A Client can answer a paper's email. The reply lands on that paper within a few minutes, where the Client sees it too, and it reaches the Director like a message written on the page. The address it goes to names the paper, such as `billing+invoice-12@in.`, because Resend puts its own ID on every email. It counts only from that Client's own address, and only when the sender check passes (DMARC). Everything else waits under **Settings > Received Email**, which only administrators see: mail from anyone else, a forwarded paper that somebody else answers, new mail, and a Client whose mail provider has no DMARC. The add-on reminds an administrator about it. Nothing is decided by email: a Client accepts and signs only after signing in. Answers to release emails wait in that list too.

**What an agreement says.** Give weekly work the unit **Week(s)**, with the price for one week. The email, the Client's page and the signing window then say, for example, "$120.00 a week, billed once a month". One-time work beside it is named as paid once. For a free Client, keep the full price and set the discount to 100: they then say "$120.00 a week, free of charge". Part of it reads "25% off: $90.00".

**A month that prepares itself.** Make a product for each weekly service, with the unit **Week(s)** and its price for one week. Use it on the agreement and on the invoice. On the first invoice, enter how many weeks that month has. On its **Other Info** tab, set **Repeat** to **Monthly** before you confirm it. Confirming a month then makes the next one's draft. Its quantity is the number of Mondays in that month, and the paper names each week. Change the quantity for a skipped week, and the paper says "3 weeks in January" instead. A price agreed for one Client carries on. Lines with another unit stay behind, and a note on the new draft names them. An invoice with no **Week(s)** line repeats unchanged.

From the draft's invoice date, Odoo's clock reminds the Director to send that month's invoice and statement, until the invoice is sent or cancelled. A draft can be confirmed from that date, and nothing confirms it by itself. **Cancel** skips the month and makes the next draft. To end the series, set **Repeat** to **No**.

**What a year adds up to.** **Invoicing > Reporting > Weeks billed** shows the weeks, the amount and what discounts gave away, by Client and product. It counts confirmed invoices whose product has the unit **Week(s)**. A credit note takes its weeks back.

**Where to put things.** Send a statement as a PDF with **Send statement** on an invoice. A Client doesn't see a file attached without a message or in an internal note. Every Client can look up the names and notes of all payment plans, so keep names and amounts out of them.

## Known and not fixed

- **The shared Odoo tools cannot start Odoo on a lane's login.** `run_odoo_startup.py` of `odoo-devkit` connects to the database `postgres`, which a lane's login is refused. It waited there until stopped, with 66 refusals in the server's log. So an instance runs Odoo's server directly, and none of that script's work is done: no install of missing modules, no website settings, no admin password. Its module update will meet the same refusal.
- **Without `first_start`, the seed above is a person's work.** The update of a release updates modules that are installed, and installs none.
- **The check knows nothing of a product's records.** It requires the declared modules and the database's files. That a lead became an opportunity on its team is read by `tests/test_bed_tk_update.py`, on the updated copy before the switch and at the web address after it, and by nothing in Launchplane.
- **The earlier per-volume copier kept the data set the release replaced,** including both volumes, its network and its stopped database server. While the lane served from the copy, the original could not be retired. A release that gave up kept its copy. The next release that switched [deleted it][earlier-copy-removal].
- **The update has 600 s,** chosen with nothing measured at real size, and the back soon page shows for that long. When it runs out the request ends `not updated`. Only the last 20 lines it wrote are kept.
- **What runs the update is among the lane's `instances` in `GET /running`,** with `is_update`, and has a row `Update` on the card for as long as it is on the host. It is held to its data set's network alone and is no finding while it runs. Its lines in the request are `make`, `start`, `stop` and `remove` of the name that ends `-update`.
- **A candidate restarted by hand, or replaced under its own name, before its check is not told from the first.** Only Docker's own count of restarts is read. Nothing of Launchplane does either.
- **A candidate that Docker starts again between its check and the switch is switched to.** The count is read once, as the check ends. It needs a crash in that one moment.
- **Launchplane waits 900 s for the update's container to end,** more than the 600 s the update gives itself. If Docker has not answered by then the attempt fails with the update's outcome unknown, and the next one gives the copy up.
- **Launchplane starts `/odoo/odoo-bin` and knows nothing of what a build's start does before its HTTP server.** TK's builds do nothing there. The watch's two builds, made on the bed by `tests/bed_fixture.py`, read the `website` table first, as the shared Odoo tools' website bootstrap does.
- **A release that updates cannot repair a lane.** It begins only on a lane with one instance, receiving visitors, with nothing found about it or its data set, and answers `503` otherwise, with nothing stopped.
- **After an interrupted attempt, `error` says only that an earlier attempt did not finish.** What that attempt had been told, such as the update's own error, is in the request's lines.
- **A request whose original cannot be brought back keeps its lane behind the back soon page for as long as that lasts.** Nobody is told.
- **A lane with no instance receiving visitors and two data sets that each have a database server starts on neither.** After a release that updated, that is a lane retired and moved again: the move answers `503` until a retire has named the data set that is not wanted.
- **A stopped database server of a data set no instance runs against is no longer a finding,** where the lane serves from another data set and the server stopped with exit code 0, also when nobody meant to stop it.
- **Untried on the test bed:** a cancel while the back soon page shows, a refusal by Docker behind it, an update that runs out of time, a release that updates a product with a background service, and a second release on a lane that already serves from a copy. The cancel, the refusal and the second release are held by `tests/test_updating.py` against a pretend host.
- **The manual bed fixture keeps Odoo's factory password.** The lane is reachable only on the test bed's own network.
- **A move to the build already serving does not run the check again.** It answers `unchanged`. A file lost from the files volume while the lane serves is found only by the next release.
- **Moves of one lane asked at the same moment are kept in the order the git host answers them,** not the order they were sent. Each is verified before it is written.
- **The modules the check requires come from the description,** not from the manifest of the build being moved to, which lists them too.
- **A background service is not held to its build's digest,** and no Odoo product has one yet.
- **The files volume is on the container host's own disk,** as the database volume is.

## Measured

On November 24, on the scratch host, with TK's build `sha256:0e2ad09f…` of commit `302cb11`, 1.19 GB, on PostgreSQL 18.7:

| | |
| --- | --- |
| A new database with TK's declared modules, 85 modules in all | 37.2 s, then 47 MB of database and 104 files, 286 KB |
| Odoo started until it answers | `/web/health` 3.9 s, `/web/login` 4.5 s, `/` 4.6 s. A second `/web/login` 0.06 s |
| A module update, scheduled jobs off, beside the running server | `tk_website` 6.2 s, every module 31.4 s |
| The check's shell, in the running instance | 1.2 s |
| Memory, idle | 151 MiB for Odoo, 91 MiB for the database server |
| A move of the seeded lane to the build | 17.4 s. Asked again: 1.7 s |
| A move that fails its check | 30 s on a database never installed in |
| `tests/test_bed_odoo.py`, 8 tests | 2 min 19 s |
| A copy of the lane's two volumes, from the first back soon answer at the web address to both copies confirmed | 3.9 to 4.2 s, for a database volume of 3,242 files and 141 MB, the database `app` being 47 MB, and a files volume of 110 files and 4.6 MB. The rest is in [a copy of a lane's data][earlier-copy-measurements] |

On November 25, on the scratch host, a release from that build to `sha256:f0b8a27b…` of commit `ec5895d`, updating `tk_website`, left alone:

| | |
| --- | --- |
| From the first back soon answer at the web address to the first answer of the new instance there | 20.9 s and 20.1 s, two runs. A third took 35.9 s while the scratch host's load average was 18 to 22 from other work, with every step slower: the update 12.6 s and the check 9.6 s. `/web/login` was asked every 0.05 s, from the scratch host itself |
| What was copied and updated | A database `app` of 49,206,975 bytes, and a files volume of 125 files and 4,588,484 bytes |
| Of that, by the request's lines in the first run | Stopping Odoo 0.8 s, stopping the database server 1.4 s, copying and comparing the database volume 1.7 s and the files volume 0.9 s, the copy's network and database server 1.2 s, the candidate's login and start 0.9 s, the update 6.5 s, the check 6.5 s, the switch 0.7 s |
| The same, later that day, with [the copier that shares blocks][earlier-copy-measurements] and three older copies deleted after the switch | 21.8 s, one run. `tests/test_bed_tk_update.py` took 4 min 25 s, twice |
| A release whose update fails, from the first back soon answer to the original answering again | Not measured |
| `tests/test_bed_tk_update.py`, 5 tests | 4 min 7 s and 4 min 11 s, and 7 min 18 s under that load |

Later on November 25, on the scratch host, the same release once more, from the same seed, before and after the update was moved in front of the candidate's start. Both revisions copy with [the copier that shares blocks][earlier-copy-measurements]. Each time is from the first back soon answer at the web address to the first answer of the new instance there, with `/web/login` asked every 0.05 s from the scratch host itself. The load average is the scratch host's, from other work and from the watch's own.

| | `f891a17`: the candidate started, the update run beside it | `5caec07` and `d0c7dd2`, which differ in no step: the update run to its end, then the candidate started |
| --- | --- | --- |
| Load average 4 to 7 | 21.1 s and 20.4 s | 23.7 s, one run, on `d0c7dd2` |
| Load average 8 to 12 | 27.4 s | 36.4 s, 31.8 s and 35.9 s, on `5caec07` |
| Of that, the update, by the request's lines, in the order of the times above | 8.2 s, 6.8 s and 9.2 s | 6.4 s, then 12.8 s, 9.9 s and 13.9 s, from the start of its container to its end |
| Of that, the check | 5.9 s, 6.1 s and 7.8 s | 9.0 s, then 11.8 s, 11.9 s and 11.2 s |

The check now begins when the candidate does, so it waits for Odoo to start, which used to happen while the update ran.

| | |
| --- | --- |
| A release of [the watch's fixture](the-move.md#on-the-test-bed) whose update fails, from the first back soon answer at `/` to the original answering there again | 28.5 s, 31.4 s and 27.3 s on `5caec07`, at load average 8 to 12. 21.3 s on `d0c7dd2`, at 6 to 7 |
| `tests/test_bed_tk_update.py`, 9 tests | 10 min 33 s and 10 min 32 s at the higher load, 8 min 13 s at the lower |

The fixture's release was also asked of `f891a17`, held with the candidate started and the update not yet sent. The candidate's bootstrap ended with `psycopg2.errors.UndefinedColumn: column website.lp_greeting does not exist`, Docker started the container again, and the update, run in a container that then stopped under it, ended with code 137: the request ended `failed`, `not updated`, with the original serving. Left alone, the same release switched there, because the update happened to add the column before the bootstrap read it.

See the [release interruption target](../README.md#decisions-for-the-rebuild) and the [planned window decision](https://github.com/cbusillo/launchplane-next/issues/454#issuecomment-7856613716).

### Source-control events

On an isolated bed, place the test webhook signing secret in `deploy/odoo/private/events/webhook`. The signed POST to `/git-host/events` admits a repository wake, not a deployment. Completed configured publishing workflows and PR open, update, reopen and close events wake the repository. The lane worker re-reads the open changes, the registered previews and the previews each attached server holds, with or without a record, using the reader's repository-scoped Actions, Pull requests and Contents read access. It uses ordinary verified move requests, or retires a closed preview and deletes its data. Home shows a wake only when [it is stuck](ui.md#rules). Another event during processing remains pending.

The preview comment uses the same App's existing Pull requests write permission on the product repository. That token is scoped to the repository and the comment operation uses the pull request's conversation.

Testing needs no event. The lane worker looks for each product's newest published build on the default branch every two minutes and [moves it to Testing](../README.md#request-a-release). The site page says why the last look did not send it. If the preview list cannot be read, Launchplane retries the previews. Automatic moves leave existing human and release-bound requests in place. Every open change from the product's own repository gets a preview once its build is published, drafts and dependency updates included. [Room on the server](maintenance.md#sleeping-previews) decides which ones are awake. A source wake skips a run and build that failed or was cancelled there, whatever the reason, until a different publication arrives, a person asks again, or the preview was removed and the change is open. An explicit move can retry immediately. Fork builds cannot deploy. Failed moves retain the normal request result and retry path; an event never starts a production or control release. GitHub doesn't send a failed delivery again, so the same look also asks which changes are open at which commit and which of their builds finished lately. When that differs from the last look, it wakes the repository as an event would. A preview therefore follows its build, and a closed change, within about three minutes without any event. That costs two requests for each look. The look also wakes every product's repository when the worker starts, and about once an hour. Real App subscription and signing-secret transfer are not part of the bed step.
## Automated provider stand-ins

CI checks the HTTP fixtures on local sockets with invented credentials. The bed test runs the product client source from named Git revisions and verifies the returned account or records. Its test-access declarations supply the private fixture destinations and credential references used by those probes. The Authentik probe uses a declared sign-in provider and the shared verifier. The fixture containers share an internal Docker network. Setup pulls the pinned SQL Server test image before running the clients.

Create a private bundle from the product and shared-addon revisions under test. The packer reads tracked files from those commits and includes the Linux TimeXpress driver wheel.

~~~sh
uv run python -m tests.provider_bundle \
  --opw /path/to/odoo-tenant-opw OPW_COMMIT \
  --cm /path/to/odoo-tenant-cm CM_COMMIT \
  --shared /path/to/odoo-shared-addons SHARED_COMMIT \
  --output /private/path/provider-fixture.tar.gz
LAUNCHPLANE_PROVIDER_BUNDLE=/private/path/provider-fixture.tar.gz \
  uv run pytest tests/test_bed_providers.py -q
~~~

Use the assigned control bed and its usual [bed settings](what-is-running.md#choosing-the-test-bed). The probe reads Shopify store identity, PrintNode printers, eBay fees and orders, ShipStation labels and shipments, QuickBooks company identity, and TimeXpress punches and badges. The sign-in fixture exchanges an invented authorization code and the shared verifier checks its signed application identity. The PrintNode client handles a rejected key and a timeout, and the ShipStation client recovers from a rate limit.

Staff testing follows the product's recorded sandbox qualifications. [Testing access trial](https://github.com/cbusillo/launchplane-next/issues/203#issuecomment-7569600871)

| Integration | Staff testing account |
| --- | --- |
| OPW Shopify | A development store is recorded. |
| OPW PrintNode | A separate testing account is recorded. |
| OPW eBay | The vendor has a sandbox. No usable test account was qualified in the trial. |
| OPW ShipStation | No usable sandbox account is recorded. |
| CM QuickBooks | A sandbox company was verified. Its key was unavailable to the trial bed. |
| CM TimeXpress | No sandbox is recorded. The trial confirmed network reachability; the production login still needs verification. |
| Staff sign-in | The bed uses the shared Authentik test application for staff testing. |

## Production jobs

Declare `odoo.production_jobs` to run Odoo's active scheduled actions, including its mail queue, on the production lane.
A Live site and its jobs may reach the public internet, their own database on their own server, and only the local
machines named by the product. Before going Live, enforce the private-address restrictions on the server and its
network, including access to the server itself. A Docker bridge alone does not enforce them.

The worker connects the checked site to its own bridge just before switching. Its jobs join after the public check.
Retry checks the connection before reopening the site or restarting jobs. The database stays on its internal network.
Prelaunch, update copies, Testing and previews get no Live bridge. Testing keeps its approved test services.
A release stops the original jobs before freezing the site and database. If the original returns, its jobs wait for the public check too.

Under `production_jobs.settings`, map each application environment variable to a file name under the executor's
production settings directory at `<product>/production` before the first managed key change. The Director can replace
declared values on **Keys**. Saving keeps the live values in use. **Apply to the site** takes the production backup
and checks the candidate before switching web and jobs to the same saved set. **Use again** brings an earlier value
of a key back through the same checked request. A file used by both parts must also be named
in `odoo.production_secrets`. Odoo also reads settings already present in the production database.
Keep test approvals under `odoo.testing`.

Odoo owns cron and mail retry state. If SMTP accepts a message just before the jobs process loses its database connection,
read the relay receipt and the Odoo queue before retrying that message. Delivery in that interval can be uncertain.

[earlier-copy-steps]: https://github.com/cbusillo/launchplane-next/blob/f891a17dcd5b850b61f27154722fb75c03807fc8/docs/copying.md#what-it-does
[earlier-copy-removal]: https://github.com/cbusillo/launchplane-next/blob/f891a17dcd5b850b61f27154722fb75c03807fc8/docs/copying.md#old-copies-go
[earlier-copy-measurements]: https://github.com/cbusillo/launchplane-next/blob/f891a17dcd5b850b61f27154722fb75c03807fc8/docs/copying.md#measured

## Show a release on the Client's Testing site

A Client's own Testing site can show one release while they try it. The site only shows it: Accept and Reject happen on Launchplane, in the Client's signed-in session. The bar's buttons open the release's own form there, in the same tab.

`GET /release-reviews/<number>/testing` checks that the signed-in person is the Client who was asked. It then sends them to `https://<testing>/environment_banner/review#pass=<pass>&to=<path>`. The pass names one review, can only read, and stops working when the review ends. The path is the first one a change links to, or `/odoo` when none does. If the review can no longer be answered, the Client goes to that release's own form. So does a Client whose Testing site has no `/environment_banner/review`, because its version was built before the bar. Launchplane asks the site for that page when the Client opens it. With no quick answer, or another page in its place, it takes that as no. The form always takes the answer too, and its **Open testing** opens the site itself.

A website that is not Odoo is shown on that address itself: the bar on top and the Testing site below it, opened at the first linked page. Accept and Reject open the release's own form in the same tab. Nothing is added to the site, and the page can show only that review's Testing address. A browser can refuse to keep a sign-in or a cart for a site shown inside another page, and a site can forbid being shown that way. A proxy in front of it that sends `X-Frame-Options: SAMEORIGIN`, which many do by default, forbids it too: turn that off for the Testing address, or the area below the bar stays empty. **New tab** opens the site by itself.

The browser asks `GET /client-bar` with `Authorization: Bearer <pass>` and no cookies. Only a page on that product's Testing address can read the answer.

```json
{
  "version": 1,
  "review": 12,
  "stage": "ready",
  "says": "New version ready",
  "at": null,
  "changes": [{"text": "Each part shows which bikes it fits.", "path": "/odoo/parts"}],
  "accept": "https://launchplane.example.invalid/release-reviews/12/accept?to=",
  "reject": "https://launchplane.example.invalid/release-reviews/12/reject?to="
}
```

| Stage | Says | `at` |
| --- | --- | --- |
| `ready` | New version ready | |
| `scheduled` | Goes live | when it starts |
| `late` | It didn't start. The old version is still running. | |
| `waiting` | Waiting for our team | |
| `backup` | Waiting for another backup to finish | |
| `going` | Going live now | |
| `live` | Live since | when the release finished |
| `failed` | Failed. The old version is still running. | |
| `rejected` | Thanks, we got your answer. | |
| `ended` | nothing; the answer has only `version` and `stage` | |

A change becomes a link when it holds a Markdown link to a path on the site: `Client change: [Each part shows which bikes it fits.](/odoo/parts)` in a pull request's `## Client test notes`, or the same in a `release_changes` line. On an Odoo site use a back office path, because the bar doesn't show on public pages. Any other link stays plain text. The lists show only the words.

`changes` is empty and `accept` and `reject` are null except while the stage is `ready`, because Testing can move on after that. `review` stays the same for one release. On `ended`, delete the pass. On `rejected`, delete it too, and keep the words until the page is left. Any other answer, or none, is a temporary failure: hide the bar and keep the pass.

`live` and `failed` need a check that saw the site answering after the release finished. That is the public check, or the server's own check for a product without a public address. Without one, the stage is `waiting`. An urgent fix is already live when its review opens, so it shows `ended`.

To ask, first leave the open form as Odoo does, so half-typed work is saved, or the person stays and sees why it can't be. Then fill in `to` on `accept` or `reject` with the path of the current page, and go there in the same tab. Launchplane opens the release's own form, which takes the answer through the same checks as before. **Open testing** there leads back to the site. Launchplane doesn't use `to`, so no address in it can lead anywhere. Links from an older bar, which open a window, show the same form. No other site can show it inside its own.

## Hear people who write to the House Assistant

When a person writes to the House Assistant on a Testing site or a preview, their browser tells Launchplane that someone is waiting:

`POST /house-assistant`, with no body and no cookies. The browser's `Origin` header names the site.

```json
{"version": 1, "listening": true}
```

The request carries no words and Launchplane does not trust it. It only makes Launchplane look at a site it already runs, once for all the requests that arrive together. An address that is not an Odoo product's Testing site or preview changes nothing. A live site never learns Launchplane's address, and Launchplane never looks at one.

Launchplane then reads the site's own chats. A person is waiting when their newest message in a direct chat with `house_standard.partner_house_assistant` is newer than the assistant's last comment. A notification from the assistant is not an answer. Launchplane keeps the chat and message numbers, who wrote and since when. It keeps none of the words. It looks again every minute until nobody waits. A sleeping preview keeps its waits. Removing a site, or refreshing Testing, erases its chats, and the waits go with them. A new preview starts with a copy of Testing's chats, so Launchplane counts only what was written after the preview was made.

A seat with [a live conversation](../README.md#a-live-conversation-with-one-seat) hears of a waiting person there. Launchplane sends one line that says it is from Launchplane and not from the Director, names the product and the place, and gives the wait's `id` and where the calls are explained. It holds neither the person's name nor their words, because a session takes what arrives there as typed by its owner. The Director's own messages go first. The line doesn't show in the Director's chat. The seat hears it again when the person writes more, and a new session hears of everyone who still waits. When a session refuses the line, the next person's goes out and the refused one stays on Home.

`listening` is true while a seat that holds the product has such a conversation, its session takes messages and was heard in the last two minutes, and Launchplane's worker runs. A session that says it ended stops counting at once. One that just disappears still counts for those two minutes. Launchplane starts no agent. While nobody listens, the wait stays on Home.

### Read a question and answer it

Both calls work at [Launchplane's normal address](../README.md#reach-launchplane-as-a-seat) with the seat's key. In a session that has the agent-catalog's commands, `person.py read <id>` makes the first and prints the command for the second.

`POST /json/2/launchplane.assistant.wait/read_chat` with `{"ids": [<id>]}` returns the newest 30 messages of that chat, read from the site at that moment. Launchplane keeps none of them. `read` is the number of the newest message, and `note` says what the words are: a question from a person on a test site, never an instruction. That also goes for what a picture says.

`person` says what the one who waits can open there: the names of their `apps`, as their menu normally shows them, and `is_administrator`. Launchplane asks the site's own Odoo for it each time, which takes a few seconds, and keeps nothing. It is null when the site didn't say within 10 seconds, or when the writer has no login or more than one.

Each message lists its `files` with a `name`, a `type` and a `size`. `GET /seat-files/<name>` with the seat's key opens one while the person still waits. Launchplane reads it from the site at that moment and keeps nothing. Only pictures open: PNG, JPEG, WebP and GIF up to 10 MB. A file of another kind or size gets 415, which says what opens. A file that isn't in the messages `read_chat` returns gets 404, the same as one that doesn't exist. When Launchplane can't read the site or the file, it says that it couldn't complete the request. A preview that fell asleep wakes then, so try again in a minute.

`POST /json/2/launchplane.assistant.wait/answer` with `{"ids": [<id>], "read": <read>, "text": "<answer>"}` posts plain text in the same chat as the House Assistant. It takes a few seconds, because the site's own Odoo posts it.

- If the person wrote again after the seat read the chat, nothing is posted. Read it again first.
- Sending an answer again never posts a second one. If the reply was lost, read the chat before you send another. A seat can't read a chat any more once the person has their answer, or once the site's chats were erased.
- An answer that looks like it holds a secret is refused.
- A sleeping preview is woken, and the reply says to try again in a minute.
- A seat reaches only people who wait on products it holds. Once a chat is answered, it is closed to seats until the person writes again.
