#!/bin/sh
# Fill in secrets at start. The variable list keeps dialplan ${...} untouched.
set -eu
: "${AMI_SECRET:?}" "${SIP_PASSWORD:?}" "${AGENT_ADDRESS:?}" "${EXTERNAL_IP:?}"
for file in /config/*.conf; do
    envsubst '${AMI_SECRET} ${SIP_PASSWORD} ${AGENT_ADDRESS} ${EXTERNAL_IP}' \
        < "$file" > "/etc/asterisk/$(basename "$file")"
done
exec asterisk -f
