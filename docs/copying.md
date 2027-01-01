# Copying a lane's data

Launchplane puts a data release behind the back-soon page before any writer stops. The old build, its database and its files stay available for recovery while the new build updates an overlay inside the product's LXC. A candidate that fails its check is discarded. The original build is checked and reopens on its own data.

Before changing the production base, Launchplane stops the candidate, takes and checks a Proxmox snapshot of the product's LXC, and merges the overlay. The build restarts on plain files and passes its check again before the site opens. Testing and previews seal their checked changes locally without taking a guest snapshot. The production release has its own checked PBS backup. Launchplane starts that backup before the maintenance window. The host handles its usual scheduled backups. [Release backup timing](https://github.com/cbusillo/direction/issues/194#issuecomment-7460452106)

After an accepted product release passes its public check, the worker keeps its snapshot and the previous healthy accepted release’s snapshot. It removes older snapshots only when their names, release details and capture times match this product’s requests. A pending rollback defers cleanup. A storage error leaves the release alone and the worker retries. Host backups and operator snapshots stay in place.

When a merge is interrupted, leave the site behind the back-soon page. The request resumes the merge against the same checked snapshot and the same saved changes. It checks the base before restarting the build. After the site opens, returning to an earlier build uses the data in the base at that time. If the earlier build cannot serve that data, the Director decides how to recover. [Production recovery](../DIRECTION.md#purpose)

Finish any recorded control upgrade before adopting the standard lane layout. The shared move runs on the control site’s host. The adopted NGINX door must forward its application, session, event and WebSocket requests to the control proxy. The legacy Compose door still targets the legacy app. The control host uses `TraefikProxy.on_control` to start or recreate a loopback-only HTTPS listener. Confirm the adopted NGINX door reaches the same instance before enabling self-release. The host uses the installed NGINX release-status directory. NGINX stays in maintenance while PostgreSQL refuses application connections and the switched route answers the database-free `/web/health` check. The candidate already passed its data and attachment checks on plain files before the switch. If that check fails, Launchplane verifies that no application connection got through before it checks the earlier build on current data. If either proof fails, the site stays in maintenance and the request names the control administrator. [Control rollback decision](https://github.com/cbusillo/launchplane-next/issues/418#issuecomment-7806968634)

The Launchplane seat owns production adoption. From the installed `deploy/odoo` directory, render the door using the installed control proxy port.

```sh
python3 production/settings.py --render-control-door private/production-sign-in.json \
    "$proxy_port" > "$candidate_door"
```

The render keeps the installed sign-in settings and sends the application, session checks, event intake and WebSockets to the same loopback proxy. A revision read also goes through that proxy to the serving build. Validate the candidate with NGINX and keep the prior door configuration. Put the candidate in `private/door/rules.conf` by renaming a whole file, and let `private/production-door.conf` be one line that includes it. Don't change that second file while the door runs, because the door wouldn't see it. Then the door reads the rules with `docker compose exec -T door nginx -s reload`, and nobody notices. If nginx can't take the new rules while it runs, it says so only in its log and keeps the earlier ones. Replace the door then, with `docker compose up -d --no-deps --force-recreate --wait door`. An update does all of this itself, and leaves the door alone when its rules are the same. Check HTTP access, Authentik's callback and a signed-in WebSocket. Compare `/launchplane/release-status?revision=1` with the serving image label. The serving and fallback images need that revision route before adoption. The legacy installer and upgrade commands are for the legacy door.

The copy uses the production host's scoped Proxmox token for the LXC snapshot and PBS backup. Release work checks both visible storage jobs and the bound guest's lock while the site stays open. The guest lock also covers a scheduled backup run by another account. Proxmox arbitrates concurrent backup starts. If the guest lock remains, the release names the lock for the storage operator to check. If storage forces the site to reopen before the merge, Launchplane takes a fresh PBS backup and snapshot on retry. Recheck the overlay on a disposable guest after upgrading Proxmox and before using it for another release. Use the full-size proof for the product's expected back-soon window. [Overlay and recheck decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488325696)

## Attach a disposable bed

Use `scripts/prepare-bed-host` on the assigned bed with an existing Proxmox-managed LXC. The data under `/srv/launchplane/data` belongs on its managed root device or a managed mount included in backups. For the attached host named `NAME`, put the Proxmox CA as `proxmox-ca.pem` and the binding with `origin`, `node`, `storage`, `vmid` and `hostname` as `guest.json` in `tls/hosts/NAME/`. Before upgrading a control instance with bound products, put each attached host's approved guest token in `private/guest-access/NAME/proxmox.token`, readable only by the worker. Use the token format `USER@REALM!TOKEN=SECRET`. Rotate it by replacing the file atomically. The worker reopens connections when the file changes. The offline control self-backup still uses its own control credential. The worker checks which volume holds the data before using the binding.

The Journey fixture reissues the retired disposable pool executor token under
the bed lock. Its private configuration names the existing out-of-pool guest
IDs in `executor_denied_guests`. It checks a read of its own guest and a 403
for each listed guest. Retirement expires the token and removes its worker
file, including after a failed run. The token also has a six-hour expiry
in case cleanup cannot reach the host.

For a self-release rehearsal, call `BedHost.control_backup` with the control
bed, the allocator's existing booking and the local backup image. Pass the
legacy install as the preparation callback. The fixture verifies the fresh
allocation before that install, then binds only the tagged control guest and
checks access as the backup image's own user. These are the installed
offline helper's backup inputs. The ordinary gated move still needs its
own rehearsal. Run long work under the allocator's usual heartbeat. The scratch guest and
every configured outside guest must refuse the credential. On exit it
expires the executor, removes the fixture's PBS archives and binding, and
checks that the control guest is out of the pool. Retire the pair through
the allocator to remove its LXC snapshot.

The rehearsal's pair must be on the Proxmox host its private configuration
names. The full test run makes its pairs in the testing pool, not on that host.

The prior trials measured overlay setup, refusals, merge-back and restores on invented data. See the step issue for the full-size proof on restored OPW data. [Overlay trial](https://github.com/cbusillo/launchplane-next/issues/178) · [Merge-back trial](https://github.com/cbusillo/launchplane-next/issues/179) · [Step 66](https://github.com/cbusillo/launchplane-next/issues/191)


## Testing refresh

Launchplane selects the newest PBS archive of the serving production build and data set, except one the backup server found damaged. Restoring and checking it in testing is its check. It restores that data-set directory into private staging on the testing host using the production host's scoped token. The new database and filestore stay private while the scrub and independent checks run. Testing switches only after they pass. The checked testing files saved for new previews are separate from the running testing data.

Testing and its previews share one base. A refresh of an Odoo site first makes a copy-on-write copy of the files the serving Testing saved for previews, and keeps those whose bytes still match their names. It then reads the whole backup, compares each of those files with it and writes only the files that are new or different, or larger than 64 MiB. A saved file that the backup doesn't have is left out. The first refresh on a server has nothing to share and writes everything, and so does one that can't use the saved files. Testing serves its own data until the switch, and a refresh that stops part way can be asked for again.

The time is mostly the reading of the backup, so it depends on the link to the backup server and not on how much changed. Files share disk space only where the server's storage allows it, as ZFS on prox-main does. On other storage the copy is a full one.

ZFS counts each copy in full against a dataset's quota, although shared files take no extra space on the disk. A quota therefore refuses work that would fit. With one, allow for every copy at its full size: the serving Testing and its saved base, the same two again during a refresh, and one for each preview. Without one, Launchplane sees the space that is really free on the disk, and starts no new preview with less than 15% of it free. A refresh and a check of a new version look at memory and processor only, not at the disk. On a disk shared with other servers, watch its free space.

A [check of a new version](../README.md#check-a-version-on-fresh-data) restores the same way and takes every step up to the switch. It then deletes the copy, its database and its files, and records the pass once they are gone. Testing keeps serving its own data, and nothing is saved for previews. The check needs the same free room as a refresh.

Before scrubbing, Launchplane compares the restored database and any filestore files with the bytes in the archive. It also checks both directories when saving a preview source and when making a copy from it.

## Standalone copies

`POST /lanes/{product}/{lane}/copy` makes an independent writable copy of a non-production lane's database and files. The serving instance stops writing during the copy and is checked before it reopens on its own data. The copied data is available for inspection. A release makes its own copy from the data serving at the time of release.

Send an empty JSON object with a scoped administrator bearer. The addon returns `202` and a `Location` header. Read that location to see whether the copy succeeded, where it is, and whether the original is serving again.

```sh
curl -i -H "Authorization: Bearer $LAUNCHPLANE_TOKEN" --json '{}' "$LAUNCHPLANE_URL/lanes/$PRODUCT/$LANE/copy"
```

A standalone copy belongs to the caller. Name its data set when retiring it. Launchplane clears the older copies it made for releases once a release has ended and the lane serves. On a live site only a release that switched does that.

An independent copy writes the full data set when storage cannot share the file blocks. An Odoo copy also reads the source and copied files to verify their bytes. Expect a longer pause on a large lane than for a release overlay.

## Import a legacy Odoo capture

First Deploy the verified Odoo build to testing. Keep testing connections, settings
and background jobs empty for the import. A testing hold works the same way as
on an ordinary refresh.

The storage operator reads the production guest's existing PBS catalog through
the approved storage path. Save the content list's data array privately and use
its newest verified archive. Keep the copied guest stopped and production
unattached. Read the archived mounts to identify the paired database and
filestore. Recover PostgreSQL on a writable copy with a trusted image of the
same major version and no network. Export the database with `pg_dump -Fc` and
measure the restore separately.

On the isolated control host, use the configured testing database image and a
private worker-owned `legacy-imports` directory with mode `0700`. The operator
attests that both inputs came from the named checked archive. The stage command
loads a fresh managed cluster and prints the load and packaging times and the
receipt digest. The worker checks that digest and the paired attachment paths.

```sh
uv run scripts/stage-legacy-import.py --catalog "$CATALOG" --volume "$VOLUME" \
  --guest "$SOURCE_GUEST" --registration "$REGISTRATION" --image "$TEST_DB_IMAGE" \
  --dump "$DATABASE_DUMP" --filestore "$DATABASE_FILESTORE" --destination "$IMPORT_DIRECTORY"
```

Send `{"legacy_import":"<receipt digest>"}` as a Seat holding the product or as an administrator to
`POST /lanes/<product>/testing/refresh` with a fresh idempotency key. The worker
checks the receipt and package before the restored database has a listener.
Import requires every attachment file the database names and keeps the local pictures a signed-out visitor can fetch.
It keeps each served website’s company name because signed-out visitors can see it.
Name replacement still applies when the company contact is a person’s contact or a user.
The scrub clears company contact details and other private records, aliases accounts, and disables outgoing payments.
Post-update checks gate the switch. The export and filestore must come from the same PBS capture.
Use a testing build that reads the captured schema before updating through an ordinary move.

Keep the bundle while its request is active. Once the result and current route
have been read back, remove the private bundle, dump, extracted input and
stopped copy. A second import uses a fresh request. The legacy receipt never
qualifies as the managed production backup for a release.
`odoo.testing.public_photos` maps a controller photo model to its binary `field`
and listing `parent`. The parent supplies `_display_enabled` and `_visitor_domain(website)`.
For a website import, set `odoo.testing.image_detail` to a local detail path or a slash-terminated index path with detail links.

## Prepare a serving Odoo site for adoption

A [website with its own database](#take-over-a-website-with-its-own-database) follows the same steps.

Use invented data on the throwaway guest. The testing import command only
packages a copy for Testing. For production, use the serving site directly.

Before the pause, check the guest and the backed-up data mount, the latest
checked archive, free space for both pairs, and the inverse for the visitor
route. Keep the source serving while you preload the compatible Odoo and
PostgreSQL images. Give the managed layout its own paths, network, listener and
database logins. Keep the destination route closed and its outside connections
off. Keep the existing external health check on the serving site.

Before the pause, check the source's file-backed attachments and confirm that
it has one application owner and needs no separate database grants.
Keep the original data and its verified backup until the retention decision.

Only reopen the old route before the candidate can take writes, after fencing
the candidate and reading the unchanged source back. After the route opens,
check for candidate writes and effects before contemplating that return. An
uncertain result or any new write keeps the old writer fenced. Preserve the
current pair. Restore a whole guest stopped and isolated, with Docker, other
legacy launch paths and network access fenced before its first boot.

### Rehearse and request adoption

On an attached throwaway guest, register the canonical address and the exact
image that the legacy site is serving. Keep the legacy deploy paths held while
its application continues to serve. Put the adoption profile in the worker's
private delegated data directory as `adopt-PRODUCT/source.json`. It names the
serving Compose group under `serving`: its `project`, the Docker IDs of its
`database` and `web`, and the IDs of any containers in `jobs`. Use invented
data for the throwaway proof. The profile holds no credential values.

Deploy the exact verified build in Testing and request its ordinary release
review. The worker copies the serving database with `pg_basebackup`, run by
that database's own image inside its network. The isolated loader reads the
serving filestore once, through a read-only mount, after loading the database.
It checks every file listed by that copy of the database. A missing or changed
file stops the practice without changing the serving site. A base backup
requests a checkpoint and switches the write-ahead log. Archiving also saves
its small history file. The database must allow a replication connection
from 127.0.0.1, as the stock image does.

The practice needs room for the backup, the loader's source and the loaded
database. The dump is removed before the files are copied, so allow the larger
of one more database folder or the filestore. Keep one additional database
folder free for serving writes. The worker estimates this from the space used
on disk and refuses before copying if there is too little room. Keep
Launchplane's data folder on the site's disk.

The worker loads the copy in isolation, checks its paired data, measures the
load while the original site keeps serving, and deletes the copy. The Accept
window shows the measured time and Details explains why the actual pause includes more work. The review binds
the exact image, settings, visitor route, destination and rehearsal. New leads
can arrive on the old site after acceptance.

At the accepted release time, Launchplane checks the guest backup, verifies
the bound facts, installs the back-soon page, and stops the old writers. It
disables their restart policies, reads back the fence and checks the guest
snapshot of the stopped source.
The worker copies the final stopped PostgreSQL cluster locally and runs only
that copy in isolation for the dump, with the image the old database itself
ran. It restores into the managed PostgreSQL cluster, which runs the product's
declared image. That image may be the same PostgreSQL version or a newer one.
An older one is refused. It then copies the matching filestore locally. It checks the database
settings, sequence values, ownership and attachment bytes before opening the
lane. The new site then passes [the check](odoo.md#the-check) every later
release passes, declared modules included. The checked backup and snapshot
remain available for recovery.

If the public check fails after the switch, the worker puts up Back soon and
keeps the new data. Once the public address works again, the Director opens
production recovery and chooses **Try again**. The worker checks
the original writer fence, starts and checks the same new site on its own
data, and verifies the public address before and after reopening it. If a
check still fails, Back soon stays in place and the action becomes available
again.

If the release fails before the switch, Launchplane can reopen the unchanged
legacy site after the gate fences the candidate and its writers stop. Once
the gate commits a switch, Launchplane preserves the new data if the public
check fails. The old writer stays fenced. A successful public check establishes
the first managed release. After the next accepted and verified release,
ordinary rollback runs the adopted build on current data.

### Take over a website with its own database

A website that isn't Odoo moves by the adoption above, with these differences.

- Only the database moves. A web or job container that keeps files in a writable mount is refused. Move what it needs out first.
- The old web container's `DATABASE_URL` names the database to move. Launchplane never falls back to another one.
- The new site finds its database through `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` and `PGPASSWORD`. Everything lands in the database `app`, in the schemas it had.
- Declare its [private settings](../README.md#move-production-settings) and have the host operator place the files first.
- Its next release needs a Testing copy, so declare [how to clean one](data-sets.md#clean-a-copy-of-live-data) first.

#### Swap Swarm services for plain containers first

Swarm restarts a container that Launchplane stops, so the adoption refuses a Swarm service. In the Director's
window, the host operator swaps the web and database services for the same two containers under Compose. Visitors can't
use the site while that runs.

1. [Shut the old tool out](the-move.md#shut-the-old-tool-out). Take a snapshot and a backup of the server and check them.
   The old proxy must find the site by its service name, as a file route does.
2. On that server, run the script with Python 3 and Docker's Compose plugin. It copies what runs now. It changes
   nothing if data is outside a named volume, or if a plain container would lack a setting it knows about. If a later step fails,
   it puts the services back. If it is cut off, run it with `undo`.

   ```sh
   python3 swap-swarm-pair.py swap WEB_SERVICE DATABASE_SERVICE
   ```

   If only this site uses one of its networks, the script asks for another container there. Docker can lose such a network for
   a moment when the site stops, and then the old site might not start again. Keep one there until the move is finished:

   ```sh
   docker run --detach --restart always --name keep-NETWORK --network NETWORK DATABASE_IMAGE sleep infinity
   ```

3. Open the site and compare its data. If anything is wrong, undo the swap. Then put [the lane proxy in front](the-move.md#put-the-lane-proxy-in-front-of-a-serving-site),
   with the site's own `web_port` and `health` and `"events": false`, and rehearse. The project is `old-site`, and each
   container has its service's name.

The script is [scripts/swap-swarm-pair.py](../scripts/swap-swarm-pair.py). It holds both services with a rule that no server
meets, so setting one back to 1 copy starts nothing. A new deploy from the old tool would remove that rule, which is why its key
goes first. Two PostgreSQL servers on one volume damage it.

To undo the swap before the takeover starts, or after Launchplane has brought the old site back, run it with `undo` in place of
`swap`. If the lane proxy is already in front, take its file out of the ingress first. Then [let the old tool back in](the-move.md#shut-the-old-tool-out). Never run it while a takeover is under way or after one has finished.

#### Keep a scheduled job running through the move

The old tool's schedule can't reach the plain containers, and Launchplane starts the new background service only at the switch.
For the time between, give the swap the new version's own `background_service` command. It runs in a container of its own beside
the old site.

1. The version the old site runs must already have the command, and the command must
   [read when the job last ran](data-sets.md#work-that-must-run-only-on-the-live-site). Release that version through the old tool first.
   The takeover needs the old site to run the same build anyway.
2. Here the old tool is shut out last, not first, because until then its schedule runs the job. Write down which of its
   schedules are on. Take the snapshot and the backup and check them. Then turn those schedules off, take away the old
   tool's access to the server, wait for what it already started, and swap at once.
3. Swap with the command at the end:

   ```sh
   python3 swap-swarm-pair.py swap WEB_SERVICE DATABASE_SERVICE JOB_COMMAND
   ```

   Check in the log of `WEB_SERVICE-job` that the job ran. Leave the command out of an `undo`.

4. Add the Docker ID of `WEB_SERVICE-job` to `jobs` under `serving` in the adoption profile, then rehearse. The takeover stops
   that container before the site. If Launchplane brings the old site back, it starts the job again too.
5. Launchplane starts the new service once the public address answers. It catches up on a run that came due meanwhile. Check that
   it ran.

If the swap refuses, fails or is undone, give the old tool its access back and turn on at once exactly the schedules that were
on. They don't read when the job last ran, so one can run that period once more. A job that only does what is due finds
nothing left to do.

A run is missed only if the site is closed for its whole period.

#### When going back stops being free

Until the switch, going back loses nothing. Launchplane does it when a check fails or the release is cancelled, and the
old site still has every write visitors were told it saved. Count the switch as the first new write. From then on the old
database lacks whatever visitors and the site itself wrote after it, so Launchplane keeps the new data and never starts the old
site. Keep the old volume and the held services until the Director says otherwise.
