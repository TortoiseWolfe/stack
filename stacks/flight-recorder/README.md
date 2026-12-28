# Flight recorder

Docker on a busy server remembers about half a minute of events. This writes every one down as it happens, keeps a copy on a second server, and raises three alerts from there.

Two stacks:

| Stack | Server | Does |
|---|---|---|
| `flight-recorder` | the one being watched | writes container and service events, plus disk and memory once a minute |
| `flight-recorder-watch` | a different one | copies those lines every 15 seconds and reports to three Uptime Kuma push checks |

## Deploy

1. Watched server: deploy `flight-recorder/docker-compose.yml` with the values in `.env.example`.
2. Uptime Kuma on the other server: add three push checks (readings, restarts, disk).
3. Other server: deploy `../flight-recorder-watch/docker-compose.yml` with the values in its `.env.example`.

## Read it

The lines are in the `flightrec_data` volume (and the copy in `flightrec_copy`), one JSON object per line, one or more files per day:

    docker run --rm -v <stack>_flightrec_copy:/data:ro python:3.13-alpine sh -c 'cat /data/lines/*.jsonl'

## What it cannot tell you

- Which person did something. Docker events carry no user.
- Anything a server printed in its last 15 seconds before it died may not have reached the copy.
- While the recorder itself is down, events older than Docker's half minute are lost. It records the gap and which containers stopped during it.

## Log lines and secrets

Only the stacks named in `TAIL_STACKS` have their failing containers' last 40 lines kept. Labelled and long secrets are scrubbed before writing; a short unlabelled one is not. The Docker proxy still allows the recorder to read any container's log, so treat this stack as able to.

## Tests

    docker run --rm -v "$PWD":/app:ro -w /app -e PYTHONDONTWRITEBYTECODE=1 python:3.13-alpine python3 -m unittest -v test_flightrec
