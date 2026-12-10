#!/usr/bin/env bash
# Server-side deploy for ByteCity, installed at /opt/bytecity/deploy.sh.
#
# It is the forced command of the deploy key in /root/.ssh/authorized_keys, so that key can run this
# script and nothing else. The deployer sends:   git archive (gzip) of the build context  |  ssh ... "deploy <sha>"
# (exact command in deploy/README.md).
#
# Steps: check the archive, build bytecity-api:<sha>, retag it as :live, recreate the api container,
# wait for /health, and put the previous image back if the new one does not come up healthy.
# Only this project's container, image tags and files are touched.
set -euo pipefail
umask 027

ROOT=/opt/bytecity
IMAGE=bytecity-api
COMPOSE=(docker compose -f "$ROOT/compose.yaml" -p bytecity)
HEALTH_URL=http://127.0.0.1:8020/health
HEALTH_WAIT_S=90          # startup replays the journal before uvicorn accepts connections
MAX_ARCHIVE_BYTES=$((50 * 1024 * 1024))
KEEP_IMAGES=3

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# ---- the only command the key may run: "deploy <40-hex commit sha>" ----
read -r verb sha extra <<<"${SSH_ORIGINAL_COMMAND:-}" || true
if [[ "${verb:-}" != deploy || ! "${sha:-}" =~ ^[0-9a-f]{40}$ || -n "${extra:-}" ]]; then
  echo "usage: deploy <commit-sha>" >&2
  exit 2
fi

exec 9>"$ROOT/.deploy.lock"
flock -w 600 9 || die "another deploy is still running"

work=$(mktemp -d "$ROOT/.incoming.XXXXXX")
trap 'rm -rf "$work"' EXIT
pkg="$work/context.tar.gz"
src="$work/src"
mkdir "$src"

# ---- receive and check the build context ----
head -c "$((MAX_ARCHIVE_BYTES + 1))" >"$pkg"
[[ $(stat -c %s "$pkg") -le $MAX_ARCHIVE_BYTES ]] || die "archive larger than $MAX_ARCHIVE_BYTES bytes"
listing=$(tar -tzf "$pkg") || die "archive is not a readable tar.gz"
types=$(tar -tvzf "$pkg" | cut -c1)
if grep -qv '^[-d]$' <<<"$types"; then die "archive may hold only regular files and directories"; fi
if grep -qE '(^|/)\.\.(/|$)' <<<"$listing"; then die "archive paths may not contain '..'"; fi
if grep -qvE '^(Dockerfile|\.dockerignore|requirements\.txt|app/.*)$' <<<"$listing"; then
  die "archive holds files outside the build context (Dockerfile, .dockerignore, requirements.txt, app/)"
fi
tar -xzf "$pkg" -C "$src" --no-same-owner --no-same-permissions
[[ -f "$src/Dockerfile" && -d "$src/app" ]] || die "archive lacks Dockerfile or app/"

# ---- build, then swap ----
log "building $IMAGE:$sha"
docker build --pull -t "$IMAGE:$sha" --label "org.opencontainers.image.revision=$sha" "$src"

prev=$(docker image inspect -f '{{.Id}}' "$IMAGE:live" 2>/dev/null || true)
docker tag "$IMAGE:$sha" "$IMAGE:live"
log "starting $sha"
"${COMPOSE[@]}" up -d --force-recreate --no-build api

healthy() {
  local i
  for ((i = 0; i < HEALTH_WAIT_S; i++)); do
    curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

if ! healthy; then
  log "new version did not pass $HEALTH_URL within ${HEALTH_WAIT_S}s; last log lines:"
  "${COMPOSE[@]}" logs --no-color --tail 60 api || true
  if [[ -n "$prev" ]]; then
    log "rolling back to the previous image"
    docker tag "$prev" "$IMAGE:live"
    "${COMPOSE[@]}" up -d --force-recreate --no-build api
    healthy && log "rollback healthy" || log "rollback ALSO unhealthy, check by hand"
  fi
  printf '%s %s FAILED\n' "$(date -u +%FT%TZ)" "$sha" >>"$ROOT/deploys.log"
  exit 1
fi

printf '%s %s ok\n' "$(date -u +%FT%TZ)" "$sha" >>"$ROOT/deploys.log"
log "deployed $sha, healthy"

# ---- keep the newest few commit images of this project only (never a global prune) ----
docker images "$IMAGE" --format '{{.Tag}}' | grep -E '^[0-9a-f]{40}$' | tail -n "+$((KEEP_IMAGES + 1))" |
  while read -r old; do docker rmi "$IMAGE:$old" >/dev/null 2>&1 || true; done
