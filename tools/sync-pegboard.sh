#!/bin/sh
# Refresh PrintWarden's copies of Pegboard and its tools (printwarden/web/tools/)
# from the Workshop site, where they are published. PrintWarden serves them at
# /tools/<name>/ and opens Pegboard at /; PrintWarden itself is Pegboard's
# first tool there (the full version, at /monitor/), so Lite is not copied.
#   tools/sync-pegboard.sh            from https://projects.die-hard.net
#   tools/sync-pegboard.sh DIR        from a local site/tools folder (e.g. right after a push)
set -e
cd "$(dirname "$0")/.."
SRC=${1:-https://projects.die-hard.net/tools}
for t in pegboard printer-plugins helix-layout spool-rack; do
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
