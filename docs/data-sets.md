# A lane with a database

A product that says it has a database runs each lane against a data set: a PostgreSQL server on its own quiet network, with its data on a Docker volume. Outside production, a release that does not change the data's structure starts the new instance on the same data set. A product of [the Odoo kind](odoo.md#the-data-set) has a files volume in its data set too. An Odoo release that updates the data is made on [a copy taken inside the release](odoo.md#a-release-that-updates), and a lane's data is also [copied by a call of its own](copying.md).

## The product description

The registered Odoo product holds its description. Launchplane reads it when executing a request bound to that exact registration. A missing or invalid description stops the operation.

```json
{
  "health_path": "/health",
  "database": {"image": "postgres:18-alpine"},
  "background_service": {"command": ["python", "/app.py", "background-service"]}
}
```

| Field | Meaning |
| --- | --- |
| `health_path` | The path the check requests on the instance and through its routed address. Default `/`. |
| `database` | The lane runs against a data set whose server is this PostgreSQL image. Leave it out for a product with no data. |
| `database.testing` | For a website that isn't Odoo: the `clean` and `check` commands that let Testing use [a copy of its live data](#clean-a-copy-of-live-data). |
| `production_settings` | For a website that isn't Odoo: the environment variables its web part gets, each naming [its private file](../README.md#move-production-settings). |
| `production_destinations` | For a website that isn't Odoo: each private file that leads to an outside service, with [the check that confirms it](../README.md#move-production-settings). |
| `background_service` | The `command` that runs the product's background service, from the same build as its web part. For a website that isn't Odoo, its own `production_settings` name what this part gets. Leave it out for a product with none. [Testing and previews start it too](#work-that-must-run-only-on-the-live-site). |

The web part and the background service reach their database through libpq's own variables: `PGHOST=database`, `PGPORT=5432`, `PGDATABASE=app`, `PGUSER` and `PGPASSWORD`. The login is the instance's own: see [logins](#logins).

## A website that changes its own database

A website that isn't Odoo has to apply its own database changes when it starts. After its first production release, each new version starts on a copy of the live data. If it fails its check there, Launchplane discards the copy, then checks the old version on its unchanged data and opens it again. On Testing, a new version starts straight on Testing's own data, so a failed change can leave that data half changed.

The check gives the site 20 s to answer `health_path` steadily and serve its front page. A database change that keeps the site from answering for longer is refused.

Going back starts the earlier version on a copy of today's data. Launchplane refuses if `health_path` or the front page fails its check. It checks no other page. If both hide a database error, going back can succeed while other pages fail. Make `health_path` fail when the site can't read the tables it needs.

## Work that must run only on the live site

Every lane starts the background service, previews included. The command decides what to do there:

- Do work for real people, such as billing, only when `PLATFORM_INSTANCE` is `prod`. Anywhere else, stay running and do nothing. A website's Testing and previews have no way out to the internet either. A Prelaunch site is `prod` too.
- Save in the database when a scheduled job last ran, and read it at every start. A release, a rollback and a restart each start the command again, so counting from the start would run a job twice or late.
- Finish the current run on `SIGTERM`. After 30 seconds Docker ends it.

Only one runs at a time. It never runs on the copy a release checks. The new one starts after the public address answers from the new version.

It can't call the web part by a fixed name, because each release makes a new container. A website whose job is a web request can serve its own copy of the site inside the background service, on `127.0.0.1`.

## Clean a copy of live data

A website that isn't Odoo brings two commands in its own build. Without them, Testing never gets its live data, and a new version of a live site can't pass its check on fresh data. The site's page then says **Can't test the new version.**

```json
{
  "database": {
    "image": "postgres:18-alpine",
    "testing": {"clean": ["node", "clean-copy.js"], "check": ["node", "check-copy.js"]}
  }
}
```

- **`clean`** removes or replaces private details: people, sign-in sessions, keys, payment records and anything waiting to be sent.
- **`check`** is a separate program that looks for what is left, beyond the list `clean` works from. That includes any live outside service still switched on. It ends with 0 only when nothing is left. It prints each column that still holds something to its standard output, one `table.column` to a line, and puts no other column on a line of its own. A table outside `public` is `schema.table.column`. It changes nothing.

A Testing refresh, and the check of a new version on fresh data, take these steps on a private copy:

1. Run `clean`.
2. Run `check`. Then Launchplane scans every column that can hold text with Gitleaks, for keys and tokens the website's own check doesn't know about.
3. Start the site. It makes its own database changes, as on any lane.
4. Run `check` and the scan again, on the data people would open.

If anything is left, the copy never opens and Testing stays as it was. The request names the columns. Launchplane shows nothing else either program prints, because it could be someone's details.

Both commands run through the image's entrypoint, in the version Testing is about to run. They get the [database variables](#the-product-description) and `PLATFORM_INSTANCE=testing`, none of the site's private settings, and no way out to the internet. Each has 15 minutes.

- **They meet the live version's tables first.** If they need the new version's tables, make those changes at the start of `clean`.
- **`check` runs again before each later version opens on that copy.** By then testers have made accounts and signed in, so look for what came from the live site, not for every account or session. The scan reads everything, so a real-looking key a tester entered is refused too. If a version is refused, Testing keeps the version it has. The new version may already have changed Testing's database. A refresh starts from a clean copy and replaces what testers entered.

Previews of a website still start with an empty database.

## What is on the host

Everything is tied by labels and by networks, never by container names. A data set's name is 12 random hex digits, and an instance's container takes 12 more.

| Thing | Name when made | Labels |
| --- | --- | --- |
| Data set network | `launchplane-data-<data set>` | product, lane, `launchplane.data-set` |
| Database volume | `launchplane-data-<data set>-database` | the same |
| Files volume, for a product that keeps files | `launchplane-data-<data set>-files` | the same, `launchplane.part=files` |
| Database server | `<product>-<lane>-database-<data set>` | the same, `launchplane.part=database`, `launchplane.secret-variables` |
| Volume of [a copy](copying.md) | as the volume it is a copy of | the same as that volume, `launchplane.copy-of`, `launchplane.generation` |
| Web part of an instance | `<product>-<lane>-<12 hex>` | product, lane, build, `launchplane.part=web`, `launchplane.data-set`, `launchplane.secret-variables` |
| Background service of an instance | `<web part's container>-background-service` | the same with `launchplane.part=background-service`, and `launchplane.instance=<web part's container>` |

A thing is found again by its labels, under whatever name it then has. A database server renamed by hand is started under its new name.

The database answers at the address `database`, which exists only on its own data set's network. The web part is attached to the lanes network, where the proxy reaches it, and to its data set's network. The background service is attached only to its data set's network.

Every network an instance joins is quiet. A quiet network uses Docker's internal mode with the bridge option `com.docker.network.bridge.gateway_mode_ipv4=isolated`. Internal mode alone still reaches the Docker host. On that network an instance reaches only the containers beside it. The proxy is the one way in, through `launchplane-proxy-outside`. A separate helper handles approved outbound connections for [testing](../README.md#refresh-a-testing-lane) and [bots](../README.md#single-instance-testing-inputs).

## Logins

No password is kept with the data, and Launchplane keeps none. Each instance has a database login of its own, which Launchplane makes just before it makes the instance's web part and removes when the instance is retired.

**In the server.** The role `app` cannot log in and owns the database `app` and everything in it. An instance's login is `i_` and the 12 hex digits its container name ends with. It is a member of `app` and acts as `app`, so whatever one instance makes, the next can change. `postgres` has no password and is reached only from inside the database server's container; Launchplane does all its work there, with `psql`.

**The access rules** are these, and no others:

```
local all postgres trust
host all postgres all reject
host app +app all scram-sha-256
host all all all reject
```

So a password is asked for from every address, and only a login of an instance opens anything, and only the database `app`. The quiet network is the second lock.

**A new data set.** The server first starts with a random password that is thrown away, refusing every address. A set-up script Launchplane puts in the container makes `app`, gives it the database, takes the password off `postgres` and writes the rules.

**An instance.** Before each login is made Launchplane reads the rules back from the server. If they are not exactly the rules above, the call answers `503` saying what the server has, starts no instance on that data set and deletes nothing. Launchplane sends the server the scrambled form of the new password, never the password. The web part gets the password as `PGPASSWORD`. The background service is given the login its instance's web part holds, read from that container on the host.

**When it goes.** A move, a retire or the end of maintenance is not finished while a running database server of the lane is read to have a login that no container on the host holds. Before it answers, it reads the logins from the server and the containers from the host, and removes each such login: closed to new sessions, its sessions ended, anything it owns given to `app`, then dropped. The same is done before each new login is made. So a retired instance's login goes in the call that retired it, one left by a call that was killed goes in the next move, retire or end of maintenance, and one left by a start that failed goes before its move ends as `failed`, where the server's logins can be read then.

- A release that keeps the data set has two instances for a short time, each with its own login.
- A database server removed by hand is made again on the kept volume. Its logins are in the data, so the instance still logs in.
- A stopped server is the one exception: its logins are not read, and wait in the data until a move, a retire or the end of maintenance finds the server running.
- When a running server's logins cannot be read, they are not taken for none, and the lane's judgement has it as `could not be read` with the reason, whether or not a call is at work on the lane. No call fails for it. A move that has done everything else and serves from that server's data set stays `working`, with the same words in `error`, removes nothing it started, and is taken up again every 5 s until the logins are read. That is not counted as an attempt. Every other call ends without it: a retire, the end of maintenance, a cancel, a move that failed for another reason, and a move that serves from another data set. Its answer lists each such server in `logins_not_read`, and a move that failed says so in `error`. A server that does not accept connections is listed the same way, and so is one whose logins were read and where the lookup of which containers hold them then failed: no login is removed on a lookup that failed.
- A removal reads the server's logins and then their holders afresh, and removes only what that reading shows unheld. A removal the server itself refuses, such as a login that owns something that cannot be given to `app`, is not an unread list: the call ends as `failed` with the server's own error. Which logins went before it is in the request's [lines](requests.md#a-login-made-or-removed). It is not sent again in that ending. A move that had switched stays switched, and a cancel that had won stays won.
- A data set made before logins were per instance does not have these rules, so no instance is started on it. Nothing is converted: delete it by name.

Anyone who can run `docker inspect` on a web part or background service can read that instance's password. It opens nothing once the instance is retired.

## No secret leaves Launchplane

Every answer of the API, headers and body, and every line of Launchplane's own log has each secret replaced with `[a secret Launchplane gave this lane, removed]`. Only the secret is replaced; the explanation around it stays.

- Before every answer is made, Launchplane lists every marked container and describes it, and notes the secrets in its environment: every web part, background service and database server. So an answer that reads nothing else, such as a refusal of what was sent, is cleaned too, also just after Launchplane starts.
- A container's secrets are noted as it is described, and every container is described before anything else is made of the list. So an error about the read itself is cleaned of what every container that could be read holds.
- Launchplane also keeps, in memory only, every secret it has read or given out since it started. A log line is cleaned with those.
- When the secrets cannot be read, no answer is made and nothing is moved: the call answers `503` with the reason. The page itself still opens. A container Launchplane cannot make sense of does not stop this read; only Docker not answering does.
- A secret a product has changed before printing it, such as encoding it, is not recognised.

## A move with data

`POST /lanes/{product}/{lane}/move` works as in [the move](the-move.md), with these additions.

A move takes these steps, each only when needed, reading the host again before each one:

1. Make the data set: its network, its volume, its database server with its set-up. Start a stopped server. Wait up to 60 s for the server to accept connections.
2. Make a login and start the new instance with it, on the data set of the instance receiving visitors, or on the lane's only data set, or on a new one. [A copy](copying.md#standalone-copies) kept offline is never that data set. A copy that has a database server may be what a release switched to, so it counts: a lane with no instance receiving visitors and two such data sets answers `503` and starts on neither.
3. Check the new instance at the product's health path, then point the web address at it.
4. Stop the old instance's background service, start the new instance's, and watch it stay up 3 s.
5. Retire the old instance.
6. Remove every login no container holds.

Only one background service of a lane runs at a time. Between the old one and the new one none runs: measured at 0.50 and 0.55 s.

A move stops with `503`, saying what it found and what it had changed, when:

- a data set has two networks, two volumes or two database servers carrying its labels;
- a data set's network is not quiet;
- a database server does not have Launchplane's access rules;
- a database server is restarting or paused, is attached to any network but its data set's, or has anything mounted but its data set's volume, once, where PostgreSQL keeps its data;
- the lane has two or more data sets and no instance receiving visitors;
- the new instance, after its check, is attached to a network it must not be on, has unexpected mounts, or runs against another data set than the instance receiving visitors.

Launchplane compares mounts with the expected mounts for the product, including the [Odoo files volume](odoo.md#the-data-set) or [bot state volume](../README.md#single-instance-testing-inputs). Extra or missing mounts count as problems.

| `outcome` | Status | Meaning |
| --- | --- | --- |
| `background service failed` | 422 | The lane serves the build, and its background service did not start or stay up 3 s. `error` has why. On production see below. Elsewhere this is only for a move that switched nothing. The background service is left as it is, and asking again retires it and starts it again. |

If the background service fails after the switch on production, the request ends `failed` with this outcome. The site stays open on the new version, and a part that stopped is removed. Choose **Try again** on the site's page after repair, or release another version. On Testing or a preview the old instance stays. Read `error` for the reason and the cleaned log lines. A new move can deploy a corrected build on the serving data.

The other outcomes are those of [the move](the-move.md). `data_set` in the answer is the data set of the instance receiving visitors. After an interruption the request is taken up again, reads the host and goes on from what is there.

If a testing refresh cannot safely retire displaced data, the failed request names the data set. Check its users and holds before deleting it by name at the next lane retirement.

## Retiring a lane with data

When a pull request closes, retiring its preview also deletes the preview's data. If the pull request reopens after that, its preview starts from a new copy. Data that was set aside stays with its database stopped. Data that has a part twice, or that another product is known to own, stays as it is. Data nobody has a record of goes with its preview. What stays is listed in `kept_data_sets`.

A retire someone asks for removes the route, then the background services, then the instances, then the logins no container holds. It keeps the lane's data sets and lists them in `kept_data_sets`. To delete one, name it:

```
curl -X POST "$LAUNCHPLANE_URL"/lanes/<product>/<lane>/retire \
  -H "Authorization: Bearer $LAUNCHPLANE_TEST_BEARER" -H 'Content-Type: application/json' -d '{"delete_data_set": "<data set>"}'
```

The data set is deleted once the lane has no background service and no instance left: its database servers, then its volumes, then its networks. The answer's `outcome` is `deleted` and its `deleted_data_set` names it. A name that is not one of this lane's data sets deletes nothing, and the request ends `failed` naming it once the rest of the retire is done. The one exception is a name an earlier attempt of the same request sent the deletion for: that answers `deleted`. This is read from the request's own events, for the answer only.

A data set with two networks, two volumes or two database servers carrying its labels is never deleted: which of them is its data is not known. The rest of the retire is done, then the call answers `503` naming both and deletes nothing of the set. Remove by hand the one that is not its data, then ask again.

A data set that has [a copy](copying.md#standalone-copies) on the host is not deleted before the copy. The rest of the retire is done, then the call answers `503` naming the copy. Name the copy first.

## The judgement on a lane

One judgement is made of a lane from one reading of it, what the product's description says, and which call, if any, is at work on it. `/running` answers it for every lane in `lanes`, the page draws it, and a move, a retire and the maintenance calls choose their next step from the same one. So what the page shows as wrong is what stops a call, in the same words.

| Field | Meaning |
| --- | --- |
| `condition` | `good`, `entering maintenance`, `in maintenance`, `work under way`, `unfinished`, `wrong`, `could not be read` or `conflicting`. The worst that applies: conflicting, then wrong, then could not be read, then work under way, then unfinished. |
| `work` | What the [request](requests.md) being worked on the lane is doing: `moving`, `retiring`, `beginning maintenance`, `ending maintenance`, or `null`. It is read from the record with the host. When the record cannot be read it is `null`, `a_move_is_at_work` is `null` too, the lane has a finding saying so, and what would be under way or left unfinished is shown as `could not be read`. `a_move_is_at_work` is whether it is not `null`. |
| `findings` | Everything found, each with `subject` (a container, a data set or the web address), `kind`, `sentence` and `shown`. |
| `parts` | For each container of the lane, its standing: `good`, `wrong`, `on purpose` or `could not be read`. It is the worst of what was found about that container. With nothing found it is good, or on purpose when it is stopped in a lane in maintenance. |
| `in_maintenance` | The web address serves the back-soon page and the old site's writers have stopped. See [maintenance](maintenance.md). |
| `in_maintenance_since` | When the route was written. This is `null` until maintenance is confirmed. |
| `back_soon_since` | When the route was put on the back soon page, also while parts of the lane still run. |
| `problems`, `release_under_way`, `left_unfinished` | The sentences of the findings shown as `conflicting`, `wrong` or `could not be read`, as `under way`, and as `left unfinished`. |
| `unfit` | What is wrong with the instance receiving visitors, its data set, its background service or its route. A version is ready to release only when Testing has none. |

A finding is `shown` one of five ways:

| `shown` | When |
| --- | --- |
| `wrong` | Never acceptable, whatever a call is doing: a part attached or mounted where it must not be, a database server in maintenance that did not stop cleanly, the back soon page not running for a lane in maintenance. Or wrong with no call at work: a part that keeps restarting, a data set with a part twice or a network that is not quiet, a part not stopped in a lane in maintenance, a route the proxy reports as not enabled, a web address that does not answer with success. |
| `under way` | A call is at work on the lane, and the finding is one of those wrong only with no call at work, or one a call passes through. |
| `left unfinished` | No call is at work, and the finding is a state a call passes through: no instance receives visitors, a routes file the proxy has not loaded yet, an instance beside the active one, a stopped or missing part (but for the database server of a data set kept beside the one the lane serves from: with no instance on that data set, a server that stopped with exit code 0 is meant to be stopped, and is not a finding), a background service not yet up 3 s, a login no container holds, the proxy not running. Asking again finishes it. |
| `could not be read` | Something asked has no answer: Launchplane's record of requests, the product's description, a server's logins, a server not asked whether it accepts connections, a network a part is attached to that was not among the networks read. The sentence names what was asked. Never shown as under way. |
| `conflicting` | Something asked has more than one answer where it must have one: the proxy has loaded two routers for the lane's web address. The sentence names each. Never shown as under way: see [two routers](the-move.md#two-routers-for-one-web-address). |

Whether the web address answers is asked by the status call and by a move, and is a finding about the instance the web address is sent to. So a move to the build a lane already serves answers `503`, in the status call's words, while that web address does not answer with success. It starts no other instance for it. A retire and the maintenance calls do not ask.

While a call is ending maintenance the lane is judged as it must be once it is back: a part still stopped is under way, and a running one is good.

Every background service is judged for itself. Where a lane has more than the one it must have, each of them is wrong. One whose instance is not on the host is wrong, and one whose instance does not receive visitors says so.

After Launchplane is killed mid-release and starts again, its [request](requests.md) still stands as working, so the lane shows as work under way, and the worker takes the request up and finishes the release with nobody asking. A lane shows as left unfinished when a request failed halfway or was given up: then asking for the build of the instance beside the active one finishes the release, and asking for the active build removes what was left. A lane retired with its data set kept shows as left unfinished too.

A move and the end of maintenance answer for the instance they serve from and that instance's data set. A fault in another data set of the lane is in the judgement and on the page, and does not stop them.

See [the inventory response](what-is-running.md#the-answer) for how the API presents a lane.

A web part, a background service and a database server are each made with the restart policy `unless-stopped`: see [what stays stopped](maintenance.md#what-stays-stopped).

Each process of a database server has room for 8,192 open files, and PostgreSQL uses up to 4,096 of them. A server made before this rule gets it at the site's next release that copies the data: once the update is merged, Launchplane makes the server again on the same data, before it would have started the old one. A server stays as it is if its image, size or address differs from the product's settings, because a release must not change those unnoticed. It also stays if Docker refuses to remove it. No site is restarted for it.

## Known and not fixed

- **With a lane's route removed by hand**, no instance is the one the lane serves from. A background service is then shown as belonging to an instance that receives no visitors, and the judgement does not say whether it is of the right build or has stayed up.
- **Two running background services, a background service whose instance is gone, and one of another build** show as under way while a call is at work.
- **A release that finishes between two readings of the move flag** can show for one reading as left unfinished.
- **A database server keeps the password it was first started with in its environment.** The set-up takes it off `postgres`, so it opens nothing. If the set-up did not finish it is still the password of `postgres`, which the rules then left in place refuse from every address but the server's own container. Launchplane cleans it from its answers like any secret.
- **The scrambled form of a new password can be read in Docker's events on the container host,** because it is part of the command Launchplane runs in the database server. It does not open the database.
- **Access rules changed by hand on a running server, with the file then put back and the server not told to load it, pass the read-back,** because the read-back reads the file and not what the server has loaded.
- **A login no container holds can stay in a database whose logins could not be read when a call ended.** A failed move removes the login of the instance it started before it ends as `failed`, and every other call removes what it finds. Where the server did not tell its logins, the call ends all the same, says in its answer that they were not read, and the login goes in the next move, retire or end of maintenance that reads them. A move that serves from that data set and has otherwise succeeded waits instead, for as long as the read fails, and no newer request for the lane gets its turn. A cancel ends it where it has not switched. One that has switched stays `working` until the read answers.
- **A removal of a login is five statements and no transaction,** since ending the login's sessions cannot be part of one. A statement the server refuses part way leaves the login closed and not dropped: it can no longer log in, it is still on the server, and its line says `refused` with the server's words. The request ends `failed` and does not send the removal again. The next move, retire or end of maintenance reads the login as held by nobody and tries once more.
- **A removal whose answer was lost is never put down to the request,** also when the server did it. Its line stays `may have been sent, no answer`. A making whose answer was lost is not put down to the request either, with one exception: an instance stamped with the request's generation that carries the login's name, read by the next attempt. Where there is no such instance, the next attempt removes the login, and that removal is put down to the request.
- **A login's line can read `may have been sent, no answer` where nothing was sent.** Launchplane looks the server's container up in Docker after the line is written. When that lookup fails, no statement has gone, and the line says the same as for a statement that got no answer.
- **A login that is gone by the time the server is asked has no line.** The step names the server, and the logins are chosen by the reading made just before the statements go. Between that reading and the one that planned the step nothing but another Launchplane or a person removes a login.
- **A refused login's line carries what `psql` printed, unfiltered,** as the request's error does. For these statements PostgreSQL names the login and the reason. An error that quoted its statement would put the statement in the line, and for a making that includes the scrambled form of the password, which is not among the secrets Launchplane cleans from what it writes. PostgreSQL quotes a statement only for an error it can point to a place in, and none of these statements has produced one.
- **The sentence after why a request failed calls logins `commands for the lane's parts`.**
- **A password handed to the product as a file, a login that expires, and an encrypted connection to the database are not built.**
- **Where a call decides from what it has itself done, because the host cannot show it:** which instance it started, whether a check passed, whether a check or a watch on a background service refused, and whether it has already started a part that reads stopped again. A second call cannot know these, so it checks again and starts again.
- **A container made before the background service was named, marked `launchplane.part=job`, makes the host unreadable.** No version has been released, so nothing is converted: the test bed's lanes are made again.
- **Rules no test catches:** reading the host again when Docker refuses a question about a container it has just listed, leaving out a superuser when the logins are listed, and finishing a delete whose parts have already gone. Comes back when one of them breaks without a test noticing.

## On the test bed

`tests/test_bed_data_set.py` builds the pretend product in `tests/pretend_product` on the scratch container as `launchplane-test-ledger:a` and `:b`: a small Python web app with PostgreSQL whose background service writes a beat to the database every 0.2 s and calls a listener every second.

```
uv run pytest tests/test_bed_data_set.py -v
```

The tests use the product `test-bed-ledger`, lanes `testing` and `other`, and remove what they made, data sets included. The pretend product is built on `python:3.15-slim` with Debian's `libpq5`; on `python:3.15-alpine` psycopg could not find libpq.

## Measured

On the test bed, Docker 29.9.3 on the scratch container, November 15:

- Docker accepts the isolated gateway mode. `launchplane-lanes` and each data set network read back as internal with no gateway address.
- From an instance, TCP to 1.1.1.1:80, to the control container's port 8700, to the scratch container's Docker port 2376 and to a listener's published port all failed. From a plain container on Docker's default bridge all four succeeded. The background service's calls reached the listener only after `docker network connect bridge` gave the background service a way out.
- From an instance, `database:5432` answered; another data set's database was refused by its address and not found by its name.
- Bringing a lane up with a fresh data set: 12.1 to 12.6 s. Asking again: 0.12 to 0.15 s.
- A release that keeps the data set: 10.4 to 10.8 s, with no request failing.
- Retiring the lane: 0.97 to 1.43 s. Deleting its data set: 0.38 s.
- Launchplane killed at four points of a bring-up and four of a release, then asked again: each reached one instance of the build with its background service running on the one data set, rows kept, and no two background services running at once.
- `/running` with one plain lane on the host: 0.06 to 0.07 s. With a database lane too: 0.12 to 0.13 s. With the scratch container unreachable, a call answers `503` after 5 s.
- With a login per instance, November 16, one run each, before logins were read on every reading of the host: a lane brought up with a fresh data set 13.3 s, on a kept data set 10.3 s, asking again 0.11 s, a release that keeps the data set 11.3 s, retiring the lane 1.05 s, deleting its data set 0.39 s, and `/running` with a database lane 0.14 to 0.15 s.
- `/running` with one database lane, its logins read each time: 0.18 s.
- Making a login takes 44 to 50 ms and removing one 39 to 45 ms. A stored password looks like `SCRAM-SHA-256$4096:<salt>$<StoredKey>:<ServerKey>`.
- From a container on the data set's network: the instance's login with no password was answered `no password supplied`, with a wrong password `password authentication failed`, and `postgres`, the instance's login on the `postgres` database, and a retired instance's login and password `pg_hba.conf rejects connection`. From a container outside that network the right login and password timed out.
- Two instances at once each altered a table the other had made and wrote to it together. Every table, sequence and index, and the database, belonged to `app`.
- Neither the instance's password nor the one the server was first started with was in any file of the data set's volume.
- A background service that printed its password and exited under a switched release ended its request `failed` with that line cleaned in `error`, and a build whose health answer carried its password was answered `check failed` with it cleaned. No password appeared in any answer or in `journalctl --unit launchplane`.
