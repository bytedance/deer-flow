#!/usr/bin/env bash
# No published ports, inherited API credentials, or host database access.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if [[ "$#" != 1 || ! -f "$1" || "$1" != *.whl ]]; then
    echo "Usage: $0 /path/to/deerflow_extension_knowledge_suite-*.whl" >&2
    exit 2
fi
wheel="$(realpath -- "$1")"
id="deerflow-knowledge-suite-test-$$-$RANDOM"
image="${KNOWLEDGE_SUITE_TEST_IMAGE:?Set KNOWLEDGE_SUITE_TEST_IMAGE to a compatible local DeerFlow test image}"
cleanup() {
    docker rm -f -v "$id" >/dev/null 2>&1 || true
    docker network rm "$id" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create --internal "$id" >/dev/null
pg_args=(
    --pull=never -d --name "$id" --network "$id"
    -e POSTGRES_USER=rk_test -e POSTGRES_PASSWORD=rk_test_only -e POSTGRES_DB=rk_test_suite
)
docker run "${pg_args[@]}" postgres:16 >/dev/null
for _ in {1..30}; do
    if docker exec "$id" pg_isready -h 127.0.0.1 -U rk_test -d rk_test_suite >/dev/null 2>&1; then break; fi
    sleep 1
done
docker exec "$id" pg_isready -h 127.0.0.1 -U rk_test -d rk_test_suite >/dev/null
test_args=(
    --rm --pull=never --network "$id"
    -e "RANGE_KNOWLEDGE_TEST_DSN=postgresql://rk_test:rk_test_only@$id/rk_test_suite"
    -e KNOWLEDGE_SUITE_ISOLATED_TEST=1 -e PYTHONDONTWRITEBYTECODE=1
    --mount "type=bind,source=$wheel,target=/wheel/$(basename -- "$wheel"),readonly"
    --mount "type=bind,source=$here/tests,target=/suite-tests,readonly"
    --mount "type=bind,source=$here/install.sh,target=/suite-installer/install.sh,readonly"
    --mount "type=bind,source=$here/README.md,target=/suite-install/README.md,readonly"
    --workdir /tmp --entrypoint bash
)
docker run "${test_args[@]}" "$image" -ec '
    bash /suite-tests/install-wheel-only.sh
    exec /app/backend/.venv/bin/python -m pytest -p no:cacheprovider -q --tb=short /suite-tests
'
