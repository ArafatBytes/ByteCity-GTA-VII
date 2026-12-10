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

## CI/CD

`.github/workflows/deploy.yml`:

- **Push to `main`** (a merged pull request is a push): unit tests, then deploy.
- **Pull request into `main`**: unit tests only.
- **Actions → Test and deploy → Run workflow** on `main`: redeploy by hand.

The deploy job sends `git archive` of `Dockerfile`, `.dockerignore`, `requirements.txt` and `app/` over SSH. On
the server, `deploy.sh` checks the archive, builds `bytecity-api:<sha>`, retags it `:live`, recreates the
container and waits up to 90 s for `/health`. If the new version is unhealthy it puts the previous image back
and the job fails. It keeps the three newest commit images and never prunes anything global.

### The deploy key

The CI key is in `/root/.ssh/authorized_keys` as
`restrict,command="/opt/bytecity/deploy.sh" ssh-ed25519 … bytecity-ci-deploy`: it can run `deploy <sha>` and
nothing else (no shell, no forwarding). The private half is the repository secret **`DEPLOY_SSH_KEY`**
(Settings → Secrets and variables → Actions). The workflow pins the server's SSH host key.

To rotate it: make a new key pair, replace the `bytecity-ci-deploy` line on the server (same options), update
the secret.

### What CI does not change

CI ships only the build context, so a leaked key cannot change ports, mounts or limits. Changes to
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
