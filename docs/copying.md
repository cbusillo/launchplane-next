# A copy of a lane's data

`POST /lanes/{product}/{lane}/copy` puts a serving lane behind the back soon page, copies its database volume and its files volume into a new data set while everything of the lane is stopped, and brings the same instance back on its own data. On the proof bed, send an empty JSON object for a registered product’s non-production lane with a scoped administrator bearer. The addon returns 202 and a Location. Poll that request to read the result.

Nothing uses the copy this call makes. No module is updated on it, no instance is started on it, visitors are never sent to it, and no release is committed. [A release that updates](odoo.md#a-release-that-updates) makes a copy of its own the same way, inside its own freeze, and never uses one made here: the copy's request changes the route twice, to the back soon page and back, and both are edits at [the gate](the-move.md#the-gate).

```
curl -i -H "Authorization: Bearer $LAUNCHPLANE_TOKEN" --json '{}' "$LAUNCHPLANE_URL/lanes/$PRODUCT/$LANE/copy"
```

## What it does

The call checks the serving instance, its mounts and the source data set before putting the address behind the back soon page. The database and files must occupy directories on one mounted data-only filesystem. A lane on older ordinary volumes needs its data staged on provisioned storage before its first snapshot release. An unsuitable source stops the request while the lane still serves.

After the proxy loads the maintenance route, Launchplane stops the background service, the web part, then PostgreSQL. It reads PostgreSQL's exit code and checks for other containers holding either volume. One storage snapshot captures the stopped pair. A writable clone shares those blocks until either side writes. The pool checksums the data. Launchplane reads the clone's origin and mount before it uses the copy.

A standalone copy starts nothing on the clone. It restarts and checks the original before routing visitors back. The request ends with `copied`, `data_set` and `copied_to`, or `not copied` with the reason once the original is back. While recovery waits for the original's check, the request stays working and the back soon page stays up. The release path updates the clone before starting its web part; a failed candidate brings back the original.

## After a kill, a lost reply or a cancel

The request and source identify the snapshot. Before retrying a snapshot or restarting the source database, the host removes any surviving snapshot helper for that source and waits for removal. If the clone’s inventory reply is lost, the request stays working and reads it again. A confirmed missing or mismatched mount still prevents use of the copy. A retry can create a missing clone from that snapshot, or reuse the already mounted clone when its origin matches. A snapshot alone never starts a candidate. If the release may already have updated the clone, the existing release recovery brings back the original. A conflicting storage object is left intact.

## A copy on the host

`GET /running` shows the copy's source and generation. The data set's `storage_ready` reading checks the filesystem and the backing directories of its Docker volumes. A standalone copy belongs to the person who asked for it. Later moves preserve its writable data until an operator retires the copy by name.

## Old copies go

When a release has switched and has nothing else left to do, it prunes older copies its releases created before it answers. This is every [move](the-move.md) the gate has committed, whether or not it copied. The lane and the proxy are read again before each deletion, and the lane keeps:

| The card says | Which data set |
| --- | --- |
| `Kept: the lane serves from it.` | The one the instance receiving visitors runs against. |
| `Kept: the last release replaced it.` | The one the serving data set is a copy of, by its label `launchplane.copy-of`, where the release that made that copy also started the instance that serves. |
| `Kept: the lane's data was copied from it by an earlier release.` | The same data set, once a later release has switched and kept the lane's data. |
| `Kept: retire this copy by name to delete it.` | A standalone copy or one without a verifiable release marker. |
| `Kept: it is no copy, and a release deletes only copies.` | Any other data set that is not labelled as a copy, such as the one a lane began on. |
| `Kept: a part of the lane runs against it.` | A copy an instance or a background service still runs against. |

Only volumes marked at creation as copies for a release are eligible for automatic pruning. A standalone copy, or an older copy whose purpose cannot be proved, stays until retired by name. Eligible copies include an older release copy left unfinished. Each has its own line, `delete the data set <name>`, and is gone from the card and from `GET /running` with it. Its database server, network, obsolete storage and volume references go. Storage promotion can transfer a dependency to a retained clone before the older filesystem is removed. The lane still identifies the data set the release copied.

**A deletion Docker refuses, or does not answer,** is written on its line with Docker's own words or with what failed, and asked for once more. After the second, the copy is left, and the release ends `switched` as it would have. The next release of the lane that switches finds the copy on the host and deletes it then. Until one has, the card says of it `An old copy: the next release that switches deletes it.` Of a copy that a request still at work on the lane is making, it says `A request at work on the lane is making it.` A copy left half deleted, such as one whose database server is gone and whose network Docker would not remove, is a finding on the card and nothing more: a later release copies, updates and switches as if it were not there, and then deletes what is left of it.

While no instance of the lane receives visitors, nothing is deleted. A release that does not switch deletes nothing.

## Known and not fixed

A refused deletion of a release copy can stay until the lane next switches. A release leaves the original, non-copy data set in place. A refused deletion is reported on the request and retried on a later switch. PostgreSQL's clean stop is read from the server's exit code. An interruption after recovery from an unclean stop can still lose the reason for giving up. The lane waits in maintenance as long as the original cannot serve.

## Measured

The following timings come from the prototype before the addon port.

### Snapshot release through the API

On November 28, the normal release API on bed 3 updated an Odoo lane with 843,024 invented files totaling 110,455,322,171 bytes, in addition to its seeded attachments and a PostgreSQL directory of about 1.27 GB. The pool held the database and files together. A failing trial broke the declared attachment on the candidate during its update. The observer timed the first visitor 503 to the first 200 at `/web/login`. After recovery it read the original lead and attachment through the site. After a successful switch it read the updated lead on the new build.

| Trial | New build serving | Original serving after candidate check failed |
| --- | ---: | ---: |
| With other bed tests running | 31.20 s | 44.27 s |
| With concurrent storage and database reads, other bed tests running | 34.11 s | 52.48 s |
| Same release code, other bed tests finished, one waiting API call | 32.03 s | 46.35 s |

All three successful releases exceeded the 30-second target. In the last one, 9.30 s elapsed from starting the update process to asking it to stop, and 13.80 s from starting the candidate web process to recording its completed check. The request card identified the attachment failure and the successful switch in the two trials.

On November 29, the corrected watch on the same original measured **28.90 s** to the updated build and **45.22 s** to the original after the candidate failed its attachment check. The watch matched both HTTP transitions to the release generation in the gate's route file and checked the returning instance against the API answer. It damaged only the mounted clone whose origin was that generation's snapshot. The original lead and attachment were readable through the site afterward.

In the successful request, 5.88 s elapsed from the maintenance route command to starting the updater, 10.47 s from updater start to stop, and 10.74 s from candidate start to recording its completed check. The final visitor result is one observation under the 30-second limit; the earlier timings above show the variation.

Two subsequent bed 3 runs timed every visitor to the lane from the proxy's access log. They measured **17.91 s** and **17.72 s** to the new build, and **27.40 s** and **26.75 s** back to the original after the candidate failed. The original lead and attachment were readable. These timings use the earliest completed maintenance 503 and the earliest completed 200 from the instance named by that request. The proxy records its selected service generation when it handles a request, so a slow 200 from the previous route cannot move either endpoint. The earlier trials used one serial visitor.

### Earlier measurements

The following measurements describe the file copier and the hand-driven storage trial.

On November 24, on the scratch host, with TK's build `sha256:0e2ad09f…` seeded as in [an Odoo product](odoo.md#measured) and one lead with an attachment added:

| | |
| --- | --- |
| What was copied | The database volume, 3,242 files and 141 MB, of which the database `app` is 47 MB. The files volume, 110 files and 4.6 MB |
| From the first back soon answer at the web address to both copies confirmed | 3.9 to 4.2 s, three runs |
| Of that, by the request's lines | Stopping Odoo 0.5 s, stopping the database server 0.9 to 2.6 s, copying and comparing the database volume 1.1 to 1.3 s and the files volume 0.2 to 0.3 s |
| The back soon page, from the route to it to the route back | 10.2 to 11.9 s. Odoo starting and its check are 6.6 s of it |
| A kill between the two volumes, to the lane back | 13 to 14 s after the request began |
| `tests/test_bed_copy.py`, 2 tests | 2 min 12 s |

On November 25, on the scratch host, the copier before and the copier now, each run twice by hand as Launchplane runs it: the source read-only, a fresh volume, no network. The PostgreSQL directory was made with `initdb` by `postgres:18-alpine`, filled with 6,500,000 invented rows and stopped cleanly. TK's volumes were a whole copy of a seeded lane. `Written` is what the scratch container's own ZFS dataset counted as written while the copy ran, read from `/proc/spl/kstat/zfs/guests/` inside the container.

| What was copied | Copier | `cp` | `diff -r` | Written |
| --- | --- | --- | --- | --- |
| A PostgreSQL 18 data directory, 986 files, 1,081,753,146 bytes | before, BusyBox `cp -a` | 2.74 s, 2.02 s | 4.48 s, 7.33 s | 1,083,564,288 and 1,084,170,142 bytes |
| | now, GNU `cp -a --reflink=auto` | 1.19 s, 0.64 s | 2.59 s, 1.86 s | 1,658,617 and 1,858,699 bytes |
| TK's database volume, 3,242 files, 141,194,222 bytes | before | 0.49 s, 0.50 s | 0.58 s, 0.70 s | 141,868,469 and 141,703,566 bytes |
| | now | 0.26 s, 0.49 s | 0.30 s, 0.32 s | 746,683 and 745,823 bytes |
| TK's files volume, 110 files, 4,580,852 bytes | before | 0.06 s, 0.06 s | 0.05 s, 0.06 s | 5,048,148 and 5,039,958 bytes |
| | now | 0.06 s, 0.07 s | 0.05 s, 0.06 s | 475,259 and 467,278 bytes |

- With nothing copied, the same dataset counted 1.7 MB written in 40 s beside the PostgreSQL runs, and 31 MB and 1.9 MB beside TK's, whose lane was serving.
- **The pool's `bcloneused` and `bclonesaved` were not read.** They are properties of the pool `guests` on the Proxmox host, which the builder holds no key to. On that host, `zpool get -Hp bcloneused,bclonesaved guests` before and after a copy gives them. cbusillo/launchplane-next#65 read them for the same two ways of copying on the other scratch container: the pool's saved bytes rose by the copy's size with GNU `cp`, and by nothing with BusyBox's.
- `df` in the scratch container grew by about 543 MB for each copy of the PostgreSQL directory, shared or not: the dataset is charged for a copy either way.
- The comparison costs two to three times the copy. Through Launchplane, from the first back soon answer to both of TK's volumes confirmed: 3.8 s, one run, where it was 3.9 to 4.2 s.
- Fetching the copier's image by digest, through Launchplane, on a scratch host that did not have it: 1.0 s.

### OPW-sized release

On November 27, 2026, two releases through Launchplane ran out of time comparing the files. Visitors saw the back soon page for **349.0 and 348.5 s**, then the original build answered again. Neither request reached the module update or the candidate check. A hand-driven release using a writable ZFS clone served the new build after **18.6 and 18.0 s** on two runs. With the same copier command allowed to finish by hand, the new build served after **593.0 s** and a failed candidate check returned the original after **599.1 s**.

The second bed used the November 19 intake's size/count table to generate 843,024 files of independent random bytes, totaling 110,455,322,171 bytes. The Odoo fixture added its own small files and attachments. The stopped files volume held 843,133 files and 110,459,902,506 bytes. Its PostgreSQL cluster held 3,277 files and 1,268,771,902 bytes against a target of 1,268,299,891. The database contained a seeded TK install, one invented lead with an attachment, and 946,941 padding rows in an unlogged table outside the module. The new build updated `tk_website`, converting the lead to an opportunity. This measured OPW's data size with that module's work.

All outages start at the first HTTP 503 and end at the first HTTP 200 at `/web/login` through the scratch host's visitor proxy. The observer waited 80 ms between completed requests. Trials ran sequentially with existing caches. Read and written are decimal MB from the ZFS counters for the scratch dataset and the trial datasets. They include cached reads. Pool change is the change in allocated bytes on the shared pool, taken from the sample nearest each phase boundary (about 0.8 s apart on the stock runs and 0.2 s on the hand-driven runs). Other users and delayed accounting can move that number in either direction. The counters do not attribute physical device traffic to one guest.

**Today's release through the API.** Each cell gives the first and second run in order. The first had a fault set to damage the attachment when the module updated the copy. The second had the fault removed. Each ran from the same original into fresh volumes, with the first copy removed between runs. Launchplane waited 300 s for the files copier, gave up, and stopped it. The retry began about 5 s after the timeout. Stopping the copier used its 30 s Docker stop grace, during which the comparison continued. Both requests ended `not updated`, and the route returned to the original instance.

| Phase | Seconds | Read (MB) | Written (MB) | Pool change (MB) |
| --- | ---: | ---: | ---: | ---: |
| Stop original | 2.0 / 2.0 | 3.2 / 1.8 | 94.7 / 2.7 | 0.0 / 0.0 |
| Copy and compare database | 3.2 / 3.1 | 2,538.7 / 2,538.4 | 1.5 / 1.6 | 1,324.0 / 145.5 |
| Copy files | 196.2 / 180.9 | 35.8 / 24.0 | 1.1 / 1.1 | 8,043.6 / 11,383.7 |
| Compare files until timeout | 103.9 / 119.1 | 61,035.1 / 71,282.2 | 0.8 / 0.4 | -2,794.4 / -6,385.7 |
| Abandon copy and stop copier | 35.6 / 35.6 | 21,971.4 / 22,242.8 | 1.0 / 0.4 | -15.5 / 12.9 |
| Restart and check original | 8.1 / 7.8 | 87.6 / 87.7 | 1.1 / 1.0 | 0.0 / 0.0 |
| Total | 349.0 / 348.5 | 85,671.8 / 96,176.9 | 100.2 / 7.2 | 6,557.8 / 5,156.4 |

The first abandoned copy added 118.8 GB to the scratch dataset's charge, and the second added 117.7 GB. The pool's net allocation rose by 6.6 and 5.2 GB respectively. A failed release keeps its copy until an operator removes it or a later release switches and prunes it. Retrying with earlier copies still present can exhaust the dataset quota.

**Storage snapshot and writable clone.** Before timing, the same stopped database and files were staged together on one data-only ZFS dataset, and the old build served from it. A visitor saw maintenance before either writer stopped. After PostgreSQL exited cleanly, the host snapshotted that dataset, mounted its writable clone and verified its origin. The test used Launchplane's database start, module update, web start, health and attachment checks, and proxy switch on the clone. The updated lead and padding rows were present on the serving candidate.

The snapshot and clone commands took 0.376 and 0.182 s on the first run, and 0.021 and 0.037 s on the repeat. The repeat's newly mounted clone was charged 8,192 bytes and referenced 117,711,421,440 bytes. The table uses the repeat because the first run's storage sampler stopped when the clone appeared. The timing assumes both volumes already occupy one independently cloneable dataset before the release. This path was operated on the test bed by hand. Launchplane's installed copier still uses `cp` and `diff`.

| Phase | Seconds | Read (MB) | Written (MB) | Pool change (MB) |
| --- | ---: | ---: | ---: | ---: |
| Stop original and hand off | 1.2 | 1.7 | 2.4 | -0.7 |
| ZFS snapshot and mount clone | 0.1 | 0.0 | 0.0 | 0.0 |
| Verify clone and start database | 1.0 | 2.6 | 1.2 | 5.8 |
| Update module | 6.5 | 65.7 | 30.5 | 0.0 |
| Start candidate | 0.5 | 1.2 | 0.7 | 0.0 |
| Check candidate | 8.4 | 69.8 | 26.2 | 0.0 |
| Switch to candidate | 0.3 | 0.0 | 0.0 | 0.0 |
| Total | 18.0 | 141.1 | 61.0 | 5.1 |

**What the same copier takes when allowed to finish.** The stock timeout prevented either API request from reaching its check. On the disposable lane, a hand-driven runner waited for the installed copier image's unchanged `cp`, `diff` and `sync` command to exit on both volumes. Each copy started with the same serving original and fresh destination directories on the same filesystem. Both runs used the same Launchplane update, kind check and proxy operations as the snapshot trial.

The first run pointed the copied lead's attachment at a missing file. The check refused the candidate, and the original answered after **599.1 s** with the lead and attachment intact. The second served the updated candidate after **593.0 s**. Each cell gives the failed check first and the successful switch second. Each outcome was measured once on this bed. Cache state, storage load and the modules updated on production can change the interruption. These comparison runs used a longer wait. The installed API still gives up at 300 s per volume.

| Phase | Seconds | Read (MB) | Written (MB) | Pool change (MB) |
| --- | ---: | ---: | ---: | ---: |
| Stop original | 1.9 / 1.4 | 11.3 / 5.3 | 2.4 / 2.3 | 0.0 / 0.0 |
| Copy and compare database | 3.5 / 3.0 | 2,538.8 / 2,546.6 | 1.7 / 2.1 | -1,161.7 / -2,837.8 |
| Copy files | 200.0 / 214.1 | 2.0 / 89.1 | 0.7 / 0.3 | 6,144.9 / 3,509.0 |
| Compare and sync files | 367.5 / 356.2 | 220,925.6 / 220,836.5 | 0.3 / 0.0 | -3,501.2 / -1,723.2 |
| Start copied database | 0.9 / 1.0 | 1.4 / 9.2 | 1.4 / 1.5 | 0.0 / 0.0 |
| Update module | 7.5 / 8.0 | 59.9 / 68.9 | 30.4 / 30.1 | 0.0 / 0.0 |
| Start candidate | 0.5 / 0.5 | 4.0 / 2.3 | 1.4 / 1.1 | 0.0 / 0.0 |
| Check candidate | 8.5 / 8.5 | 58.0 / 59.0 | 25.9 / 25.8 | 108.3 / 0.0 |
| Retire refused candidate | 1.5 / — | 0.1 / — | 4.9 / — | 0.0 / — |
| Restart, check and route to original | 7.4 / — | 83.5 / — | 0.9 / — | 0.0 / — |
| Switch to candidate | — / 0.3 | — / 0.0 | — / 0.0 | — / 0.0 |
| Total | 599.1 / 593.0 | 223,684.5 / 223,616.9 | 69.9 / 63.3 | 1,590.4 / -1,051.9 |

## Provisioning the storage helper

On a Debian 13 scratch host with OpenZFS tools installed, run `sh deploy/build-storage-helper` on the guest to build its local `launchplane-storage:2` image. The build uses the guest’s installed OpenZFS package versions, installs Python 3 explicitly and exercises the interpreter before tagging the image. The source inventory before maintenance runs the clone module in that image. Create the host directory `/srv/launchplane/data` on a shared mount and set `LAUNCHPLANE_STORAGE_DATASET` in the paired control service's environment to the delegated parent dataset.

The control uses its existing Docker connection to start a network-isolated helper for each storage command. Its root filesystem is read-only. Only the storage helper receives the ZFS device; a shared bind mount publishes the resulting data mounts to the guest. Site containers receive only their named database or files volume. The helper image must already be installed when a lane moves.

## On the test bed

Run `uv run pytest -v tests/test_bed_copy.py tests/test_bed_storage.py` with the assigned bed’s `LAUNCHPLANE_URL`, `LAUNCHPLANE_CONTROL_SHELL`, `LAUNCHPLANE_SCRATCH_SHELL` and `LAUNCHPLANE_SCRATCH_ADDRESS`. On a fresh throwaway bed the watches use its existing TLS attachment and delegated dataset to install the addon beside the prototype. They open a loopback connection to the addon, create a short-lived scoped test key and remove it when finished. For an already configured addon proof, the existing Odoo URL, control container and bearer can be supplied instead.

The Odoo fixture runs CRM on the same pinned house runtime as the addon and creates an invented lead and attachment. The watches interrupt a real scratch helper immediately before its snapshot, interrupt the executor, lose a final inventory reply, and write to a standalone clone before switching the source lane. The release-pruning watch reads a row through the lane’s web address throughout the removal of a release ancestor and writes again afterward.

For the size watch, prepare an empty `step29-watch` fixture on the assigned bed. The input is the two-column size/count table used in the OPW-sized measurement above. The generator writes independent invented bytes. Preparation installs Odoo on the fixture, fills its data and leaves the original serving.

```sh
uv run python -m tests.test_bed_snapshot_release "$SIZE_COUNT_TABLE"
LAUNCHPLANE_SIZE_WATCH=1 uv run pytest -q -s tests/test_bed_snapshot_release.py
```

On a dedicated watch bed, the size test enables Traefik's JSON access log before queuing either release. First-time setup briefly replaces the test proxy, preserving the routes volume. It keeps the narrow log enabled for repeat runs. The access records keep timing, status, router, selected service, backend and request count.

The watch verifies the original through its site. It removes the test attachment from the request’s verified, mounted clone, checks recovery through the site, then measures a successful release. A pre-release access record must still be present when the timing is read back. The watch selects all records for this lane and generation, then compares the earliest response completions. Response completion is the proxy's UTC start time plus its duration in nanoseconds. Other visitors contribute even if the watch's own request is still in flight. [Traefik access-log fields](https://doc.traefik.io/traefik/v3.7/reference/install-configuration/observability/logs-and-accesslogs/#available-fields)
