#!/usr/bin/env bash
set -euo pipefail

# Deploy talentscope-python into the VM development stack.
# Layout:
#   /opt/talentscope-dev/docker-compose.azure.yml
#   /opt/talentscope-dev/.env.local
#   /opt/talentscope-dev/python/   <- this repo synced here

if [[ "${GITHUB_REF:-}" != "refs/heads/develop" ]]; then
  echo "Development deployment is allowed from develop only." >&2
  exit 1
fi

if [[ -z "${GITHUB_SHA:-}" ]]; then
  echo "GITHUB_SHA is required; run this script from the development workflow." >&2
  exit 1
fi

SRC="$(git rev-parse --show-toplevel)"
DEPLOY_ROOT="${DEPLOY_ROOT:-/opt/talentscope-dev}"
APP_DIR="${APP_DIR:-$DEPLOY_ROOT/python}"
ENV_FILE="${ENV_FILE:-$DEPLOY_ROOT/.env.local}"
COMPOSE_FILE="${COMPOSE_FILE:-$DEPLOY_ROOT/docker-compose.azure.yml}"
RECORDINGS_ENV=dev
UPLOADS_PATH=/opt/uploads/dev
RECORDINGS_PATH=/opt/recordings/dev
LOG_HOST_DIR=/opt/logs
API_COMPOSE_FILE="$APP_DIR/compose.api.yml"
API_SECURITY_COMPOSE_FILE="$APP_DIR/compose.api.security.yml"
COMPOSE_OVERRIDE="$APP_DIR/compose.recordings.yml"
SERVICE=python
IMAGE=talentscope-dev-api:latest
API_IMAGE="$IMAGE"
API_PORT=8001
export API_IMAGE API_PORT RECORDINGS_ENV UPLOADS_PATH RECORDINGS_PATH LOG_HOST_DIR
ROLLBACK_IMAGE=talentscope-dev-api:rollback
SHA="${GITHUB_SHA:0:12}"
CANDIDATE_IMAGE="talentscope-dev-api:deploy-$SHA"
LOCK_FILE=/tmp/talentscope-dev-python-deploy.lock

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "Another TalentScope-dev Python deployment is running; retry after it finishes." >&2
  exit 1
fi

[[ -f "$ENV_FILE" ]] || { echo "Missing development environment file: $ENV_FILE" >&2; exit 1; }
[[ -f "$COMPOSE_FILE" ]] || { echo "Missing development Compose file: $COMPOSE_FILE" >&2; exit 1; }
[[ -d "$SRC/db" ]] || { echo "Missing database source directory: $SRC/db" >&2; exit 1; }
DB_MIGRATION_COUNT="$(find "$SRC/db" -type f -name '*.sql' | wc -l)"
[[ "$DB_MIGRATION_COUNT" -gt 0 ]] || { echo "No SQL database migrations found in $SRC/db." >&2; exit 1; }

sudo install -d -m 0755 "$LOG_HOST_DIR"
sudo install -d -m 0750 "$LOG_HOST_DIR/dev"
LOG_COMPOSE_DIR="$(mktemp -d)"
LOG_COMPOSE_FILE="$LOG_COMPOSE_DIR/docker-compose.logging.yml"
trap 'rm -f "$LOG_COMPOSE_FILE"; rmdir "$LOG_COMPOSE_DIR"' EXIT
cat > "$LOG_COMPOSE_FILE" <<EOF
services:
  python:
    environment:
      NODE_ENV: development
      LOG_DIR: /opt/logs
      PORTAL_EXPORT_REQUIRE_PRODUCTION: "1"
EOF

echo "== Sync API and database migrations $SHA -> $APP_DIR"
sudo mkdir -p "$APP_DIR"
sudo chown -R "$(id -un):$(id -gn)" "$APP_DIR"
rsync -a --delete --checksum \
  --exclude='/.env*' --exclude='/.git/' --exclude='/.github/' \
  --exclude='/uploads/' --exclude='/recordings/' --exclude='/logs/' --exclude='/venv/' --exclude='/.venv/' \
  --exclude='/.pytest_cache/' --exclude='/**/__pycache__/' --exclude='*.pyc' \
  "$SRC/" "$APP_DIR/"
while IFS= read -r -d '' migration; do
  relative="${migration#"$SRC/"}"
  if ! cmp -s "$migration" "$APP_DIR/$relative"; then
    echo "Database migration was not synchronized: $relative" >&2
    exit 1
  fi
done < <(find "$SRC/db" -type f -name '*.sql' -print0)
echo "== Synchronized $DB_MIGRATION_COUNT database migrations"
[[ -f "$COMPOSE_OVERRIDE" ]] || { echo "Missing recordings Compose override: $COMPOSE_OVERRIDE" >&2; exit 1; }
[[ -f "$API_COMPOSE_FILE" ]] || { echo "Missing API Compose definition: $API_COMPOSE_FILE" >&2; exit 1; }

sudo install -d -m 0750 "$UPLOADS_PATH" "$RECORDINGS_PATH"
cd "$DEPLOY_ROOT"
[[ -f "$API_SECURITY_COMPOSE_FILE" ]] || { echo "Missing API security Compose definition: $API_SECURITY_COMPOSE_FILE" >&2; exit 1; }
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -f "$API_COMPOSE_FILE" -f "$API_SECURITY_COMPOSE_FILE" -f "$LOG_COMPOSE_FILE" -f "$COMPOSE_OVERRIDE")
"${COMPOSE[@]}" config --services | grep -Fxq "$SERVICE" || {
  echo "Compose service '$SERVICE' was not found in $COMPOSE_FILE." >&2
  exit 1
}
CONFIGURED_IMAGES="$("${COMPOSE[@]}" config --images)"
if ! grep -Fxq "$IMAGE" <<<"$CONFIGURED_IMAGES"; then
  echo "Compose service '$SERVICE' must use image $IMAGE." >&2
  printf 'Configured images:\n%s\n' "$CONFIGURED_IMAGES" >&2
  exit 1
fi

PREVIOUS_CONTAINER="$("${COMPOSE[@]}" ps -q "$SERVICE" || true)"
PREVIOUS_IMAGE_REF=""
if [[ -n "${PREVIOUS_CONTAINER:-}" ]]; then
  PREVIOUS_IMAGE_ID="$(docker inspect --format='{{.Image}}' "$PREVIOUS_CONTAINER")"
  PREVIOUS_IMAGE_REF="$(docker inspect --format='{{.Config.Image}}' "$PREVIOUS_CONTAINER")"
  docker image tag "$PREVIOUS_IMAGE_ID" "$ROLLBACK_IMAGE"
fi

echo "== Build API image (context=$DEPLOY_ROOT, dockerfile=python/Dockerfile)"
if ! docker build --tag "$CANDIDATE_IMAGE" -f "$APP_DIR/Dockerfile" "$DEPLOY_ROOT"; then
  echo "API image build failed; the running service was not changed." >&2
  exit 1
fi
docker image tag "$CANDIDATE_IMAGE" "$IMAGE"

bash "$APP_DIR/scripts/prepare_recordings_storage.sh" "$RECORDINGS_ENV" "$PREVIOUS_CONTAINER"

healthy() {
  for _ in $(seq 1 60); do
    if "${COMPOSE[@]}" exec -T "$SERVICE" curl -fsS --max-time 5 \
      http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  return 1
}

rollback() {
  if [[ -z "$PREVIOUS_IMAGE_REF" ]]; then
    echo "No prior API container was available to roll back to." >&2
    return 1
  fi
  echo "== Restoring previous API image"
  docker image tag "$ROLLBACK_IMAGE" "$PREVIOUS_IMAGE_REF"
  "${COMPOSE[@]}" up -d --no-deps --force-recreate --no-build "$SERVICE"
  if healthy; then
    echo "Previous API version restored."
    return 0
  fi
  echo "Previous API version did not become healthy; inspect the container logs." >&2
  return 1
}

verify_upload_mount() {
  local container source
  container="$("${COMPOSE[@]}" ps -q "$SERVICE" || true)"
  if [[ -z "$container" ]]; then
    echo "The development API container is missing after recreation." >&2
    return 1
  fi
  source="$(docker inspect --format='{{range .Mounts}}{{if eq .Destination "/app/uploads"}}{{.Source}}{{end}}{{end}}' "$container")" || return 1
  if [[ "$source" != "$UPLOADS_PATH" ]]; then
    echo "Development uploads are mounted from '$source', expected $UPLOADS_PATH." >&2
    return 1
  fi
  source="$(docker inspect --format='{{range .Mounts}}{{if eq .Destination "/app/recordings"}}{{.Source}}{{end}}{{end}}' "$container")" || return 1
  if [[ "$source" != "$RECORDINGS_PATH" ]]; then
    echo "Development recordings are mounted from '$source', expected $RECORDINGS_PATH." >&2
    return 1
  fi
  local published_port
  published_port="$("${COMPOSE[@]}" port "$SERVICE" 8000)" || return 1
  if [[ "$published_port" != "127.0.0.1:$API_PORT" ]]; then
    echo "Development API is published on '$published_port', expected 127.0.0.1:$API_PORT." >&2
    return 1
  fi
  return 0
}

if ! "${COMPOSE[@]}" up -d --no-deps --force-recreate --no-build "$SERVICE"; then
  echo "API container recreation failed." >&2
  if ! rollback; then
    echo "Automatic API rollback failed; manual intervention is required." >&2
  fi
  exit 1
fi

if ! verify_upload_mount; then
  if ! rollback; then
    echo "Automatic API rollback failed; manual intervention is required." >&2
  fi
  exit 1
fi

if ! healthy; then
  echo "API health check failed; recent logs follow." >&2
  if ! "${COMPOSE[@]}" logs --tail=80 "$SERVICE"; then
    echo "Could not retrieve API container logs." >&2
  fi
  if ! rollback; then
    echo "Automatic API rollback failed; manual intervention is required." >&2
  fi
  exit 1
fi

if ! printf '%s\n' "$SHA" > "$DEPLOY_ROOT/DEPLOYED_COMMIT-python"; then
  echo "Warning: could not write the API deployment marker." >&2
fi
docker image rm "$CANDIDATE_IMAGE" >/dev/null 2>&1 || true
if [[ -n "$PREVIOUS_IMAGE_REF" ]]; then
  docker image rm "$ROLLBACK_IMAGE" >/dev/null 2>&1 || true
fi
echo "== API development deployment OK: $SHA is live on :8001"
