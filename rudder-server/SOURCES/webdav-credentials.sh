#!/bin/bash
# This policy file is also distributed to relays. Read the local credential
# here so the password never becomes part of a CFEngine command or class name.
set -euo pipefail
export PATH="/opt/rudder/bin:$PATH"
unset password
case "$1" in
  root)
    password=$(sed -n 's/^RUDDER_WEBDAV_PASSWORD://p' /opt/rudder/etc/rudder-passwords.conf)
    ;;
  relay)
    password=$(jq -er '.DAVPASSWORD | strings' /var/rudder/cfengine-community/inputs/rudder.json)
    ;;
  *) exit 1 ;;
esac
[[ -n "$password" && "$password" != rudder && "$password" != *$'\n'* && "$password" != *$'\r'* ]] || exit 1
user=$2
case "$3" in
  check)
    # Read curl's quoted user option from stdin. Escape quotes and backslashes.
    printf '%s\n' "$user:$password" | sed 's/["\\]/\\&/g; s/^/user = "/; s/$/"/' |
      curl -q --config - --tlsv1.3 --proxy '' --insecure --silent --fail --output /dev/null \
        --upload-file /opt/rudder/etc/uuid.hive "https://localhost:$4/inventory-updates/uuid.hive"
    ;;
  update)
    htpasswd=$(command -v htpasswd || command -v htpasswd2)
    printf '%s\n' "$password" | "$htpasswd" -iB /opt/rudder/etc/htpasswd-webdav "$user"
    ;;
  *) exit 1 ;;
esac
