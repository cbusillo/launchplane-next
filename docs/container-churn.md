# A run that only starts and stops containers

`scripts/container-churn.py` makes and removes short-lived containers on one server and does nothing else. Use it to learn whether that alone stops a server. It can stop the server it runs on, so its operator picks the server and the moment.

Start it on a Mac, from this checkout:

```sh
uv run scripts/container-churn.py start root@SERVER ~/churn.log
```

It ends after ten minutes. `--minutes` changes that. Ctrl-C ends it at once. So does this, from any Mac:

```sh
uv run scripts/container-churn.py stop root@SERVER
```

`stop` also clears what a run left when it was cut off. So does the next start, which ends a run that is still going. Everything a run makes carries the label `launchplane-container-churn`, and nothing without that label is removed.

The server needs the image `busybox:1.37`. If it isn't there, run `docker pull busybox:1.37` on the server first. The run neither pulls nor removes it. Its networks use addresses from `198.18.0.0/15`, so they take none of the private networks Docker has left for real work. Don't run it on a server that uses those addresses for something else.

The Mac needs a key for the server's ssh, and that user must be able to reach Docker. For Docker on the Mac itself, give its address in place of `root@SERVER`, for example `unix:///var/run/docker.sock`.

## Read the lines

Each line is written to the file on the Mac before its step. A container that is finished says `done`. If the server stops, the last line of each other container names the step that never finished. When Docker doesn't answer for 30 seconds, the run tries once to clean up and ends.

## Raise the pace

The run starts 53 containers a minute, as a real refresh did. Run it again with a higher `--per-minute`, for example 80, then 106. Its last line says what pace it reached. At most 8 containers overlap, and time lost is not made up, so a server that can't keep up gets fewer.

| A minute | The refresh of December 31, 2026, 10:47 PM ET | This run |
| --- | --- | --- |
| Containers made | 53 (61 in the last 69 s) | 53 |
| Containers joining a network | about 8 (4 in the last 29 s) | 53 |
| Networks made | 1, up to where the log stops | 53, and one that marks the run |

The refresh is counted from the server's kernel log, up to where it stops. Most of its containers only handle files and join no network. So at the same pace this run is much harder on networks than a refresh, and it leaves out the refresh's databases, files and load. A server that survives it has not been cleared of those.
