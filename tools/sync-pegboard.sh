#!/bin/sh
# Refresh PrintWarden's copies of the Workshop tools (printwarden/web/tools/)
# from the Workshop site, where they are published. PrintWarden serves them at
# /tools/<name>/ and its Pegboard tab shows them; its front page at / is
# Pegboard's page, made here, and the monitor is its own (/monitor/).
#   tools/sync-pegboard.sh            from https://projects.die-hard.net
#   tools/sync-pegboard.sh DIR        from a local site/tools folder (e.g. right after a push)
set -e
cd "$(dirname "$0")/.."
SRC=${1:-https://projects.die-hard.net/tools}
# Pegboard's own page is made here (printwarden/web/tools/pegboard/) and the
# site copies it, so it isn't fetched.
for t in printer-plugins helix-layout spool-rack; do
  mkdir -p "printwarden/web/tools/$t"
  out="printwarden/web/tools/$t/index.html"
  case "$SRC" in
    http*) curl -fsSL "$SRC/$t/index.html" -o "$out.tmp" ;;
    *) cp "$SRC/$t/index.html" "$out.tmp" ;;
  esac
  grep -qi '<!doctype html' "$out.tmp" || { echo "$t: not a page" >&2; rm -f "$out.tmp"; exit 1; }
  mv "$out.tmp" "$out"
  echo "$t: $(wc -c < "$out") bytes"
done
