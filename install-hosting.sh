#!/usr/bin/env bash
# Install or update the hosting part of the hosting platform on Ubuntu Server 26.04.
#   sudo ./install-hosting.sh --config hosting.yml [--check | --plan]
# See README.md and config/hosting.example.yml.
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/scripts/installer-lib.sh"
installer_main hosting "$@"
