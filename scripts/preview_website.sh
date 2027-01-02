#!/usr/bin/env bash
# Run from Website Preview on a fresh Linux runner. Never source files from source/.
set -euo pipefail

cleanup() {
  if [[ -n ${tunnel_pid:-} ]]; then kill "$tunnel_pid" 2>/dev/null || true; fi
  docker rm -f website-preview >/dev/null
  docker network rm website-preview >/dev/null
}

current_head() {
  gh api "repos/$GITHUB_REPOSITORY/pulls/$PR" --jq 'select(.state == "open") | .head.sha'
}

# The advertised URL can fail while the tunnel process and origin stay healthy.
check_public_url() {
  local attempt code
  for attempt in 1 2 3 4 5 6; do
    code=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$url/") || code=000
    if [[ "$code" == 200 ]]; then return 0; fi
    if ((attempt < 6)); then sleep 5; fi
  done
  return 1
}

# Bind the checkout root, never a subdirectory that PR code could replace
# with a symlink. Only the runner can connect to this isolated network.
docker network create --internal website-preview
trap cleanup EXIT
docker run -d --name website-preview --network website-preview \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --memory 2g --cpus 2 --pids-limit 256 --log-opt max-size=10m --log-opt max-file=2 \
  --user "$(id -u):$(id -g)" --mount "type=bind,src=$RUNNER_TEMP/build,dst=/work,readonly" \
  -w /work/frontend/.next/standalone -e HOSTNAME=0.0.0.0 -e PORT=3000 "$IMAGE" node server.js
ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' website-preview)
origin="http://$ip:3000"
curl -fsS --retry 5 --retry-connrefused --max-time 10 "$origin/" -o /dev/null

head_sha=$(current_head)
[[ "$head_sha" == "$SHA" ]] || exit 0
log="$RUNNER_TEMP/tunnel.log"
env -u GH_TOKEN "$RUNNER_TEMP/cloudflared" tunnel --no-autoupdate --url "$origin" >"$log" 2>&1 &
tunnel_pid=$!
for ((i = 0; i < 60; i++)); do
  kill -0 "$tunnel_pid"
  if url=$(grep -Eom1 'https://[a-z0-9-]+\.trycloudflare\.com' "$log"); then break; fi
  sleep 1
done
[[ -n "$url" ]] || {
  echo 'No preview URL received' >&2
  exit 1
}

# Do not follow redirects or print responses controlled by the PR.
for path in / /en/docs /zh/docs /blog; do
  code=$(curl -fsS --retry 5 --retry-all-errors --max-time 10 -o /dev/null -w '%{http_code}' "$url$path")
  [[ "$code" == 200 ]] || {
    echo "Preview $path returned $code" >&2
    exit 1
  }
done

head_sha=$(current_head)
[[ "$head_sha" == "$SHA" ]] || exit 0
gh api "repos/$GITHUB_REPOSITORY/statuses/$SHA" --silent \
  -f context="Website Preview #$PR" -f state=success -f target_url="$url" \
  -f description="Live for up to 30 minutes at ${SHA:0:12}. Untrusted PR content."

deadline=$((SECONDS + 1800))
while ((SECONDS < deadline)); do
  sleep 30
  head_sha=$(current_head)
  [[ "$head_sha" == "$SHA" ]] || break
  kill -0 "$tunnel_pid"
  curl -fsS --max-time 10 "$origin/" -o /dev/null
  if ! check_public_url; then
    echo "Preview URL stopped returning HTTP 200; retiring link" >&2
    exit 1
  fi
done
