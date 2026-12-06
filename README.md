# ClientStack – WordPress-hostingplatform med auto-installere

To installere til en hostingplatform med WordPress, databaser og mail på **Ubuntu Server 26.04 LTS**:

| Installer | Rolle | Indhold |
|---|---|---|
| `./install-central.sh --config central.yml` | Central administration (VPS 1, `app.clientstack.dk`) | Central API, PostgreSQL 18 (kun Unix-socket), migreringer, HTTPS via nginx, systemd, administrations-CLI `whpctl` |
| `./install-hosting.sh --config hosting.yml` | Hostingnode (VPS 2, VPS 3) med rollerne `web`, `mail` eller `web,mail` | Agent (systemd, uden root), skrivebeskyttet driftsside, Nginx, PHP-FPM 8.5, MariaDB 11.8, WP-CLI, Postfix 3.10, Dovecot 2.4, OpenDKIM, Roundcube 1.6 |

Centralen ejer kunder, domæner, servere og placering af tjenester. Hver hostingnode har en agent, der selv
forbinder udgående over HTTPS, henter sine opgaver og udfører dem lokalt. Web og mail for samme domæne kan ligge
på hver sin node. Sites og mail kører kun på lokal konfiguration og fortsætter, når centralen er nede.

Afgrænsning: Leverancen omfatter installere, tilmelding og tre provisioneringshandlinger: WordPress-instans
(`production`/`staging`), maildomæne og postkasse. Kundeportal, fakturering, automatisk betaling,
adgangskodeskift fra portal og automatisk login kan bygges ovenpå. **Backup og gendannelse skal være på plads
før pilotdrift** (se [docs/operations.md](docs/operations.md#backup-før-pilotdrift)).

## Applikationsstack

Én dokumenteret stack, udelukkende fra Ubuntu 26.04-arkivet (ingen pip/npm på serverne):

- **Central:** Python 3.14, FastAPI 0.118 + Uvicorn 0.38, psycopg 3.3, PostgreSQL 18 og nginx 1.28 (TLS).
- **Agent:** Python 3.14, kun standardbiblioteket. Privilegerede handlinger går gennem én root-helper via sudo.
- **Installation:** Ansible-core 2.20 (deklarativt). `install-*.sh` er tynde Bash-indgangspunkter.
- **Låste upstream-artefakter med checksum:** WordPress 7.1.5 (sha256) og WP-CLI-phar (sha256). Ubuntu pakker ikke WP-CLI.

Versionerne og konfigurationsformaterne er valideret på et rigtigt Ubuntu 26.04.1-image. Nævneværdigt:
Dovecot 2.4 har ny konfigurationssyntaks, og Postfix 3.10 kører med `compatibility_level = 3.10`.
Roundcube 1.6.11 + PHP 8.5 kræver en kompatibilitetsrettelse; se
[docs/operations.md](docs/operations.md#roundcube-1611-og-php-85).

## Fra frisk VPS til fungerende testdomæne

Forudsætninger: tre VPS'er med Ubuntu Server 26.04 og root-adgang via SSH. DNS for de navne, der skal have
Let's Encrypt-certifikater. Se også [docs/deployment.md](docs/deployment.md) for GitHub Actions.

**1. Central (VPS 1)**

```bash
tar xzf whp-<release>.tar.gz && cd whp-<release>      # eller git clone
cp config/central.example.yml /root/central.yml        # ret hostname, admin_email, tls
sudo ./install-central.sh --config /root/central.yml --check
sudo ./install-central.sh --config /root/central.yml
sudo whpctl admin init --username admin                # engangsflow for første administrator
```

**2. Tilmeldingstoken pr. hostingnode (på VPS 1)**

```bash
sudo whpctl server token --name vps2 --roles web,mail --out /root/vps2.token   # engangs, udløber efter 30 min
```

Kopiér filen til `/root/whp-enroll.token` (mode 0600) på VPS 2. Bruger centralen et selvsigneret certifikat, kopierer
du også `/etc/whp/tls/central.crt` til nodens `central.ca_file`.

**3. Hostingnode (VPS 2)**

```bash
cp config/hosting.example.yml /root/hosting.yml        # ret node, central.url, mail, outbound
sudo ./install-hosting.sh --config /root/hosting.yml --check
sudo ./install-hosting.sh --config /root/hosting.yml
```

**4. Testkunde, domæne, WordPress og mail (på VPS 1)**

```bash
sudo whpctl customer create --handle kunde1 --name "Testkunde 1"
sudo whpctl domain add --customer kunde1 --name kunde1.example
sudo whpctl wordpress assign --domain kunde1.example --server vps2 --env production \
     --hostname www.kunde1.example --admin-email admin@kunde1.example --title "Kunde 1"
sudo whpctl mail assign --domain kunde1.example --server vps3        # mail på en anden node
sudo whpctl mailbox add info@kunde1.example                          # spørger efter adgangskode
sudo whpctl service list                                             # status og fejl pr. tjeneste
sudo whpctl task list ; sudo whpctl task retry <id>                  # opgavestatus og genkørsel
```

DNS-poster (MX, SPF, DKIM og DMARC) til maildomænet vises på nodens driftsside og i `whpctl task show <id>`. Se
[docs/mail-dns.md](docs/mail-dns.md).

**5. Driftsside**

Driftssiden lytter kun lokalt på 127.0.0.1:8790 og åbnes via SSH-tunnel:

```bash
ssh -L 8790:127.0.0.1:8790 admin@vps2.example.net
```

Åbn derefter `http://127.0.0.1:8790/`.

## Konfiguration

- `config/central.example.yml` og `config/hosting.example.yml` (web og mail) samt `config/hosting-web.example.yml`
  (kun web, med relay) er validerede eksempler uden hemmeligheder (testes i CI).
- `inventory/example/hosts.yml` beskriver placeringen (VPS 1: central, VPS 2: hosting, VPS 3: test).
- Hemmeligheder genereres på serveren under `/etc/whp/secrets` (0700/0600) eller læses fra filer, som
  konfigurationen peger på (`*_file`). Konfigurationsvalideringen afviser hemmeligheder direkte i YAML.

## Installationsadfærd

- `--check` kører preflight uden systemændringer: OS, root, systemd, disk, konfliktende software (apache2, exim,
  mysql-server …), porte, fremmed nginx-, postfix- og dovecot-konfiguration, central-forbindelse, token,
  udgående TCP 25 eller relay-login, DNS og PTR. Hvert punkt markeres `OK`, `FAIL` (blokerer), `ACTION`
  (kræver handling hos en udbyder) eller `INFO` (kan kun testes udefra).
- `--plan` viser på en installeret server, hvad en genkørsel ville ændre (Ansible check mode med diff).
- Genkørsel er sikker. Data, identiteter, hemmeligheder og domæner bevares. Nye konfigurationsfiler valideres
  (`nginx -t`, `php-fpm -t`, `postfix check`, `doveconf -n`, `opendkim -n`), før de aktiveres. Fejler
  aktiveringen, lægges den senest fungerende fil tilbage, og tjenesten genindlæses
  (`ansible/roles/base/tasks/activate.yml` og `ConfigTransaction` i agentens helper).
- Hver release installeres side om side under `/opt/whp/releases/<release>`. `/opt/whp/current` peger på den
  aktive. Rollback og databasemigreringer er beskrevet i [docs/deployment.md](docs/deployment.md).

## Dokumentation

| Dokument | Indhold |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Datamodel, opgaver, tilmelding, sikkerhedsmodel, isolation |
| [docs/deployment.md](docs/deployment.md) | Engangstrin på frisk VPS, GitHub Actions, miljøer, rollback, migreringer |
| [docs/mail-dns.md](docs/mail-dns.md) | A/AAAA, MX, SPF, DKIM, DMARC, PTR, port 25, relay, ekstern mailtest |
| [docs/staging.md](docs/staging.md) | Staging-instanser: adgang, noindex, mail-håndhævelse |
| [docs/vps3-lifecycle.md](docs/vps3-lifecycle.md) | VPS 3: fjern, tilbagekald, genetablér |
| [docs/operations.md](docs/operations.md) | Driftsside, logs, hemmeligheder, fejlsøgning, backup før pilot |
| [docs/testing.md](docs/testing.md) og [docs/acceptance.md](docs/acceptance.md) | Tests, e2e-miljø, accepttest: udført og afventende |

## Udvikling

```bash
scripts/test.sh          # enheds- og integrationstests mod PostgreSQL 18 i en Ubuntu 26.04-container
scripts/lint.sh          # shellcheck, yamllint, ansible --syntax-check, pyflakes, eksempelkonfigurationer
tests/e2e/run.sh         # isoleret accepttest på tre systemd-containere (vps1–vps3)
```
