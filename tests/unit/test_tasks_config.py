import glob
import os

import pytest
from conftest import BCRYPT_HASH, ROOT

from whp.common import config, tasks
from whp.common.sanitize import scrub

UUID1 = "11111111-1111-4111-8111-111111111111"
UUID2 = "22222222-2222-4222-8222-222222222222"


def wp_payload(**kw):
    p = {"instance_id": UUID1, "site_id": UUID2, "customer_id": UUID2, "customer_handle": "kunde1",
         "domain": "kunde1.test", "environment": "production", "hostname": "www.kunde1.test",
         "admin_email": "a@kunde1.test", "site_title": "Kunde 1", "tls_mode": "selfsigned"}
    p.update(kw)
    return p


def test_valid_wordpress_payload():
    assert tasks.validate_payload("wordpress.instance.ensure", 1, wp_payload())["hostname"] == "www.kunde1.test"


@pytest.mark.parametrize("bad", [
    {"environment": "dev"},
    {"hostname": "evil.example.com"},
    {"hostname": "../../etc"},
    {"instance_id": "1; rm -rf /"},
    {"site_title": "<script>"},
    {"customer_handle": "Root"},
    {"extra": 1},
])
def test_invalid_wordpress_payloads(bad):
    with pytest.raises(tasks.ValidationError):
        tasks.validate_payload("wordpress.instance.ensure", 1, wp_payload(**bad))


def test_unknown_type_and_version():
    with pytest.raises(tasks.ValidationError):
        tasks.validate_payload("shell.exec", 1, {})
    with pytest.raises(tasks.ValidationError):
        tasks.validate_payload("wordpress.instance.ensure", 2, wp_payload())


def test_mailbox_hash_is_redacted():
    p = {"mailbox_id": UUID1, "maildomain_id": UUID2, "customer_id": UUID2, "customer_handle": "kunde1",
         "domain": "kunde1.test", "local_part": "info", "password_hash": BCRYPT_HASH}
    tasks.validate_payload("mail.mailbox.ensure", 1, p)
    assert tasks.redact("mail.mailbox.ensure", p)["password_hash"] == "***"
    with pytest.raises(tasks.ValidationError):
        tasks.validate_payload("mail.mailbox.ensure", 1, dict(p, password_hash="plaintext"))


def test_scrub_removes_secrets():
    s = scrub("token=abc password: hunter2 whp1.1234.secret IDENTIFIED BY 'pw'")
    for secret in ("abc", "hunter2", "secret", "'pw'"):
        assert secret not in s


@pytest.mark.parametrize("path", sorted(glob.glob(os.path.join(ROOT, "config", "*.example.yml"))))
def test_example_configs_are_valid(path):
    kind = "central" if os.path.basename(path).startswith("central") else "hosting"
    config.load(kind, path)


def test_hosting_config_rejects_inline_secret_and_bad_roles():
    with pytest.raises(config.ConfigError) as e:
        config.validate_hosting({
            "node": {"name": "vps2", "hostname": "vps2.example.net", "roles": ["web", "dns"]},
            "central": {"url": "http://central", "token": "x"},
        })
    msg = str(e.value)
    assert "node.roles" in msg and "central.url" in msg and "central.token" in msg


def test_relay_requires_credentials_file():
    with pytest.raises(config.ConfigError) as e:
        config.validate_hosting({
            "node": {"name": "vps2", "hostname": "vps2.example.net", "roles": "mail"},
            "central": {"url": "https://central.example.net"},
            "mail": {"hostname": "mail.example.net", "webmail_hostname": "webmail.example.net",
                     },
            "outbound": {"mode": "relay", "relay_host": "smtp.example.net"},
        })
    assert "relay_credentials_file" in str(e.value)
