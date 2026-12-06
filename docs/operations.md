# Drift

## Tjenester og logs

| Server | systemd-enhed | Log |
|---|---|---|
| central | `whp-central-api` (uvicorn bag nginx), `postgresql`, `nginx` | `journalctl -u whp-central-api` |
| hosting | `whp-agent` (agent + driftsside i samme proces, bruger `whp-agent`) | `journalctl -u whp-agent` |
| web | `nginx`, `php8.5-fpm`, `mariadb`, `whp-nft` (staging-firewall) | `/srv/www/<id>/logs/` |
| mail | `postfix`, `dovecot`, `opendkim`, `php8.5-fpm` (Roundcube) | `journalctl -u postfix -u dovecot` |

Logs og fejltekster renses for tokens, adgangskoder og hashes (`whp.common.sanitize.scrub`), før de skrives
eller sendes til centralen.

## Driftsside (read-only)

Agenten viser en side med konti, tjenester, opgaver og de DNS-poster, der skal oprettes. Den lytter som standard
kun på `127.0.0.1:8790` (`agent.ops_page_listen`/`ops_page_port`). Adgang sker via en SSH-tunnel:

```bash
ssh -L 8790:127.0.0.1:8790 admin@vps2.example.net    # åbn derefter http://127.0.0.1:8790/
```

Siden læser agentens lokale tilstand og virker derfor også, når centralen er nede. Den viser ingen hemmeligheder.

## Administration (VPS 1)

```bash
sudo whpctl customer create --handle kunde1 --name "Kunde 1"
sudo whpctl domain add --customer kunde1 --name kunde1.example
sudo whpctl server token --name vps2 --roles web,mail --out /root/vps2.token
sudo whpctl wordpress assign --domain kunde1.example --server vps2 --env production --hostname www.kunde1.example --admin-email info@kunde1.example
sudo whpctl mail assign --domain kunde1.example --server vps2
sudo whpctl mailbox add info@kunde1.example --generate-password                # adgangskoden vises én gang
sudo whpctl service list            # status og seneste fejl pr. tjeneste
sudo whpctl task list --status failed
sudo whpctl task show <task-id>
sudo whpctl task retry <task-id>
sudo whpctl audit --limit 50
```

Alle kommandoer understøtter `--json`. Hver handling skrives i revisionsloggen med aktør (Unix-brugeren bag
`sudo`), tidspunkt, handling og resultat. Adgangskoder angives aldrig som argument: brug `--password-file` eller
`--generate-password`.

## Hemmeligheder

| Hvor | Indhold | Rettigheder |
|---|---|---|
| `/etc/whp/central.env` | Centralens miljø (DSN uden adgangskode – peer-auth via Unix-socket; ingen hemmeligheder) | 0640 root:whp |
| `/etc/whp/secrets/bootstrap-admin.token` | Engangstoken til første administrator (slettes efter brug) | 0600 root |
| `/var/lib/whp-agent/credential` | Agentens serveridentitet | 0600 whp-agent |
| `/var/lib/whp-agent/enroll.token` | Tilmeldingstoken (slettes efter tilmelding) | 0600 whp-agent |
| `/etc/whp/secrets/sites/<id>/` | DB-adgangskode, WP-admin, staging-adgang, salts | 0700/0600 root |
| `/etc/whp/secrets/roundcube-des.key` | Roundcube-nøgle | 0600 root |
| `/etc/opendkim/keys/<domæne>/` | DKIM-nøgler | 0600 opendkim |
| `/etc/dovecot/whp/passwd` | Postkasser (kun bcrypt-hashes) | 0640 root:dovecot |
| `/etc/postfix/whp/relay_passwd` | Relay-credentials (valgfrit) | 0600 root |
| GitHub Actions | Kun deploy-SSH-nøgle og known_hosts | Environment- eller repository-secrets |

Ingen hemmeligheder ligger i repoet, i eksempelkonfigurationer, i testdata eller i kommandoargumenter.
Konfigurationsvalideringen afviser inline-hemmeligheder (felter som `password`, `token` og `secret`).

## Konfigurationsændringer og genkørsel

Installerne kan køres igen: `install-hosting.sh --config /etc/whp/hosting.yml`. `--check` ændrer intet og
stopper ved konflikter med konfiguration, som installeren ikke ejer. Hver konfigurationsfil, installeren
eller helperen skriver, valideres før aktivering (`nginx -t`, `postfix check`, `doveconf -n`, `php-fpm8.5 -t`).
Fejler valideringen eller reload, gendannes den sidste fungerende version
(`/var/lib/whp/config-backup`, `/var/lib/whp/helper/last-known-good`), og tjenesten genindlæses.

## Rotation og tilbagekaldelse

- Agentens identitet roteres automatisk hver 30. dag. Brug `whpctl server revoke <navn>` ved kompromittering og
  derefter et nyt token.
- Udløbne/ubrugte tilmeldingstokens kan ikke bruges, og et token kan kun bruges én gang.

## Fejlsøgning

| Symptom | Se |
|---|---|
| Opgave `failed` | `whpctl task show <id>` (renset fejltekst), `journalctl -u whp-agent` på noden; ret årsagen og `whpctl task retry <id>` |
| Opgave står `pending` | Er noden online (`whpctl server list`, `last_seen`)? Har den rollen? Venter den på en afhængighed (maildomæne før postkasse)? |
| Agent `401` | Identiteten er tilbagekaldt eller ugyldig: nyt token og `systemctl restart whp-agent` |
| Udgående mail i kø | `postqueue -p`; preflight viser, om udgående 25 er blokeret; se [mail-dns.md](mail-dns.md) |

## Roundcube 1.6.11 og PHP 8.5

Ubuntu 26.04 leverer Roundcube 1.6.11 og PHP 8.5. PHP 8.5 indfører den indbyggede funktion `array_first()`, som
Roundcube 1.6.11 også definerer. Resultatet er en fatal fejl ("Cannot redeclare function array_first()"), og
webmail virker ikke. Mail-rollen omdøber derfor Roundcubes egen funktion ved hjælp af en idempotent
Ansible-`replace`. Semantikken er den samme. Rettelsen bør fjernes, når Ubuntu opdaterer pakken; installeren
springer den over, hvis funktionen ikke længere findes.

## Dovecot uden IPv6

Dovecots pakkescript fejler ved installation på værter uden IPv6 (standard-`listen = *, ::`). Installeren
holder tjenesterne stoppet under pakkeinstallationen og sætter `listen` ud fra, om IPv6 findes
(`/proc/net/if_inet6`).

## Backup før pilotdrift

**Backup og gendannelse er ikke en del af denne leverance, men skal være på plads og afprøvet, før der lægges
kunder i pilotdrift.** Minimum:

| Data | Placering | Forslag |
|---|---|---|
| Central database | PostgreSQL `whp` | `pg_dump -Fc` dagligt + før hver migrering |
| Central konfiguration og hemmeligheder | `/etc/whp`, `/var/lib/whp-central` | Krypteret kopi |
| WordPress-filer | `/srv/www/<id>` | Daglig filbackup (fx restic/borg) |
| WordPress-databaser | MariaDB, en database pr. instans | `mariadb-dump --single-transaction` pr. database |
| Mail | `/var/vmail`, `/etc/postfix/whp`, `/etc/dovecot/whp`, `/etc/opendkim` | Daglig filbackup |
| Nodehemmeligheder | `/etc/whp/secrets`, `/var/lib/whp/helper` | Krypteret kopi |

Backups lægges uden for den maskine, de tager backup af, og ikke på VPS 3. En gendannelse skal afprøves på en
frisk VPS før pilotdrift.
