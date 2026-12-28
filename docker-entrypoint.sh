#!/bin/sh
# Start PrintWarden as the user PUID:PGID (default 1000:1000, the image's
# "app" user). Unraid and other NAS systems want 99:100 (nobody:users) so
# files in appdata and shares get the owner the host expects.
#
# Started as root (the default), this script gives /data, /work and /output
# to that user, then drops root. Started with --user / user: it runs as that
# user and changes nothing.
set -e

if [ "$(id -u)" != "0" ]; then
    exec python -m printwarden "$@"
fi

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
case "$PUID$PGID" in
    *[!0-9]*) echo "PUID and PGID must be numbers (got PUID=$PUID PGID=$PGID)" >&2; exit 1 ;;
esac
if [ "$PUID" = "0" ]; then
    echo "PUID=0: running PrintWarden as root" >&2
    exec python -m printwarden "$@"
fi

# /data and /work belong to PrintWarden alone: if the folder itself has another
# owner (first start, or PUID changed), give the whole tree to the new user.
for dir in /data /work; do
    mkdir -p "$dir"
    if [ "$(stat -c %u:%g "$dir")" != "$PUID:$PGID" ]; then
        echo "Setting owner of $dir to $PUID:$PGID"
        chown -R "$PUID:$PGID" "$dir" || echo "Could not change owner of $dir" >&2
    fi
done
# /output can be a big share (NAS, Unraid user share): only the folder itself.
# A CIFS mount refuses chown; its owner comes from the mount options (uid=, gid=).
mkdir -p /output
if [ "$(stat -c %u:%g /output)" != "$PUID:$PGID" ]; then
    chown "$PUID:$PGID" /output 2>/dev/null || true
fi

# Keep extra groups Docker gave the container (group_add: dialout for a USB
# tag reader), minus root's own group 0.
GROUPS_KEEP="$PGID"
for g in $(id -G); do
    [ "$g" = "0" ] || [ "$g" = "$PGID" ] || GROUPS_KEEP="$GROUPS_KEEP,$g"
done

export HOME=/home/app
exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$GROUPS_KEEP" \
    python -m printwarden "$@"
