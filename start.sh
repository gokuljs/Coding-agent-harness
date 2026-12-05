#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
minimum_bun=1.3.14

fail() {
  printf 'cipher: %s\n' "$1" >&2
  exit 1
}

supported_bun() {
  "$1" --no-env-file -e 'process.exit(Bun.semver.satisfies(Bun.version, ">=" + process.argv[1]) ? 0 : 1)' \
    "$minimum_bun" >/dev/null 2>&1
}

command -v uv >/dev/null || fail "Install uv with Python 3.12 or newer to start Cipher."

if [[ -n "${CIPHER_BUN:-}" ]]; then
  bun_binary="$CIPHER_BUN"
  supported_bun "$bun_binary" || fail "Set CIPHER_BUN to a Bun $minimum_bun or newer executable."
elif supported_bun bun; then
  bun_binary=bun
else
  runtime="$project_root/.cipher-runtime"
  bun_binary="$runtime/node_modules/.bin/bun"
  if ! supported_bun "$bun_binary"; then
    command -v npm >/dev/null || fail "Install Bun $minimum_bun or newer, or install npm to let Cipher download it."
    printf 'Installing Bun %s for this checkout…\n' "$minimum_bun"
    mkdir -p -- "$runtime"
    npm install --prefix "$runtime" --no-save --no-package-lock --no-audit --no-fund "bun@$minimum_bun"
    supported_bun "$bun_binary" || fail "The Bun installation could not be used."
  fi
fi

if [[ ! -e "$project_root/.env" && ! -L "$project_root/.env" ]]; then
  (umask 077; set -o noclobber; cat "$project_root/.env.example" > "$project_root/.env")
fi

uv sync --project "$project_root" --locked
"$bun_binary" install --cwd "$project_root/tui" --frozen-lockfile
exec "$bun_binary" --no-env-file "$project_root/tui/src/main.tsx" "$@"
