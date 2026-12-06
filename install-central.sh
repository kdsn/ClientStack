#!/usr/bin/env bash
# Install or update the central part of the hosting platform on Ubuntu Server 26.04.
#   sudo ./install-central.sh --config central.yml [--check | --plan]
# See README.md and config/central.example.yml.
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/scripts/installer-lib.sh"
installer_main central "$@"
