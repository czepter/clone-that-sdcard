#!/bin/sh
# Runs inside the privileged helper container. /work holds images and results, /e2e is this folder.
# Touches only /dev/loop42 and /dev/loop43.
set -eu
W=/work
cmd=$1; shift

node() { # make sure the device node exists; remember if this run created it
    [ -b "/dev/$1" ] || { mknod "/dev/$1" b 7 "${1#loop}"; echo "$1" >> $W/created-nodes; }
}

case $cmd in
build) # build <name> <size_mb> <label> <profile>
    name=$1; size=$2; label=$3; profile=$4
    node loop42
    truncate -s "${size}M" "$W/$name.img"
    losetup /dev/loop42 "$W/$name.img"
    blockdev --setrw /dev/loop42
    mkfs.exfat -L "$label" /dev/loop42 >/dev/null
    mkdir -p /mnt/card && mount /dev/loop42 /mnt/card
    python /e2e/tree.py generate "$profile" /mnt/card
    sync
    umount /mnt/card
    # Read the card back as a service would see it: this is the reference for every comparison.
    mount -o ro /dev/loop42 /mnt/card
    python /e2e/tree.py manifest /mnt/card "$W/$name.json"
    umount /mnt/card
    losetup -d /dev/loop42
    sha256sum "$W/$name.img" | cut -d' ' -f1 > "$W/$name.sha"
    ;;
attach) # attach <name> <loopN>
    node "$2"
    losetup "/dev/$2" "$W/$1.img"
    # A previous run may have left the read-only flag on the device node.
    blockdev --setrw "/dev/$2"
    ;;
detach) # detach <loopN>
    losetup -d "/dev/$1"
    ;;
pull) # pull <name> <loopN>: the medium disappears while it is in use
    : > "$W/$1.img"
    losetup -c "/dev/$2"
    ;;
unchanged) # unchanged <name>
    [ "$(sha256sum "$W/$1.img" | cut -d' ' -f1)" = "$(cat "$W/$1.sha")" ]
    ;;
compare) # compare <name> <dir under /work/target>
    python /e2e/tree.py compare "$W/$1.json" "$W/target/$2" --default-excludes
    ;;
owner) # owner <path under /work>
    stat -c '%u:%g' "$W/$1"
    ;;
prepare-target) # prepare-target <uid:gid>: a target folder that only that user may write to
    mkdir -p "$W/target"
    chown "$1" "$W/target"; chmod 755 "$W/target"
    ;;
own-data) # data folder owned by root, as Docker creates it
    chown -R 0:0 "$W/data"
    ;;
attached) # attached <loopN>: print the backing file, nothing if free
    losetup -nO BACK-FILE "/dev/$1" 2>/dev/null || true
    ;;
cleanup) # remove files and nodes this run created
    for d in loop42 loop43; do
        if losetup "/dev/$d" >/dev/null 2>&1; then
            # Only our own images; the path is as seen from this container's /work mount.
            case "$(losetup -nO BACK-FILE /dev/$d)" in /*.img) losetup -d "/dev/$d" ;; esac
        fi
    done
    if [ -f $W/created-nodes ]; then while read -r n; do rm -f "/dev/$n"; done < $W/created-nodes; fi
    find "$W" -mindepth 1 -delete
    ;;
*) echo "unknown command $cmd" >&2; exit 2 ;;
esac
