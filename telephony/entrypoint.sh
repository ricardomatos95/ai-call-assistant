#!/bin/sh
# Fill the config templates from the environment, then run Asterisk in the foreground.
set -e
ETC="${ASTERISK_ETC:-/etc/asterisk}"
SRC="${CONF_SRC:-/opt/callagent/conf}"
: "${EXTERNAL_IP:?EXTERNAL_IP is not set (your Mac's LAN address)}"
: "${SIP_PASSWORD:?SIP_PASSWORD is not set}"
: "${AMI_SECRET:?AMI_SECRET is not set}"
for f in "$SRC"/*.conf; do
  envsubst '$EXTERNAL_IP $SIP_PASSWORD $AMI_SECRET' < "$f" > "$ETC/$(basename "$f")"
done
echo "callagent asterisk: external address $EXTERNAL_IP"
[ -n "$NO_EXEC" ] && exit 0
exec asterisk -f -c -vvv
