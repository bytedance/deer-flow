#!/bin/bash
set -eu
args=()
for port in {18100..18108}; do
    args+=(-L "127.0.0.1:$port:127.0.0.1:$port")
done
exec ssh.exe -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -N "${args[@]}" dcu2
