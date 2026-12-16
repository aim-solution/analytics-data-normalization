#!/bin/bash
# Launcher for macOS: opens ADN in this folder. Text shown to the user comes from `adn` itself.
cd "$(dirname "$0")" || exit 1
# Remove the "downloaded from the Internet" mark so Gatekeeper does not block ./adn
xattr -dr com.apple.quarantine . 2>/dev/null
chmod +x ./adn
export PATH="$PWD:$PATH"
./adn run
exec "${SHELL:-/bin/zsh}"
