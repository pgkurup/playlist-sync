#!/usr/bin/env bash
if [ -d "/run/media/bazzite/disk" ]; then
    export SD_MOUNT_PATH="/run/media/bazzite/disk"
    export DEV_NAME=ECHO_NANO
elif [ -d "/run/media/bazzite/MUSIC_SD" ]; then
    export SD_MOUNT_PATH="/run/media/bazzite/MUSIC_SD"
    export DEV_NAME=FOSI_DAP_NEO
else
    export SD_MOUNT_PATH="/home/bazzite/Documents/sdcard/local_disk"
    export DEV_NAME=LOCAL_DISK
fi

echo "Using SD mount: $SD_MOUNT_PATH & $DEV_NAME"
podman compose down && podman compose up -d --build
