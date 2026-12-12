#!/bin/sh
# Give the running user a name. The core starts this image as ${UID}:${GID} of the host, and
# OpenSSH refuses to run for a user id it cannot look up. nss_wrapper adds the entry for this
# process tree without making /etc/passwd writable. A known user is left alone.
set -eu

if ! id -un >/dev/null 2>&1; then
    passwd_file="$(mktemp)"
    cat /etc/passwd >"$passwd_file"
    printf 'papaia:x:%s:%s:papaia-manager:/tmp:/bin/sh\n' "$(id -u)" "$(id -g)" >>"$passwd_file"
    NSS_WRAPPER_PASSWD="$passwd_file"
    NSS_WRAPPER_GROUP=/etc/group
    LD_PRELOAD=libnss_wrapper.so
    HOME=/tmp
    export NSS_WRAPPER_PASSWD NSS_WRAPPER_GROUP LD_PRELOAD HOME
fi

# Trust the papaia checkout in the mounted workspace. Its owner need not be the user this
# container runs as (setup run as root against an operator's clone stamps UID=0), and git
# refuses a repository of another owner ("detected dubious ownership"), which the upgrade
# check would read as no checkout at all. The manager already imports lib.* from that
# checkout and runs its papaia-ctl, so trusting its .git grants nothing new. The entry goes
# into git's command scope (GIT_CONFIG_COUNT), after any entries already set, and reaches
# every process started here: the manager, papaia-ctl, lib.cli. A runner gets
# PAPAIA_WORKSPACE_DIR from the manager and comes through here too.
if [ -n "${PAPAIA_WORKSPACE_DIR:-}" ]; then
    count="${GIT_CONFIG_COUNT:-0}"
    case "$count" in
        0 | [1-9] | [1-9][0-9] | [1-9][0-9][0-9])
            export "GIT_CONFIG_KEY_$count=safe.directory" \
                "GIT_CONFIG_VALUE_$count=$PAPAIA_WORKSPACE_DIR/papaia"
            GIT_CONFIG_COUNT=$((count + 1))
            export GIT_CONFIG_COUNT
            ;;
    esac
fi

exec "$@"
