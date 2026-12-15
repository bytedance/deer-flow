#!/bin/sh
set -eu
# Host default ACLs can hide Docker-created mount parents and the MCP config from gem.
chmod 755 /mnt /mnt/user-data /mnt/skills
install -o "${USER_UID:-1000}" -m 600 /dev/null /opt/gem/mcp-hub.json
exec /opt/gem/run.sh "$@"
