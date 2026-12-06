"""Central logic against a real PostgreSQL database."""

import pytest
from conftest import BCRYPT_HASH

from whp.central import core


def _setup(conn):
    core.create_customer(conn, "test", "kunde1", "Kunde 1")
    core.add_domain(conn, "test", "kunde1", "kunde1.test")
    servers = {}
    for name, roles in (("vps2", ["web", "mail"]), ("vps3", ["web", "mail"]), ("webonly", ["web"])):
        tok = core.issue_enrollment_token(conn, "test", name, roles, 30)["token"]
        servers[name] = core.enroll(conn, tok, f"{name}.test", "dev", None)
    return servers


def _auth(conn, enrolled):
    return core.authenticate(conn, enrolled["credential"])


def test_enrollment_token_is_single_use_and_role_bound(pg):
    tok = core.issue_enrollment_token(pg, "test", "vps2", ["web"], 30)["token"]
    res = core.enroll(pg, tok, "vps2.test", "dev", None)
    assert res["roles"] == ["web"]
    with pytest.raises(core.Forbidden):
        core.enroll(pg, tok, "vps2.test", "dev", None)
    assert _auth(pg, res)["name"] == "vps2"
    assert core.authenticate(pg, "whp1.not-a-uuid.secret") is None
    assert core.authenticate(pg, res["credential"][:-2] + "xx") is None


def test_expired_token_is_refused(pg):
    tok = core.issue_enrollment_token(pg, "test", "vps9", ["mail"], 30)["token"]
    pg.execute("UPDATE enrollment_tokens SET expires_at = now() - interval '1 second'")
    pg.commit()
    with pytest.raises(core.Forbidden):
        core.enroll(pg, tok, None, None, None)


def test_rotation_and_revocation(pg):
    s = _setup(pg)
    srv = _auth(pg, s["vps2"])
    new = core.rotate_credential(pg, srv)
    # Old credential keeps working until the new one is used once.
    assert _auth(pg, s["vps2"]) is not None
    assert core.authenticate(pg, new)["name"] == "vps2"
    assert _auth(pg, s["vps2"]) is None
    core.revoke_server(pg, "test", "vps2")
    assert core.authenticate(pg, new) is None


def test_desired_change_and_task_are_stored_together_with_audit(pg):
    s = _setup(pg)
    res = core.assign_wordpress(pg, "test", domain="kunde1.test", server="vps2", environment="production",
                                hostname="www.kunde1.test", admin_email="admin@kunde1.test", site_title="K1",
                                tls_mode="selfsigned")
    rows = core.list_rows(pg, "SELECT s.id AS sid, t.id AS tid, t.server_id, t.customer_id, t.config_revision "
                              "FROM services s JOIN tasks t ON t.service_id = s.id")
    assert len(rows) == 1 and str(rows[0]["tid"]) == res["task_id"]
    assert str(rows[0]["server_id"]) == s["vps2"]["server_id"]
    actions = [r["action"] for r in core.list_rows(pg, "SELECT action FROM audit_log")]
    assert "wordpress.assign" in actions


def test_assignment_respects_roles(pg):
    _setup(pg)
    with pytest.raises(core.Conflict):
        core.assign_maildomain(pg, "test", domain="kunde1.test", server="webonly")
    # Failed assignment leaves nothing behind (single transaction).
    assert core.list_rows(pg, "SELECT * FROM services") == []


def test_node_only_sees_and_acknowledges_own_tasks(pg):
    s = _setup(pg)
    core.assign_wordpress(pg, "test", domain="kunde1.test", server="vps2", environment="production",
                          hostname="www.kunde1.test", admin_email="a@kunde1.test", site_title="K1",
                          tls_mode="selfsigned")
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps3")
    vps2, vps3 = _auth(pg, s["vps2"]), _auth(pg, s["vps3"])
    t2 = core.lease_tasks(pg, vps2, 10, 600)
    t3 = core.lease_tasks(pg, vps3, 10, 600)
    assert [t["type"] for t in t2] == ["wordpress.instance.ensure"]
    assert [t["type"] for t in t3] == ["mail.domain.ensure"]
    with pytest.raises(core.NotFound):
        core.report(pg, vps3, t2[0]["task_id"], status="succeeded", revision=1, error=None, result={},
                    lease_seconds=600)
    actions = core.list_rows(pg, "SELECT result FROM audit_log WHERE action='task.report'")
    assert actions == []  # audit of refusals is done by the API layer


def test_duplicate_delivery_and_report_are_idempotent(pg):
    s = _setup(pg)
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps2")
    srv = _auth(pg, s["vps2"])
    (task,) = core.lease_tasks(pg, srv, 10, 600)
    assert core.lease_tasks(pg, srv, 10, 600) == []  # leased, not handed out twice
    r1 = core.report(pg, srv, task["task_id"], status="succeeded", revision=1, error=None,
                     result={"dns_records": [{"type": "TXT"}], "password": "x"}, lease_seconds=600)
    r2 = core.report(pg, srv, task["task_id"], status="succeeded", revision=1, error=None, result={},
                     lease_seconds=600)
    assert r1 == {"accepted": True} and r2["duplicate"]
    svc = core.list_rows(pg, "SELECT status, applied_revision FROM services")[0]
    assert svc == {"status": "active", "applied_revision": 1}
    stored = core.list_rows(pg, "SELECT result FROM tasks")[0]["result"]
    assert "password" not in stored


def test_expired_lease_is_redelivered_same_task_id(pg):
    s = _setup(pg)
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps2")
    srv = _auth(pg, s["vps2"])
    (first,) = core.lease_tasks(pg, srv, 10, 600)
    pg.execute("UPDATE tasks SET lease_expires_at = now() - interval '1 second'")
    pg.commit()
    (again,) = core.lease_tasks(pg, srv, 10, 600)
    assert again["task_id"] == first["task_id"] and again["attempt"] == 2


def test_stale_revision_is_superseded_and_rejected(pg):
    s = _setup(pg)
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps2")
    srv = _auth(pg, s["vps2"])
    (t1,) = core.lease_tasks(pg, srv, 10, 600)
    core.report(pg, srv, t1["task_id"], status="succeeded", revision=1, error=None, result={}, lease_seconds=600)
    core.add_mailbox(pg, "test", address="info@kunde1.test", password_hash=BCRYPT_HASH)
    (mb1,) = core.lease_tasks(pg, srv, 10, 600)
    res = core.set_mailbox_password(pg, "test", address="info@kunde1.test", password_hash=BCRYPT_HASH)
    assert res["revision"] == 2
    # The old revision is superseded; a late report for it changes nothing.
    assert core.report(pg, srv, mb1["task_id"], status="succeeded", revision=1, error=None, result={},
                       lease_seconds=600) == {"accepted": False, "superseded": True}
    with pytest.raises(core.Conflict):
        core.report(pg, srv, res["task_id"], status="succeeded", revision=1, error=None, result={},
                    lease_seconds=600)
    (mb2,) = core.lease_tasks(pg, srv, 10, 600)
    assert mb2["revision"] == 2


def test_mailbox_waits_for_maildomain_dependency(pg):
    s = _setup(pg)
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps2")
    core.add_mailbox(pg, "test", address="info@kunde1.test", password_hash=BCRYPT_HASH)
    srv = _auth(pg, s["vps2"])
    leased = core.lease_tasks(pg, srv, 10, 600)
    assert [t["type"] for t in leased] == ["mail.domain.ensure"]
    core.report(pg, srv, leased[0]["task_id"], status="succeeded", revision=1, error=None, result={},
                lease_seconds=600)
    assert [t["type"] for t in core.lease_tasks(pg, srv, 10, 600)] == ["mail.mailbox.ensure"]


def test_failed_task_shows_error_and_can_be_retried(pg):
    s = _setup(pg)
    core.assign_maildomain(pg, "test", domain="kunde1.test", server="vps2")
    srv = _auth(pg, s["vps2"])
    (t,) = core.lease_tasks(pg, srv, 10, 600)
    core.report(pg, srv, t["task_id"], status="failed", revision=1,
                error="postfix check failed password=hunter2", result=None, lease_seconds=600)
    svc = core.list_rows(pg, "SELECT status, last_error FROM services")[0]
    assert svc["status"] == "error" and "hunter2" not in svc["last_error"]
    core.retry_task(pg, "test", t["task_id"])
    (again,) = core.lease_tasks(pg, srv, 10, 600)
    assert again["task_id"] == t["task_id"]


def test_staging_shares_site_id_but_has_own_identity(pg):
    _setup(pg)
    p = core.assign_wordpress(pg, "test", domain="kunde1.test", server="vps2", environment="production",
                              hostname="www.kunde1.test", admin_email="a@kunde1.test", site_title="K1",
                              tls_mode="selfsigned")
    st = core.assign_wordpress(pg, "test", domain="kunde1.test", server="vps3", environment="staging",
                               hostname="staging.kunde1.test", admin_email="a@kunde1.test", site_title="K1",
                               tls_mode="selfsigned")
    assert p["site_id"] == st["site_id"] and p["service_id"] != st["service_id"]
    with pytest.raises(core.Conflict):
        core.assign_wordpress(pg, "test", domain="kunde1.test", server="vps2", environment="staging",
                              hostname="staging2.kunde1.test", admin_email="a@kunde1.test", site_title="K1")


def test_first_admin_bootstrap_is_one_time(pg):
    token = core.set_bootstrap_token(pg)
    assert token and core.set_bootstrap_token(pg) is None
    with pytest.raises(core.Forbidden):
        core.create_first_admin(pg, "wrong", "alice", "x", "test")
    core.create_first_admin(pg, token, "alice", "x", "test")
    with pytest.raises(core.Forbidden):
        core.create_first_admin(pg, token, "bob", "x", "test")
    assert core.set_bootstrap_token(pg) is None
