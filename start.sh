#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# The Python launcher resolves a saved workspace and passes it back explicitly.
resume=false
workspace=false
preview=false
for arg in "$@"; do
  case "$arg" in
    --preview) preview=true ;;
    --resume|--resume=*) resume=true ;;
    -w*|--workspace|--workspace=*) workspace=true ;;
  esac
done
if [[ "$preview" == true && "$#" != 1 ]]; then
  printf 'Run ./start.sh --preview on its own to open the offline sample.\n' >&2
  exit 2
fi
if [[ "${1:-}" == run || "${1:-}" == models || "${1:-}" == reset || ( "$resume" == true && "$workspace" == false ) ]]; then
  exec uv run --project "$project_root" --locked cipher "$@"
fi
minimum_bun=1.3.14

fail() {
  printf 'cipher: %s\n' "$1" >&2
  exit 1
}

supported_bun() {
  "$1" --no-env-file -e 'process.exit(Bun.semver.satisfies(Bun.version, ">=" + process.argv[1]) ? 0 : 1)' \
    "$minimum_bun" >/dev/null 2>&1
}

open_dev_terminal() (
  [[ "$(uname -s)" == Darwin ]] || exit 1
  umask 077
  follower="$1/Cipher Backend Logs.command"
  cat > "$follower" <<'FOLLOW_LOG' || exit 1
#!/usr/bin/env bash
set -eu

log_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
IFS= read -r cipher_pid < "$log_dir/cipher.pid"

if ! kill -0 "$cipher_pid" 2>/dev/null; then
  exec cat "$log_dir/backend.log"
fi

tail -n +1 -f "$log_dir/backend.log" &
tail_pid=$!
cleanup() {
  kill "$tail_pid" 2>/dev/null || true
  wait "$tail_pid" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 0' HUP INT TERM

while kill -0 "$cipher_pid" 2>/dev/null && kill -0 "$tail_pid" 2>/dev/null; do
  sleep 1
done
FOLLOW_LOG
  chmod u+x "$follower" || exit 1
  open -g -a Terminal "$follower" >/dev/null 2>&1
)

dev=false
help_requested=false
parse_options=true
for arg in "$@"; do
  shift
  if [[ "$parse_options" == true ]]; then
    case "$arg" in
      --dev) dev=true; continue ;;
      -h|--help) help_requested=true ;;
      --) parse_options=false ;;
    esac
  fi
  set -- "$@" "$arg"
done

if [[ "$preview" == false ]]; then
  command -v uv >/dev/null || fail "Install uv with Python 3.12 or newer to start Cipher."
fi

runtime="$project_root/.cipher-runtime"
stamp="$runtime/launch-ready"
python_env="${UV_PROJECT_ENVIRONMENT:-$project_root/.venv}"
[[ "$python_env" = /* ]] || python_env="$project_root/$python_env"
system_bun="$(command -v "${CIPHER_BUN:-bun}" || true)"
bundled_bun="$runtime/node_modules/.bin/bun"
inputs="$(cd "$project_root" && cksum start.sh uv.lock pyproject.toml tui/bun.lock tui/package.json | cksum)"
signature="$inputs|$preview|${CIPHER_BROWSER:-0}|$python_env|${CIPHER_BUN:-}|$system_bun"

# Cache only which of the two known executables passed the version check.
# Never source the marker or use it as an executable path.
ready() {
  [[ -f "$stamp" && -f "$project_root/tui/node_modules/@opentui/core/package.json" ]] || return 1
  [[ "$preview" == true || -x "$python_env/bin/python" ]] || return 1
  local previous source
  { IFS= read -r previous && IFS= read -r source; } < "$stamp" || return 1
  [[ "$previous" == "$signature" ]] || return 1
  if [[ "$source" == bundled && -z "${CIPHER_BUN:-}" ]]; then
    bun_binary="$bundled_bun"
  else
    bun_binary="$system_bun"
  fi
  [[ -x "$bun_binary" && ! "$bun_binary" -nt "$stamp" ]] || return 1
}

if ! ready; then
  source=system
  bun_binary="$system_bun"
  if ! supported_bun "$bun_binary"; then
    [[ -z "${CIPHER_BUN:-}" ]] || fail "Set CIPHER_BUN to a Bun $minimum_bun or newer executable."
    source=bundled
    bun_binary="$bundled_bun"
    if ! supported_bun "$bun_binary"; then
      command -v npm >/dev/null || fail "Install Bun $minimum_bun or newer, or install npm to let Cipher download it."
      printf 'Installing Bun %s for this checkout…\n' "$minimum_bun"
      mkdir -p -- "$runtime"
      npm install --prefix "$runtime" --no-save --no-package-lock --no-audit --no-fund "bun@$minimum_bun"
      supported_bun "$bun_binary" || fail "The Bun installation could not be used."
    fi
  fi
  if [[ "$preview" == false ]]; then
    if [[ "${CIPHER_BROWSER:-0}" == 1 ]]; then
      uv sync --project "$project_root" --locked --extra browser
    else
      uv sync --project "$project_root" --locked
    fi
  fi
  "$bun_binary" install --cwd "$project_root/tui" --frozen-lockfile
  mkdir -p -- "$runtime"
  marker="$(mktemp "$runtime/ready.XXXXXX")"
  printf '%s\n' "$signature" "$source" > "$marker"
  mv -f -- "$marker" "$stamp"
fi
dev_log_path=""
dev_log_fallback=""
if [[ "$dev" == true && "$help_requested" == false ]]; then
  log_dir="$(mktemp -d "${TMPDIR:-/tmp}/cipher-dev.XXXXXX")"
  dev_log_path="$log_dir/backend.log"
  (umask 077; : > "$dev_log_path"; printf '%s\n' "$$" > "$log_dir/cipher.pid")
  if ! open_dev_terminal "$log_dir"; then
    printf 'Cipher could not open the log terminal. Follow this file with tail -f\n%s\n' "$dev_log_path" >&2
    dev_log_fallback=1
  fi
fi

CIPHER_DEV_LOG_PATH="$dev_log_path" CIPHER_DEV_LOG_FALLBACK="$dev_log_fallback" \
  exec "$bun_binary" --no-env-file "$project_root/tui/src/main.tsx" "$@"
