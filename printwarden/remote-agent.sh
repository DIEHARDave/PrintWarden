#!/bin/sh
# PrintWarden remote access: the root side. Keeps Tailscale signed in and
# advertising the addresses PrintWarden asks for (<dir>/want/routes, one per
# line). PrintWarden itself only reads Tailscale's state.
#
#   REMOTE_DIR      folder shared with PrintWarden (default /remote)
#   START_DAEMON=1  run tailscaled here too (the container; natively the
#                   distribution's tailscaled service runs already)
#   TS_AUTHKEY      sign in with an auth key instead of the link on the page
#   TS_LOGIN_SERVER another control server (Headscale)
#   TS_HOSTNAME     this machine's name in Tailscale
#   TS_RESET=1      sign in with only the options given here
#   TS_PORT         UDP port tailscaled listens on (default 41641), so a
#                   router can forward it for direct connections
#   KEEP_ROUTES     routes this machine advertised before, comma separated
set -u
umask 022
DIR=${REMOTE_DIR:-/remote}
SOCK=${TS_SOCKET:-/var/run/tailscale/tailscaled.sock}
OWNER=${WANT_OWNER:-1000}
KEEP=${KEEP_ROUTES:-}
mkdir -p "$DIR/run" "$DIR/want"
chown "$OWNER" "$DIR/want"
rm -f "$DIR/run/error"
LOG=$(mktemp)

ts() { tailscale --socket="$SOCK" "$@"; }
say() { echo "remote-agent: $*"; }
fail() { say "$*"; printf '%s\n' "$*" > "$DIR/run/error"; }

DAEMON=
UP=
if [ "${START_DAEMON:-0}" = 1 ]; then
  SOCK="$DIR/run/tailscaled.sock"
  rm -f "$SOCK"
  # Userspace networking: no extra rights or /dev/net/tun, and printers see
  # the connections come from this server.
  tailscaled --tun=userspace-networking --statedir=/var/lib/tailscale --socket="$SOCK" --port="${TS_PORT:-41641}" &
  DAEMON=$!
fi
trap '[ -n "$UP" ] && kill "$UP" 2>/dev/null; [ -n "$DAEMON" ] && kill "$DAEMON" 2>/dev/null; exit 0' TERM INT

state() { ts status --json --peers=false 2>/dev/null | sed -n 's/^.*"BackendState": *"\([^"]*\)".*$/\1/p' | head -n1; }

# Only single addresses and networks of /16 or smaller; never 0.0.0.0/0
wanted() {
  { printf '%s\n' "$KEEP" | tr ',' '\n'
    head -c 8192 "$DIR/want/routes" | grep -E '^(10|172|192)(\.[0-9]{1,3}){3}/(1[6-9]|2[0-9]|3[0-2])$'
  } | grep . | sort -u | tr '\n' ',' | sed 's/,$//'
}

sign_in() {
  set -- up
  [ "${TS_RESET:-0}" = 1 ] && set -- "$@" --reset --accept-dns=false
  [ -n "${TS_HOSTNAME:-}" ] && set -- "$@" --hostname="$TS_HOSTNAME"
  [ -n "${TS_LOGIN_SERVER:-}" ] && set -- "$@" --login-server="$TS_LOGIN_SERVER"
  [ -n "${TS_AUTHKEY:-}" ] && set -- "$@" --auth-key="$TS_AUTHKEY"
  ts "$@" > "$LOG" 2>&1 &
  UP=$!
}

applied=none
wait_until=0
while :; do
  if [ -n "$DAEMON" ] && ! kill -0 "$DAEMON" 2>/dev/null; then
    say "tailscaled stopped"; exit 1
  fi
  now=$(date +%s)
  if [ -n "$UP" ] && ! kill -0 "$UP" 2>/dev/null; then
    if wait "$UP"; then rm -f "$DIR/run/error"
    else fail "Sign-in failed: $(tail -n 3 "$LOG" | tr '\n' ' ')"; wait_until=$((now + 60)); fi
    UP=
  fi
  case "$(state)" in
    NeedsLogin)
      applied=none
      if [ -z "$UP" ] && [ "$now" -ge "$wait_until" ]; then say "waiting for sign-in (link in PrintWarden: Settings, Remote access)"; sign_in; fi ;;
    Running)
      if [ -f "$DIR/want/routes" ] && [ "$now" -ge "$wait_until" ]; then
        w=$(wanted)
        if [ "$w" != "$applied" ]; then
          if out=$(ts set --advertise-routes="$w" 2>&1); then
            applied=$w; rm -f "$DIR/run/error"; say "advertising ${w:-nothing}"
          else fail "Tailscale refused the addresses: $out"; wait_until=$((now + 60)); fi
        fi
      fi ;;
  esac
  sleep 3 &
  wait $!
done
