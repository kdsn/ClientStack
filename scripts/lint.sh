#!/usr/bin/env bash
# Static checks: shell, YAML, Ansible, Python. Run in CI and locally.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "== shellcheck"; shellcheck -S warning -x install-*.sh scripts/*.sh scripts/whp-deploy tests/e2e/*.sh \
  ansible/roles/web/templates/whp-mailsink
echo "== yamllint"; yamllint -s -d '{extends: default, rules: {line-length: {max: 260}, document-start: disable, truthy: {check-keys: false}, comments: {min-spaces-from-content: 1}, braces: {max-spaces-inside: 1}}}' \
  .github ansible config inventory tests/e2e/*.yml
echo "== ansible syntax"; (cd ansible && for p in central.yml hosting.yml; do
  ANSIBLE_CONFIG=ansible.cfg ansible-playbook -i localhost, --syntax-check "$p" -e '{"whp":{}}' -e whp_release=x -e whp_release_dir=/tmp -e whp_config_file=/tmp/x >/dev/null; done)
echo "== pyflakes"; python3 -m pyflakes src tests
echo "== example configs"; PYTHONPATH=src python3 -m whp.common.config central config/central.example.yml
for f in config/hosting*.example.yml; do PYTHONPATH=src python3 -m whp.common.config hosting "$f"; done
echo "lint ok"
