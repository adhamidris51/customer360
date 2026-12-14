# Customer360

Customer360 is a Python service that connects a DingTalk bot to a MySQL database. Users can look up records, inspect call transcripts, and work with files in a dedicated workspace. The API checks access before returning data.

## Components

| Process | Role |
| --- | --- |
| `customer360-api` | Imports records, serves queries, and manages access. |
| `customer360-worker` | Receives DingTalk messages, runs Codex sessions, and handles attachments. |
| `customer360-tasks` | Runs scheduled jobs independently of chat. Optional for a chat-only deployment. |

## Build

The [Dockerfile](Dockerfile) provides separate API and worker images. The worker image also includes the task runner and Codex CLI.

```sh
docker build --target api -t customer360-api .
docker build --target worker -t customer360-worker .
```

For local development on Linux, use Python 3.11 to match the container builds. The worker requirements include the API dependencies and build tools.

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements/worker.txt
python -m pip install --no-build-isolation --no-deps '.[worker]'
python -m pip check
customer360-api --help
customer360-worker --help
python -m unittest discover -s tests -v
```

## Configuration

Create a MySQL 8 database reachable from the containers. Keep credentials outside the repository. The examples below use two private environment files under `$HOME/.config/customer360/`.

**API · `api.env`**

| Variable | Value |
| --- | --- |
| `CUSTOMER360_DATABASE_URL` | MySQL connection URL with credentials supplied by your secret manager. Use the `mysql://` scheme and include the database name. |
| `CUSTOMER360_API_SERVICE_TOKEN` | Random service secret of at least 32 characters |

**Worker · `worker.env`**

| Variable | Value |
| --- | --- |
| `CUSTOMER360_INTELLIGENCE_API_URL` | `http://customer360-api:8080` on the Docker network below |
| `CUSTOMER360_INTELLIGENCE_SERVICE_TOKEN` | Same secret as `CUSTOMER360_API_SERVICE_TOKEN` |
| `CUSTOMER360_WORKER_DATABASE_URL` | MySQL URL for session and delivery state. The worker creates its tables on startup. |
| `CUSTOMER360_WORKER_STATE_SCOPE` | Stable identifier for this deployment, between 1 and 128 characters |
| `CUSTOMER360_DINGTALK_APP_KEY`, `CUSTOMER360_DINGTALK_APP_SECRET` | Credentials for the DingTalk Stream app |
| `CUSTOMER360_DINGTALK_CORP_ID` | DingTalk organization ID |
| `CUSTOMER360_CARD_TEMPLATE_ID` | Published response card template ID |
| `CUSTOMER360_ACCESS_URL` | User-facing URL of the access page, including `/access` |

## Run with Docker

Create the network once. Apply the migrations before starting the API.

```sh
docker network create customer360
docker run --rm --network customer360 --env-file "$HOME/.config/customer360/api.env" customer360-api customer360-api migrate
docker run -d --name customer360-api --network customer360 \
  --env-file "$HOME/.config/customer360/api.env" \
  -v customer360-evidence:/var/lib/customer360-evidence \
  -p 127.0.0.1:8080:8080 customer360-api
```

Once the API is ready, `curl -fsS http://127.0.0.1:8080/health` should return `{"status":"ok","database":"ready"}`. The host port is bound to loopback. Provide an HTTPS route to the access page if users need to reach it remotely.

Configure Codex authentication in the worker's persistent volume at `/var/lib/customer360-agent/codex` before starting chat. The health command checks local settings and the Codex executable. A live chat also requires valid credentials and a reachable API.

```sh
docker run --rm --network customer360 --env-file "$HOME/.config/customer360/worker.env" \
  -v customer360-agent:/var/lib/customer360-agent customer360-worker customer360-worker health
docker run -d --name customer360-worker --network customer360 \
  --env-file "$HOME/.config/customer360/worker.env" \
  -v customer360-agent:/var/lib/customer360-agent customer360-worker
```

## Storage and privacy

Use a dedicated database and Docker volumes for each deployment. Keep the API on a private network. Restrict access to the worker volume because it holds authentication state, attachments, and exported records. Set a retention period for these files and backups before importing real data. Use synthetic records for demos.

## Import data

Run `customer360-api import <file.json>` in a configured API environment. The importer accepts a JSON object with at least one nonempty array of `records`, `calls`, or `events`. See the [input models](customer360/intelligence_service/ingest.py) for field types and validation rules.
