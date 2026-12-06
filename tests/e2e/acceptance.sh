# shellcheck shell=bash disable=SC2016,SC2034
# Sourced by run.sh: the acceptance test from the task description, run on
# three isolated Ubuntu 26.04 systemd containers. External DNS, Let's Encrypt
# and Internet mail are out of reach here and are tested separately
# (docs/acceptance.md).

ctl() { on vps1 "whpctl $*"; }
svc_id() {  # svc_id kind name  -> service id from the central
  on vps1 "whpctl --json service list" | python3 -c "import json,sys; print(next(s['id'] for s in json.load(sys.stdin) if s['kind']=='$1' and s['name']=='$2'))"
}
site_user() { echo "wp$(echo "$1" | tr -d - | cut -c1-12)"; }
task_field() {  # task_field service_id field
  on vps1 "whpctl --json task list --limit 500" | python3 -c "import json,sys; print(next(str(t['$2']) for t in json.load(sys.stdin) if t['service_id']=='$1'))"
}
newpass() { python3 -c 'import secrets; print(secrets.token_urlsafe(18))'; }
enroll_token() {  # enroll_token node roles
  on vps1 "whpctl server token --name $1 --roles $2 --out /root/$1.token >/dev/null && cat /root/$1.token && rm /root/$1.token" \
    | on "$1" "umask 077; cat > /root/whp-enroll.token"
  on vps1 "cat /etc/whp/tls/central.crt" | on "$1" "mkdir -p /etc/whp; cat > /etc/whp/central-ca.pem"
}

# ---------------------------------------------------------------------------
say "1a. central (VPS 1)"
check "central --check passes and changes nothing" vps1 \
  "cd /root/whp-$REL && ./install-central.sh --config /root/central.yml --check >/root/check.log && ! test -e /etc/whp/installed-central && ! command -v psql"
check "install-central.sh" vps1 "cd /root/whp-$REL && ./install-central.sh --config /root/central.yml >/root/install.log 2>&1 || { tail -30 /root/install.log; false; }"
check "central API healthy over HTTPS" vps1 "curl -fsS --cacert /etc/whp/tls/central.crt https://central.whp.test/healthz | grep -q '\"ok\"'"
check "PostgreSQL has no TCP listener" vps1 "! ss -Hltn | grep -q ':5432'"
check "API process bound to loopback only" vps1 "ss -Hltn | grep ':8710' | grep -q 127.0.0.1"
check "first administrator via one-time token" vps1 "whpctl admin init --username admin --generate-password >/root/admin.txt && ! test -e /etc/whp/secrets/bootstrap-admin.token"
check_fails "bootstrap cannot be repeated" vps1 "echo whpb_x > /tmp/t; whpctl admin init --username admin2 --token-file /tmp/t --generate-password"
# vps1 stands in for an Internet MX so the outbound port 25 preflight passes.
on vps1 "systemd-run --unit=fake-mx python3 /root/fake-mx.py" >/dev/null

say "1b. hosting nodes (VPS 2 and VPS 3)"
for n in vps2 vps3; do
  enroll_token $n web,mail
  check "$n --check passes" $n "cd /root/whp-$REL && ./install-hosting.sh --config /root/hosting.yml --check >/root/check.log || { cat /root/check.log; false; }"
  check "install-hosting.sh on $n" $n "cd /root/whp-$REL && ./install-hosting.sh --config /root/hosting.yml >/root/install.log 2>&1 || { tail -30 /root/install.log; false; }"
  check "$n enrolled; token file removed" $n "test -s /var/lib/whp-agent/credential && ! test -e /root/whp-enroll.token && ! test -e /var/lib/whp-agent/enroll.token"
done
check "preflight explains a blocked outbound port 25 and offers relay" vps2 \
  "sed 's/probe_host: .*/probe_host: smtp-blocked.whp.test/' /root/hosting.yml > /tmp/blocked.yml && cd /root/whp-$REL &&
   ! ./install-hosting.sh --config /tmp/blocked.yml --check > /tmp/blocked.out 2>&1 && grep -q 'outbound.mode: relay' /tmp/blocked.out"
for h in vps1 vps2 vps3; do
  check "$h runs release $REL" $h "grep -qx '$REL' /opt/whp/current/RELEASE"
done
check "central lists vps2 and vps3 with roles" vps1 "whpctl server list | grep -E '^vps2 +mail,web +active' && whpctl server list | grep -E '^vps3 +mail,web +active'"
check "agent ops page answers locally" vps2 "curl -fsS http://127.0.0.1:8790/ | grep -q 'Node vps2'"
check_fails "agent ops page is not reachable from the network" vps1 "curl -fsS --max-time 3 http://vps2.whp.test:8790/"

say "1c. test domain: WordPress on vps2, mail on vps3"
PW1=$(newpass); on vps1 "umask 077; echo '$PW1' > /root/info.pass"
check "customer, domain and assignments" vps1 "
  whpctl customer create --handle kunde1 --name 'Testkunde 1' >/dev/null &&
  whpctl domain add --customer kunde1 --name kunde1.test >/dev/null &&
  whpctl wordpress assign --domain kunde1.test --server vps2 --env production --hostname www.kunde1.test \
      --admin-email admin@kunde1.test --title 'Kunde 1' --tls selfsigned >/dev/null &&
  whpctl mail assign --domain kunde1.test --server vps3 >/dev/null &&
  whpctl mailbox add info@kunde1.test --password-file /root/info.pass >/dev/null"
check_fails "mail cannot be assigned to a node without the mail role" vps1 \
  "whpctl domain add --customer kunde1 --name other.test >/dev/null; whpctl mail assign --domain other.test --server vps9"
check "all tasks completed" vps1 "/root/wait-tasks.sh 180 && ! whpctl task list | grep -Eq 'failed|rejected'"
check "WordPress answers over HTTPS" vps1 "curl -fsSk https://www.kunde1.test/ | grep -q '<title>Kunde 1'"
check "HTTP redirects to HTTPS" vps1 "curl -sI http://www.kunde1.test/ | grep -q '301'"
check "WordPress admin login page" vps1 "curl -fsSk https://www.kunde1.test/wp-login.php | grep -q user_login"
check "SMTP 587/465, IMAP 143/993, POP3 110/995 on vps3" vps1 \
  "python3 /root/client.py mail mail.vps3.whp.test info@kunde1.test /root/info.pass --send-to info@kunde1.test --subject e2e-submission --expect-subject e2e-submission"
check "messages are DKIM-signed" vps3 "grep -rlq '^DKIM-Signature: .*d=kunde1.test; s=whp' /var/vmail/kunde1.test/info/Maildir/"
check "Roundcube login" vps1 "python3 /root/client.py webmail https://webmail.vps3.whp.test/ info@kunde1.test /root/info.pass"
check "server-to-server SMTP: mail from vps2 delivered to vps3 on port 25" vps2 \
  "printf 'Subject: e2e-mx\n\nfrom vps2\n' | sendmail -f wordpress@www.kunde1.test info@kunde1.test"
check "  ... arrived in the mailbox on vps3" vps1 \
  "python3 /root/client.py mail mail.vps3.whp.test info@kunde1.test /root/info.pass --expect-subject e2e-mx"
check "open relay refused on port 25" vps1 \
  "python3 -c \"import smtplib,sys; s=smtplib.SMTP('mail.vps3.whp.test',25); s.ehlo('x.test'); c,_=s.docmd('MAIL FROM:<a@x.test>'); c,m=s.docmd('RCPT TO:<victim@example.org>'); sys.exit(0 if c>=500 else 1)\""
check "DNS records for MX/SPF/DKIM/DMARC reported" vps1 \
  "whpctl task show $(task_field "$(svc_id maildomain kunde1.test)" id) | grep -q '_dmarc.kunde1.test'"

# ---------------------------------------------------------------------------
say "2. second customer on the same nodes; isolation"
PW2=$(newpass); on vps1 "umask 077; echo '$PW2' > /root/post.pass"
check "customer kunde2 assigned" vps1 "
  whpctl customer create --handle kunde2 --name 'Testkunde 2' >/dev/null &&
  whpctl domain add --customer kunde2 --name kunde2.test >/dev/null &&
  whpctl mail assign --domain kunde2.test --server vps3 >/dev/null &&
  whpctl mailbox add post@kunde2.test --password-file /root/post.pass >/dev/null"

say "3a. interrupted provisioning (agent killed mid-task)"
on vps1 "whpctl wordpress assign --domain kunde2.test --server vps2 --env production --hostname www.kunde2.test --admin-email admin@kunde2.test --title 'Kunde 2' --tls selfsigned" >/dev/null
if wait_for 90 vps2 "pgrep -f 'whp-helper run wordpress' >/dev/null && test \$(mariadb -Nse 'show databases' | grep -c '^wp_') -ge 2"; then
  on vps2 "systemctl kill -s KILL whp-agent" && pass "agent and helper killed while provisioning www.kunde2.test"
else
  fail "could not catch the helper mid-run"
fi
check "re-delivered after the lease expired and completed" vps1 "/root/wait-tasks.sh 240 && whpctl service list | grep www.kunde2.test | grep -q active"
K2=$(svc_id wordpress www.kunde2.test); K1=$(svc_id wordpress www.kunde1.test)
check "  ... in more than one attempt, without duplicates" vps1 "test $(task_field "$K2" attempts) -ge 2"
check "  ... one database, one vhost, one pool for the instance" vps2 \
  "test \$(mariadb -Nse \"show databases like 'wp_$(echo $K2 | tr -d - | cut -c1-12)'\" | wc -l) = 1 && test \$(ls /etc/nginx/sites-enabled | grep -c $K2) = 1 && test \$(ls /etc/php/8.5/fpm/pool.d | grep -c $(echo $K2 | tr -d - | cut -c1-12)) = 1"
check "www.kunde2.test answers over HTTPS" vps1 "curl -fsSk https://www.kunde2.test/ | grep -q '<title>Kunde 2'"

U1=$(site_user "$K1"); U2=$(site_user "$K2")
check_fails "kunde1's PHP identity cannot list kunde2's files" vps2 "runuser -u $U1 -- ls /srv/www/$K2/htdocs"
check_fails "kunde1's PHP identity cannot read kunde2's wp-config.php" vps2 "runuser -u $U1 -- cat /srv/www/$K2/htdocs/wp-config.php"
check_fails "nginx (www-data) cannot read wp-config.php" vps2 "runuser -u www-data -- cat /srv/www/$K1/htdocs/wp-config.php"
check_fails "kunde1's PHP identity cannot read mail or secrets" vps2 "runuser -u $U1 -- ls /var/vmail /etc/whp/secrets"
check "kunde1's database user sees only its own database" vps2 \
  "printf '[client]\nuser=wp_${U1#wp}\npassword=%s\n' \"\$(cat /etc/whp/secrets/sites/$K1/db.pass)\" > /root/k1.cnf && chmod 600 /root/k1.cnf &&
   test \"\$(mariadb --defaults-extra-file=/root/k1.cnf -Nse 'show databases' | grep -c '^wp_')\" = 1"
check_fails "kunde1's database user cannot open kunde2's database" vps2 \
  "mariadb --defaults-extra-file=/root/k1.cnf -e 'use wp_${U2#wp}; show tables'"
check "kunde2's password does not open kunde1's mailbox" vps1 \
  "python3 /root/client.py login-fails mail.vps3.whp.test info@kunde1.test /root/post.pass"
check "kunde2's mailbox works" vps1 "python3 /root/client.py mail mail.vps3.whp.test post@kunde2.test /root/post.pass >/dev/null"
check "kunde2 cannot send as kunde1" vps1 "python3 /root/client.py sender-mismatch mail.vps3.whp.test post@kunde2.test /root/post.pass info@kunde1.test"
check_fails "maildirs are closed to other system users" vps3 "runuser -u nobody -- ls /var/vmail/kunde1.test"

say "2b. a node can only fetch and acknowledge its own tasks"
T_VPS2=$(task_field "$K1" id)
check "vps3's credential cannot acknowledge vps2's task (404)" vps3 \
  "code=\$(curl -s -o /dev/null -w '%{http_code}' --cacert /etc/whp/central-ca.pem -H \"Authorization: Bearer \$(cat /var/lib/whp-agent/credential)\" -H 'Content-Type: application/json' \
     -d '{\"status\":\"succeeded\",\"revision\":1}' https://central.whp.test/api/v1/agent/tasks/$T_VPS2/report); test \"\$code\" = 404"
check "vps3's lease never returns vps2's tasks" vps3 \
  "curl -fsS --cacert /etc/whp/central-ca.pem -H \"Authorization: Bearer \$(cat /var/lib/whp-agent/credential)\" -H 'Content-Type: application/json' -d '{\"max\":20}' \
     https://central.whp.test/api/v1/agent/tasks/lease > /tmp/lease.json && ! grep -q '$T_VPS2' /tmp/lease.json"
check "invalid credential is refused (401)" vps3 \
  "test \$(curl -s -o /dev/null -w '%{http_code}' --cacert /etc/whp/central-ca.pem -H 'Authorization: Bearer whp1.00000000-0000-4000-8000-000000000000.x' -X POST https://central.whp.test/api/v1/agent/tasks/lease -H 'Content-Type: application/json' -d '{}') = 401"
check "the refused acknowledgement is in the audit log" vps1 "whpctl audit --limit 30 | grep task.report | grep -q refused"

# ---------------------------------------------------------------------------
say "3b. re-running both installers keeps data and identities"
on vps2 "sha256sum /var/lib/whp-agent/credential /etc/whp/secrets/sites/*/db.pass > /root/before.sum"
check "install-central.sh re-run" vps1 "cd /root/whp-$REL && ./install-central.sh --config /root/central.yml >/root/install2.log 2>&1 || { tail -30 /root/install2.log; false; }"
check "install-hosting.sh re-run on vps2" vps2 "cd /root/whp-$REL && ./install-hosting.sh --config /root/hosting.yml >/root/install2.log 2>&1 || { tail -30 /root/install2.log; false; }"
check "  ... agent identity and site secrets unchanged" vps2 "sha256sum -c --quiet /root/before.sum"
check "  ... customers, services and admin intact" vps1 "whpctl customer list | grep -q kunde2 && test \$(whpctl --json service list | grep -c '\"active\"') -ge 6"
check "  ... sites still answer" vps1 "curl -fsSk https://www.kunde1.test/ | grep -q 'Kunde 1' && curl -fsSk https://www.kunde2.test/ | grep -q 'Kunde 2'"

say "3c. repeated delivery of a completed task (lost acknowledgement)"
MB=$(svc_id mailbox info@kunde1.test); TMB=$(task_field "$MB" id)
on vps1 "runuser -u postgres -- psql -q whp -c \"UPDATE tasks SET status='leased', lease_expires_at=now()-interval '1 second' WHERE id='$TMB'\""
check "re-delivered task is confirmed without being re-applied" vps1 "/root/wait-tasks.sh 60 && test \$(whpctl --json task list --limit 500 | python3 -c \"import json,sys; print(next(t['status'] for t in json.load(sys.stdin) if t['id']=='$TMB'))\") = succeeded"
check "  ... the agent recognised it" vps3 "journalctl -u whp-agent --no-pager | grep -q 'already completed locally'"
check "  ... still exactly one mailbox entry" vps3 "test \$(grep -c '^info@kunde1.test:' /etc/dovecot/whp/passwd) = 1"
check "service resync re-applies idempotently" vps1 "whpctl service resync $K1 >/dev/null && /root/wait-tasks.sh 120 && whpctl service list | grep www.kunde1.test | grep -q ' 2 *2 *active'"

say "3d. stale revision is rejected"
on vps3 "systemctl stop whp-agent"
on vps1 "whpctl mailbox set-password post@kunde2.test --generate-password >/dev/null; whpctl mailbox set-password post@kunde2.test --password-file /root/post.pass >/dev/null"
check "only the newest revision is delivered; the older one is superseded" vps1 \
  "whpctl task list --limit 500 | grep mail.mailbox.ensure | grep -q superseded"

say "3e. central outage: hosted services keep working"
on vps1 "whpctl mailbox add pending@kunde2.test --generate-password >/dev/null"
docker stop -t 20 vps1 >/dev/null && pass "central (vps1) stopped with tasks pending"
on vps3 "systemctl start whp-agent"
sleep 8
check "WordPress on vps2 still answers" vps2 "curl -fsSk --resolve www.kunde1.test:443:127.0.0.1 https://www.kunde1.test/ | grep -q 'Kunde 1'"
on vps3 "cat > /root/post.pass" < <(echo "$PW2")
check "  ... mailbox login and submission on vps3" vps3 "python3 - <<'PY'
import imaplib, smtplib, ssl
c=ssl.create_default_context(); c.check_hostname=False; c.verify_mode=ssl.CERT_NONE
p=open('/root/post.pass').read().strip()
i=imaplib.IMAP4_SSL('127.0.0.1',993,ssl_context=c); i.login('post@kunde2.test',p); i.logout()
s=smtplib.SMTP('127.0.0.1',587); s.starttls(context=c); s.login('post@kunde2.test',p); s.quit()
PY"
check "  ... webmail answers on vps3" vps3 "curl -fsSk --resolve webmail.vps3.whp.test:443:127.0.0.1 https://webmail.vps3.whp.test/ | grep -q Webmail"
check "  ... ops page shows the central as unreachable" vps3 "curl -fsS http://127.0.0.1:8790/healthz | grep -q unreachable"
docker start vps1 >/dev/null
wait_for 60 vps1 "curl -fsS --cacert /etc/whp/tls/central.crt https://central.whp.test/healthz" && pass "central restarted"
check "pending tasks complete after the restart" vps1 "/root/wait-tasks.sh 120 && whpctl service list | grep pending@kunde2.test | grep -q active"
check "  ... exactly once" vps3 "test \$(grep -c '^pending@kunde2.test:' /etc/dovecot/whp/passwd) = 1"
check "  ... and the newest password revision is active" vps1 "python3 /root/client.py mail mail.vps3.whp.test post@kunde2.test /root/post.pass >/dev/null"

# ---------------------------------------------------------------------------
say "4. staging instance for the test domain (on vps3)"
check "staging assigned" vps1 "whpctl wordpress assign --domain kunde1.test --server vps3 --env staging --hostname staging.kunde1.test --admin-email admin@kunde1.test --title 'Kunde 1 staging' --tls selfsigned >/dev/null && /root/wait-tasks.sh 180"
ST=$(svc_id wordpress staging.kunde1.test); UST=$(site_user "$ST")
check "staging shares the site id but has its own instance id" vps1 \
  "whpctl --json service list >/dev/null && runuser -u postgres -- psql -Atq whp -c \"select count(distinct site_id)=1 and count(distinct id)=2 from services where kind='wordpress' and hostname in ('www.kunde1.test','staging.kunde1.test')\" | grep -q t"
check "staging requires authentication (401)" vps1 "test \$(curl -sk -o /dev/null -w '%{http_code}' https://staging.kunde1.test/) = 401"
check "staging with credentials: 200 and noindex header" vps3 \
  "curl -sk -D - -o /dev/null -u \"staging:\$(cat /etc/whp/secrets/sites/$ST/staging-access.pass)\" --resolve staging.kunde1.test:443:127.0.0.1 https://staging.kunde1.test/ | tr -d '\r' | grep -qi '^x-robots-tag: noindex'"
check "robots.txt disallows everything" vps1 "curl -sk https://staging.kunde1.test/robots.txt | grep -q 'Disallow: /'"
check "WordPress search engine visibility is off" vps3 "runuser -u $UST -- env HOME=/srv/www/$ST/tmp wp --path=/srv/www/$ST/htdocs option get blog_public | grep -qx 0"
check "staging has its own database and database user" vps3 "grep -q \"DB_NAME', 'wp_${UST#wp}'\" /srv/www/$ST/htdocs/wp-config.php && ! grep -q \"wp_${U1#wp}\" /srv/www/$ST/htdocs/wp-config.php"
check "wp_mail() in staging (PHP-FPM) is captured locally" vps3 \
  "printf '%s\\n' '<?php require __DIR__.\"/wp-load.php\"; echo wp_mail(\"real.person@example.org\",\"staging-test\",\"x\") ? \"sent\" : \"failed\";' > /srv/www/$ST/htdocs/whp-mailtest.php &&
   chown $UST:$UST /srv/www/$ST/htdocs/whp-mailtest.php &&
   curl -sk -u \"staging:\$(cat /etc/whp/secrets/sites/$ST/staging-access.pass)\" --resolve staging.kunde1.test:443:127.0.0.1 https://staging.kunde1.test/whp-mailtest.php | grep -q sent &&
   rm /srv/www/$ST/htdocs/whp-mailtest.php && grep -lq real.person@example.org /srv/www/$ST/mailsink/*.eml"
check_fails "staging identity cannot submit through sendmail (WP-CLI, cron)" vps3 \
  "printf 'Subject: x\\n\\nx\\n' | runuser -u $UST -- /usr/sbin/sendmail real.person@example.org"
check "  ... no staging mail reached Postfix" vps3 "! journalctl -u postfix --no-pager --since -10min | grep -q real.person@example.org"
check_fails "staging PHP identity cannot open SMTP connections (nftables)" vps3 \
  "runuser -u $UST -- python3 -c 'import socket; socket.create_connection((\"mail.vps2.whp.test\",25),timeout=5)'"
check "a production identity can (the block is per staging identity)" vps3 \
  "runuser -u nobody -- python3 -c 'import socket; socket.create_connection((\"mail.vps2.whp.test\",25),timeout=5)'"

say "4b. VPS 3 offline: VPS 1 and VPS 2 keep working"
docker stop -t 20 vps3 >/dev/null && pass "vps3 stopped (its test resources are disconnected)"
check "central healthy" vps1 "curl -fsS --cacert /etc/whp/tls/central.crt https://central.whp.test/healthz | grep -q ok"
check "WordPress on vps2 healthy" vps1 "curl -fsSk https://www.kunde1.test/ | grep -q 'Kunde 1'"
check "webmail on vps2 healthy" vps1 "curl -fsSk https://webmail.vps2.whp.test/ | grep -q Webmail"
check "vps3 revoked on the central" vps1 "whpctl server revoke vps3 && whpctl server list | grep -E '^vps3 .*revoked'"
check "vps2 still receives and completes new tasks" vps1 "whpctl service resync $K2 >/dev/null && /root/wait-tasks.sh 120 && whpctl service list | grep www.kunde2.test | grep -q active"

say "result"
printf '%s passed, %s failed\n' "$PASSED" "$FAILED"
[[ $FAILED == 0 ]]
