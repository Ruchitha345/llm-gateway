# Deploying Tomato AI Platform on a fresh VM

These steps assume Ubuntu 22.04 or 24.04, a VM with 2 vCPU and 4 GB RAM, and a domain you control. The
platform runs as Docker Compose services behind Caddy, which issues the HTTPS certificate.

Work through the steps in order. Each step says how to check it worked.

## 0. Before you start

- Open inbound ports **80** and **443** on the VM's firewall (Caddy needs 80 for certificate issuance).
- Create a DNS **A record** for your domain (for example `gateway.example.com`) pointing at the VM's public IP.
  Wait until `dig +short gateway.example.com` returns that IP.
- Have your provider base URLs, model names and API keys ready. Keys are only ever written to `.env` on the VM.

## 1. Install Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
newgrp docker            # or log out and back in
docker compose version   # expect: Docker Compose version v2.x
```

## 2. Clone the repository

```bash
git clone https://github.com/<your-user>/tomato-ai-platform.git
cd tomato-ai-platform
```

## 3. Create `.env`

```bash
cp .env.example .env
```

Edit `.env` and set at least these values:

| Variable | What to put there |
|---|---|
| `TOMATO_DOMAIN` | your domain, for example `gateway.example.com` |
| `POSTGRES_PASSWORD` | a long random value (`openssl rand -hex 24`) |
| `DATABASE_URL` | the same password in the URL: `postgresql://tomato:<that password>@postgres:5432/tomato` |
| `EVAL_HOOKS` | **`1`, required.** The grader's tests use `/api/eval/team`, `/api/eval/providers` and the chaos header, and these only exist when this is `1`. |
| `ADMIN_TOKEN` | a long random value (`openssl rand -hex 32`). The admin console and `/api/admin/*` need it. |
| `PROVIDERS` | `alpha,beta` (or your own names; they are what `X-Tomato-Chaos` accepts) |
| `ALPHA_*`, `BETA_*` | base URL, model, API key, and INR prices per million tokens for each provider |

Leave `EVAL_API_KEY` empty for now. Step 6 fills it in.

Check that `.env` is not tracked by git: `git check-ignore .env` should print `.env`.

## 4. Build and start

```bash
docker compose up -d --build
docker compose ps
```

Expect `postgres`, `redis`, `gateway`, `trace-worker` and `caddy` to show `running` (postgres and redis
should show `healthy`). The first build takes a few minutes. It pulls `python:3.12-slim`, `pgvector/pgvector:pg16`,
`redis:7-alpine` and `caddy:2`.

Check it:

```bash
curl -s https://<your-domain>/health      # {"status":"ok"}
curl -s https://<your-domain>/ready       # JSON with `"ready": true` and a `checks` object
```

If `/ready` reports a store as down, read `docker compose logs postgres redis`. If Caddy cannot get a
certificate, check that DNS points at the VM and that port 80 is open.

## 5. Run the contract smoke test

```bash
bash tests/smoke.sh https://<your-domain>
```

Expect `smoke ok: 11 checks passed`. The script needs `EVAL_HOOKS=1` on the server, so a failure at the
`/api/eval/team` step means that flag is not set.

## 6. Start the eval worker (after creating its key)

The eval worker sends evaluation runs through the gateway with a team key of its own. Create the key, then start the worker:

```bash
curl -s -X POST https://<your-domain>/api/eval/team \
  -H 'content-type: application/json' -d '{"rpm":100000}'
```

Copy the `api_key` from the response into `EVAL_API_KEY=` in `.env`, then:

```bash
docker compose --profile evals up -d eval-worker
docker compose logs --tail=20 eval-worker    # expect: eval worker waiting for jobs
```

## 7. Run the reference refund agent

The agent is a script in `scripts/`. The gateway image does not contain `scripts/`, so mount it in:

```bash
docker compose run --rm \
  -e TOMATO_API_KEY=<a team key from step 6 or a new one from /api/eval/team> \
  -v "$PWD/scripts:/srv/scripts:ro" \
  gateway python /srv/scripts/run_refund_agent.py https://<your-domain>
```

Expect three scenarios: ORD-201 refunded, ORD-202 escalated, ORD-203 refused. Each prints a session id.
Those session ids appear in the traces table and in the admin console.

## 8. Open the admin console

Open `https://<your-domain>/`, type the `ADMIN_TOKEN` from `.env` into the **Admin token** box at the top, and
press **Unlock**. The token is kept in this browser tab's session storage only.

## 9. Load test (optional, separate test host only)

`scripts/loadtest.py` measures the gateway against a mock provider. Do not run it on the production VM and do
not point production `.env` at the mock. Use a second VM with its own `.env` whose provider base URLs point at
the bundled mock:

```bash
docker compose --profile demo up -d mock-provider       # listens on port 8081 inside compose
python scripts/loadtest.py --gateway https://<test-domain> --provider http://<mock-host>:8081 \
  --eval-team-url https://<test-domain>/api/eval/team --concurrency 50 --waves 4 --out loadtest.json
```

The script exits with status 1 if the 50 ms target is missed or any request fails, so a failing run is visible.

## 10. Day-two operations

| Task | Command |
|---|---|
| Follow gateway logs | `docker compose logs -f gateway` |
| Recent trace-worker logs | `docker compose logs --tail=100 trace-worker` |
| Restart the gateway | `docker compose restart gateway` |
| Update to a new commit | `git pull && docker compose up -d --build` |
| Stop everything (keeps data) | `docker compose down` |
| Back up the database | `docker compose exec -T postgres pg_dump -U tomato tomato > backup-$(date +%F).sql` |

Rotate `ADMIN_TOKEN` by changing it in `.env` and running `docker compose up -d gateway`.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `/ready` returns 503 | Postgres or Redis is down. `docker compose ps` and their logs. |
| Requests return `503 all_providers_unavailable` | Every provider failed or its breaker is open. Check the provider keys and base URLs in `.env`, then `docker compose logs gateway`. |
| `/api/admin/*` returns `503 admin_disabled` | `ADMIN_TOKEN` is not set in `.env`. |
| `/api/admin/*` returns `401` | Wrong token. Use the value in `.env`, sent as `x-admin-token`. |
| `/api/eval/team` returns `404` | `EVAL_HOOKS` is not `1`. Set it and run `docker compose up -d gateway`. |
| Eval runs stay `queued` | The eval worker is not running, or `EVAL_API_KEY` is wrong. |
| HTTPS certificate fails | DNS does not point at the VM yet, or port 80 is blocked. `docker compose logs caddy`. |

## Security notes

- `.env` holds keys and tokens. It is in `.gitignore`. Never commit it.
- Only the SHA-256 hash of each team key is stored. The plaintext is shown once, at creation.
- The admin API and the eval hooks are separate: admin needs `ADMIN_TOKEN`, and the eval hooks need `EVAL_HOOKS=1`.
- Postgres and Redis are not published to the host. Only Caddy's ports 80 and 443 are public.
