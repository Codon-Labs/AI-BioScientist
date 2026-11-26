#!/bin/sh
# One command that answers "is the system actually up?" across all three machines.
#
# Written to be dull on purpose: POSIX sh, curl only, no dependencies, so the Pi can run it on a
# schedule later and so it still works when the thing being diagnosed is the Python environment.
# Exits non-zero if anything is down, so it can drive an alert without being parsed.
#
#   sh scripts/health.sh            check everything
#   sh scripts/health.sh --quiet    only print failures
set -u
PI=${PI_HOST:-100.65.71.66}
LOQ=${LOQ_HOST:-100.73.241.74}
VAULT=${OBSIDIAN_VAULT_PATH:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/vault}
QUIET=0; [ "${1:-}" = "--quiet" ] && QUIET=1
FAILED=0

ok()   { [ "$QUIET" -eq 1 ] || printf '  ok    %s\n' "$1"; }
bad()  { printf '  DOWN  %s%s\n' "$1" "${2:+  -- $2}"; FAILED=$((FAILED+1)); }
warn() { printf '  warn  %s%s\n' "$1" "${2:+  -- $2}"; }

http() {  # http <name> <url> [expected-substring]
  body=$(curl -fsS -m "${TIMEOUT:-10}" "$2" 2>/dev/null) || { bad "$1" "no response from $2"; return 1; }
  if [ $# -ge 3 ] && ! printf '%s' "$body" | grep -q "$3"; then
    bad "$1" "responded but not healthy"; return 1
  fi
  ok "$1"
}

[ "$QUIET" -eq 1 ] || echo "Mac"
if docker info >/dev/null 2>&1; then
  ok "container runtime"
  if docker ps --filter name=openbiolab-postgres --filter health=healthy --format '{{.Names}}' | grep -q .; then
    ok "postgres"
  elif docker ps --filter name=openbiolab-postgres --format '{{.Names}}' | grep -q .; then
    warn "postgres" "running but not reporting healthy yet"
  else
    bad "postgres" "container is not running"
  fi
  docker ps --filter name=openbiolab-orchestrator --format '{{.Names}}' | grep -q . \
    && http "orchestrator" "http://127.0.0.1:8000/health" '"ok"' \
    || warn "orchestrator" "not running (fine if you drive it by hand)"
else
  bad "container runtime" "colima/docker is not reachable, so nothing on the Mac is up"
fi
if [ -d "$VAULT/.git" ]; then
  dirty=$(git -C "$VAULT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
  [ "$dirty" = "0" ] && ok "vault (git, clean)" || warn "vault" "$dirty uncommitted change(s)"
  git -C "$VAULT" remote | grep -q . || warn "vault backup" "no remote: this is the only copy"
elif [ -d "$VAULT" ]; then
  bad "vault" "exists but is not a git repo, so there is no history"
else
  bad "vault" "missing at $VAULT"
fi

[ "$QUIET" -eq 1 ] || echo "LOQ ($LOQ)"
http "md service" "http://$LOQ:8765/health" '"ok"'
TIMEOUT=20 http "firecrawl" "http://$LOQ:3002/"

[ "$QUIET" -eq 1 ] || echo "Pi ($PI)"
http "openserp" "http://$PI:7000/ready" 'ready'
engines=$(curl -fsS -m 10 "http://$PI:7000/mega/engines" 2>/dev/null)
if [ -n "$engines" ]; then
  open_cb=$(printf '%s' "$engines" | tr ',' '\n' | grep -c '"circuit_state":"open"')
  [ "$open_cb" = "0" ] && ok "search engines" || warn "search engines" "$open_cb engine(s) with the circuit breaker tripped"
fi

echo
if [ "$FAILED" -eq 0 ]; then echo "everything that must be up is up"; else echo "$FAILED check(s) failed"; fi
exit "$FAILED"
