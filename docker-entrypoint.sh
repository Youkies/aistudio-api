#!/bin/sh
set -eu

browser_engine="$(
    printf '%s' "${AISTUDIO_BROWSER:-chromium}" \
        | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' \
        | tr '[:upper:]' '[:lower:]'
)"

if [ "$browser_engine" = "camoufox" ]; then
    # The binary is baked into the image and archive-verified at build time.
    # Do not invoke the unrelated CloakBrowser installer in Camoufox mode.
    binary_path="$(
        gosu aistudio python3 -c \
            'from camoufox.pkgman import launch_path; print(launch_path())'
    )" || binary_path=""
    if [ "$binary_path" != "/home/aistudio/.cache/camoufox/camoufox-bin" ] \
        || [ ! -x "$binary_path" ]; then
        echo "Camoufox executable is unavailable" >&2
        exit 1
    fi
else
    install_status=0
    binary_path="$(gosu aistudio cloakbrowser install)" || install_status=$?

    # See Dockerfile: tolerate only the wrapper's post-install 139 after it returned
    # an executable inside the dedicated cache. Verification failures remain fatal.
    case "$binary_path" in
        /home/aistudio/.cloakbrowser/*/chrome) ;;
        *) binary_path="" ;;
    esac
    if [ -z "$binary_path" ] || [ ! -x "$binary_path" ]; then
        echo "CloakBrowser executable is unavailable" >&2
        exit 1
    fi
    if [ "$install_status" -ne 0 ] && [ "$install_status" -ne 139 ]; then
        echo "CloakBrowser installation failed" >&2
        exit "$install_status"
    fi
fi

mkdir -p /app/data
data_owner="$(stat -c '%u:%g' /app/data)"
if [ "$data_owner" != "10001:10001" ]; then
    chown -R aistudio:aistudio /app/data
fi
chmod 0700 /app/data

exec setpriv --no-new-privs gosu aistudio tini -- "$@"
