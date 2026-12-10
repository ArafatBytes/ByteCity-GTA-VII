# Hosting: Contabo VPS

Live at **https://bytecitygtavii.duckdns.org** (`/health`, `POST /decide`).

The VPS hosts several other projects behind one Caddy installed on the host (systemd, ports 80/443).
This project fits that layout and touches nothing else:

| Piece | Where | Notes |
|---|---|---|
| API container `bytecity-api-1` | Compose project `bytecity`, `/opt/bytecity/compose.yaml` (copy of `deploy/compose.yaml`) | published on `127.0.0.1:8020` only; 1 GB memory, 2 CPU, logs capped at 3×10 MB |
| Journal | Docker volume `bytecity_journal` | survives deploys and restarts; replayed on start |
| Runtime settings | `/opt/bytecity/.env` (root only) | `OPENROUTER_API_KEYS=` etc.; `DOMAIN` is not used here |
| HTTPS | one block in `/etc/caddy/Caddyfile` | Let's Encrypt via the host Caddy; backup at `Caddyfile.bak-before-bytecity` |
| Deploy script | `/opt/bytecity/deploy.sh` (copy of `deploy/deploy.sh`) | history in `/opt/bytecity/deploys.log` |

The repo's top-level `docker-compose.yml` and `Caddyfile` (with their own Caddy on 80/443) are for a
machine of its own or local runs. Do not use them on this VPS: their Caddy would collide with the host Caddy.

## Deploying an update

There is no automatic deploy. To put the committed `HEAD` live, from the repo root (Git Bash):

```bash
python -m pytest -q tests/test_facts.py tests/test_session.py   # optional, 49 unit tests
git archive --format=tar.gz HEAD Dockerfile .dockerignore requirements.txt app \
  | ssh -i ~/.ssh/bytecity_deploy -o IdentitiesOnly=yes root@bytecitygtavii.duckdns.org "deploy $(git rev-parse HEAD)"
```

Only committed code is sent: `git archive` of `Dockerfile`, `.dockerignore`, `requirements.txt` and `app/`. On
the server, `deploy.sh` checks the archive, builds `bytecity-api:<sha>`, retags it `:live`, recreates the
container and waits up to 90 s for `/health`. If the new version is unhealthy it puts the previous image back
and exits non-zero. It keeps the three newest commit images and never prunes anything global. The container
restarts for a few seconds; the journal is replayed, so no state is lost.

### The deploy key

`~/.ssh/bytecity_deploy` is in `/root/.ssh/authorized_keys` as
`restrict,command="/opt/bytecity/deploy.sh" ssh-ed25519 … bytecity-ci-deploy`: it can run `deploy <sha>` and
nothing else (no shell, no forwarding). To rotate it: make a new key pair and replace that line (same options).

### What a deploy does not change

A deploy ships only the build context, so the key cannot change ports, mounts or limits. Changes to
`deploy/compose.yaml` or `deploy/deploy.sh` are installed by hand, as root:

```bash
scp deploy/compose.yaml deploy/deploy.sh root@<vps>:/opt/bytecity/
ssh root@<vps> 'cd /opt/bytecity && docker compose -p bytecity up -d'   # only if compose.yaml changed
```

## Day-to-day

```bash
ssh root@<vps>
cd /opt/bytecity
docker compose -p bytecity ps
docker compose -p bytecity logs -f --tail 100 api
cat deploys.log
```

Roll back by hand to an earlier image still on the box:

```bash
docker images bytecity-api                       # newest three commits are kept
docker tag bytecity-api:<sha> bytecity-api:live
docker compose -p bytecity up -d --force-recreate api
```

## Removing the project from the VPS

1. Delete the `bytecitygtavii.duckdns.org` block from `/etc/caddy/Caddyfile`, then
   `caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy`.
2. `cd /opt/bytecity && docker compose -p bytecity down` (add `-v` to delete the journal too).
3. `docker rmi $(docker images bytecity-api -q)`; remove the `bytecity-ci-deploy` line from
   `/root/.ssh/authorized_keys`; `rm -r /opt/bytecity`.
