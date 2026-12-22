# Copying a lane's data

Launchplane puts a data release behind the back-soon page before any writer stops. The old build, its database and its files stay available for recovery while the new build updates an overlay inside the product's LXC. A candidate that fails its check is discarded. The original build is checked and reopens on its own data.

Before changing the production base, Launchplane stops the candidate, takes and checks a Proxmox snapshot of the product's LXC, and merges the overlay. The build restarts on plain files and passes its check again before the site opens. Testing and previews seal their checked changes locally without taking a guest snapshot. The production release has its own checked PBS backup. Launchplane starts that backup before the maintenance window. The host handles its usual scheduled backups. [Release backup timing](https://github.com/cbusillo/direction/issues/194#issuecomment-7460452106)

After an accepted product release passes its public check, the worker keeps its snapshot and the previous healthy accepted release’s snapshot. It removes older snapshots only when their names, release details and capture times match this product’s requests. A pending rollback defers cleanup. A storage error leaves the release alone and the worker retries. Host backups and operator snapshots stay in place.

When a merge is interrupted, leave the site behind the back-soon page. The request resumes the merge against the same checked snapshot and the same saved changes. It checks the base before restarting the build. After the site opens, returning to an earlier build uses the data in the base at that time. If the earlier build cannot serve that data, the Director decides how to recover. [Production recovery](../DIRECTION.md#purpose)

Finish any legacy control release and [disable its timer](../README.md#release-production-launchplane) before adopting the standard lane layout. The shared move runs on the control site’s host. The adopted NGINX door must forward its application, session, event and WebSocket requests to the control proxy. The legacy Compose door still targets the legacy app. The control host uses `TraefikProxy.on_control` to start or recreate a loopback-only HTTPS listener. Confirm the adopted NGINX door reaches the same instance before enabling self-release. The host uses the installed NGINX release-status directory. NGINX stays in maintenance while PostgreSQL refuses application connections and the switched route answers the database-free `/web/health` check. The candidate already passed its data and attachment checks on plain files before the switch. If that check fails, Launchplane verifies that no application connection got through before it checks the earlier build on current data. If either proof fails, the site stays in maintenance and the request names the control administrator. [Control rollback decision](https://github.com/cbusillo/launchplane-next/issues/418#issuecomment-7806968634)

The copy uses the production host's scoped Proxmox token for the LXC snapshot and PBS backup. Release work checks both visible storage jobs and the bound guest's lock while the site stays open. The guest lock also covers a scheduled backup run by another account. Proxmox arbitrates concurrent backup starts. If the guest lock remains, the release names the lock for the storage operator to check. If storage forces the site to reopen before the merge, Launchplane takes a fresh PBS backup and snapshot on retry. Recheck the overlay on a disposable guest after upgrading Proxmox and before using it for another release. Use the full-size proof for the product's expected back-soon window. [Overlay and recheck decision](https://github.com/cbusillo/direction/issues/194#issuecomment-7488325696)

## Attach a disposable bed

Use `scripts/prepare-bed-host` on the assigned bed with an existing Proxmox-managed LXC. The data under `/srv/launchplane/data` belongs on its managed root device or a managed mount included in backups. For the attached host named `NAME`, put the Proxmox CA as `proxmox-ca.pem` and the binding with `origin`, `node`, `storage`, `vmid` and `hostname` as `guest.json` in `tls/hosts/NAME/`. Before upgrading a control instance with bound products, put each attached host's approved guest token in `private/guest-access/NAME/proxmox.token`, readable only by the worker. Use the token format `USER@REALM!TOKEN=SECRET`. Rotate it by replacing the file atomically. The worker reopens connections when the file changes. For the Journey fixture, `NAME` is `lp-journey-guest-VMID` for its configured production guest. Use the Journey's approved disposable pool credential for this fixture. It stays available across both runs when the fixture detaches its Docker certificates. The offline control self-backup still uses its own control credential. The worker checks which volume holds the data before using the binding.

The prior trials measured overlay setup, refusals, merge-back and restores on invented data. See the step issue for the full-size proof on restored OPW data. [Overlay trial](https://github.com/cbusillo/launchplane-next/issues/178) · [Merge-back trial](https://github.com/cbusillo/launchplane-next/issues/179) · [Step 66](https://github.com/cbusillo/launchplane-next/issues/191)


## Testing refresh

Launchplane selects the newest checked PBS archive of the serving production build and data set. It restores that data-set directory into private staging on the testing host using the production host's scoped token. The new database and filestore stay private while the scrub and independent checks run. Testing switches only after they pass. The checked testing files saved for new previews are separate from the running testing data.

## Standalone copies

`POST /lanes/{product}/{lane}/copy` makes an independent writable copy of a non-production lane's database and files. The serving instance stops writing during the copy and is checked before it reopens on its own data. The copied data is available for inspection. A release makes its own copy from the data serving at the time of release.

Send an empty JSON object with a scoped administrator bearer. The addon returns `202` and a `Location` header. Read that location to see whether the copy succeeded, where it is, and whether the original is serving again.

```sh
curl -i -H "Authorization: Bearer $LAUNCHPLANE_TOKEN" --json '{}' "$LAUNCHPLANE_URL/lanes/$PRODUCT/$LANE/copy"
```

A standalone copy belongs to the caller. Name its data set when retiring it. Launchplane may clear older copies it made for releases after it confirms the lane is serving.

An independent copy writes the full data set when storage cannot share the file blocks. Expect a longer pause on a large lane than for a release overlay.

## Import a legacy Odoo capture

First Deploy the verified Odoo build to testing. Keep testing connections, settings
and background jobs empty for the import. A testing hold works the same way as
on an ordinary refresh.

The storage operator reads the production guest's existing PBS catalog through
the approved storage path. Save the content list's data array privately and use
its newest archive with successful verification. Restore that exact archive
stopped. Make no attachment to the production guest. Read the backup's archived
container mounts to identify the PostgreSQL cluster, its Odoo database and that
database's filestore. Use only those two data inputs. Recover PostgreSQL with its
matching major version in isolation, with the storage copy writable and no
network. Use a trusted PostgreSQL image and generate a custom-format dump of the
Odoo database with `pg_dump -Fc`. Measure the restore separately. Keep the copied
guest stopped throughout.

On the assigned isolated control host, as the storage operator, use the testing
database image already present on the host. Run the stage command with the
deployment's private `legacy-imports` directory, owned by the worker and mode
`0700`. The stage command loads into a new PostgreSQL cluster using the normal
Launchplane database role and access rules. It prints the load and packaging
times and the receipt digest. Supply the source volume ID and guest ID from the
checked catalog and the ID of the testing product registration. The operator
attests that the dump and files both came from that capture. The worker checks
the capture receipt and bundle digest, and checks that the captured attachment
paths resolve within the paired files before scrub.

```sh
uv run scripts/stage-legacy-import.py --catalog "$CATALOG" --volume "$VOLUME" \
  --guest "$SOURCE_GUEST" --registration "$REGISTRATION" --image "$TEST_DB_IMAGE" \
  --dump "$DATABASE_DUMP" --filestore "$DATABASE_FILESTORE" --destination "$IMPORT_DIRECTORY"
```

Send `{"legacy_import":"<receipt digest>"}` as an administrator to
`POST /lanes/<product>/testing/refresh` with a fresh idempotency key. The worker
checks the receipt and package before the restored database has a listener.
Set the product's normal attachment check to a known synthetic file in the
paired data. Import keeps that file and removes other attachments and their
files, messages, leads and passkeys. It replaces contact names, user logins and
bank account numbers, disables outbound payments and clears usual contact fields. Declare any additional
product-owned text or retired columns through the regular testing scrub rules.
The private checks run after the module update. Nothing switches if the
attachment, scrub, update or checks fail. If the source file check fails,
check the exported database and filestore against the same PBS capture. If the
scrub cannot read the captured schema, use a testing build that loads that
schema and update testing through its ordinary move after the import.

Keep the bundle while its request is active. Once the result and current route
have been read back, remove the private bundle, dump, extracted input and
stopped copy. A second import uses a fresh request. The legacy receipt never
qualifies as the managed production backup for a release.
