# Arkitektur

```
                     ┌──────────────── VPS 1: central ─────────────────┐
  admin ── whpctl ──▶│ core (Python) ── PostgreSQL 18 (kun Unix-socket) │
                     │ FastAPI/uvicorn 127.0.0.1:8710 ◀── nginx :443    │
                     └───────────────────────▲─────────────────────────┘
                                             │ HTTPS, udgående fra noderne
              ┌──────────────────────────────┴───────────────────────────┐
   ┌──────── VPS 2: web,mail ────────┐                  ┌──────── VPS 3: web,mail (test) ─┐
   │ whp-agent (bruger whp-agent)    │                  │ whp-agent                       │
   │   └─ sudo whp-helper run <type> │                  │   └─ sudo whp-helper ...        │
   │ nginx · php-fpm · MariaDB       │                  │ Postfix · Dovecot · OpenDKIM    │
   │ driftsside 127.0.0.1:8790       │                  │ Roundcube · driftsside          │
   └─────────────────────────────────┘                  └─────────────────────────────────┘
```

## Datamodel (central)

`src/whp/central/migrations/0001_initial.sql`

| Tabel | Indhold |
|---|---|
| `customers`, `domains` | Kunde (handle, navn) og registrerede domæner |
| `servers` | Server-ID, navn, roller (`web`, `mail`), status, sidst set |
| `enrollment_tokens` | Hash af engangstoken, servernavn, roller, udløb, brugt |
| `server_credentials` | Hash af serveridentitet; `current`/`pending`/`revoked` (rotation og tilbagekaldelse) |
| `services` | Ønsket tilstand pr. ressource: `wordpress`, `maildomain` eller `mailbox`. Server-ID, kunde-ID, `site_id`, `environment` (`production`/`staging`), værtsnavn, `desired_revision`/`applied_revision`, status og seneste fejl |
| `tasks` | Unikt opgave-ID, tjeneste-ID, server-ID, kunde-ID, type og typeversion, konfigurationsrevision, payload, afhængighed, status, forsøg, lease, fejl og resultat |
| `audit_log` | Tidspunkt, aktør, handling, mål, resultat og detaljer (renset for hemmeligheder) |
| `admins`, `bootstrap` | Administratorer og engangstoken til den første administrator |

Alle ændringer af ønsket tilstand skrives **i samme transaktion** som den tilhørende opgave og
revisionslogposten (`whp/central/core.py`). Fejler noget, efterlades intet. Fejlede afvisninger logges i
en separat transaktion.

**WordPress-instanser:** Production og staging for samme site deler `site_id`. Hver instans har sit eget
tjeneste-ID (= stabilt ressource-ID) og eget værtsnavn. På noden har den også egen procesidentitet
(`wp<12 hex>`), egen mappe `/srv/www/<instans-id>`, egen MariaDB-database og -bruger, egen PHP-FPM-pool og
egne hemmeligheder under `/etc/whp/secrets/sites/<instans-id>/`.

## Opgaver

Versionerede typer med validerede felter (`src/whp/common/tasks.py`). Ukendte felter og typer afvises:

| Type | v | Rolle | Stabilt ressource-ID |
|---|---|---|---|
| `wordpress.instance.ensure` | 1 | web | `instance_id` |
| `mail.domain.ensure` | 1 | mail | `maildomain_id` |
| `mail.mailbox.ensure` | 1 | mail | `mailbox_id` (payload rummer kun en bcrypt-hash) |

Payloads valideres tre gange: på centralen, før opgaven gemmes; i agenten, før den accepteres; og i
root-helperen, før noget ændres.

**Livscyklus:** `pending` → `leased` (med lease-udløb) → `succeeded` | `failed` | `rejected`. En ny revision af
samme tjeneste sætter ældre, ufærdige opgaver til `superseded`.

- **Afbrudt handling:** Dør agenten eller helperen midt i en opgave, udløber leasen, og opgaven leveres igen
  med samme ID. Helperen arbejder ud fra det stabile ressource-ID, kontrollerer hvert trin (bruger, mappe,
  database, filer, pool, vhost, installation) og tilføjer kun det manglende. Også når ressourcen allerede
  var oprettet før afbrydelsen.
- **Gentaget levering:** Har agenten allerede gennemført opgaven lokalt (lokal SQLite-tilstand), bekræfter den
  igen uden at genanvende. Centralen behandler en gentaget `succeeded` som idempotent.
- **Forældede ændringer:** Centralen udleverer kun den aktuelle revision og afviser rapporter med forkert revision
  (409). Agenten afviser opgaver med lavere revision end den, der allerede er anvendt lokalt.
- **Forkert server eller rolle:** Centralen tildeler kun til servere med rollen og udleverer kun til den
  autentificerede server. Agenten og helperen kontrollerer rollen igen mod den lokale, root-ejede
  `/etc/whp/agent.json`.
- **Afhængigheder:** En postkasse udleveres først, når maildomænets opgave er gennemført.

## Tilmelding og serveridentitet

1. `whpctl server token --name vps2 --roles web,mail` udsteder et engangstoken (256 bit, kun hash gemt), der er
   knyttet til servernavn og roller og udløber efter 30 min.
2. Installeren flytter tokenet til `/var/lib/whp-agent/enroll.token` (0600, whp-agent) og sletter originalen.
3. Agenten kalder `POST /api/v1/enroll` over verificeret HTTPS og får en separat serveridentitet
   (`whp1.<credential-id>.<secret>`) og sletter tokenet.
4. Alle efterfølgende kald bærer identiteten. Centralen autoriserer hver læsning og statusopdatering mod
   serverens ID og roller. Andre serveres opgaver ser ud, som om de ikke findes (404).
5. **Rotation:** Agenten roterer hver 30. dag. Den nye identitet er `pending`, indtil den bruges første gang;
   først da tilbagekaldes den gamle, så et nedbrud midt i en rotation ikke låser agenten ude.
6. **Tilbagekaldelse:** `whpctl server revoke vps3` gør identiteten ugyldig med det samme og udløber ubrugte tokens.

## Sikkerhedsmodel på hostingnoden

- `whp-agent` kører uden root. Den eneste privilegerede vej er
  `sudo /usr/local/sbin/whp-helper run <en af tre typer>`. Sudoers tillader præcis de tre kommandoer.
- Helperen er root-ejet, læser payload fra stdin (aldrig argv), validerer igen og serialiserer ændringer med
  en lås.
- Hemmeligheder (DB-adgangskoder, WP-admin, staging-adgang, salts, DKIM-nøgler og Roundcube-nøgle) genereres
  lokalt, gemmes 0600/0700, sendes via stdin og logges aldrig. Mailbox-adgangskoder forlader aldrig
  administratorens CLI-proces; kun en bcrypt-hash sendes. Fejltekster renses med `whp.common.sanitize.scrub`.

## Isolation mellem kunder

| Ressource | Adskillelse |
|---|---|
| Filer | `/srv/www/<id>` 0750 ejet af instansens egen bruger; `wp-config.php` 0600; nginx læser statiske filer via gruppen |
| PHP | Egen FPM-pool pr. instans (egen uid, `open_basedir`, egen tmp/sessions, farlige funktioner slået fra) |
| Database | Egen database og bruger pr. instans, rettigheder kun på egen database; MariaDB uden netværk |
| Mail | Maildir pr. postkasse under `/var/vmail` (0700 vmail). Login pr. postkasse. Afsender skal matche login (`reject_sender_login_mismatch`) |
| Webmail | Roundcube i egen FPM-pool som brugeren `roundcube` |

Det verificeres af e2e-testen (trin 2) som almindelig tjenestebruger.

## Afbrydelse af centralen

WordPress, MariaDB, Postfix, Dovecot og Roundcube bruger kun lokale filer og lokale databaser. Agenten
fortsætter med at forsøge og lægger statusrapporter i en lokal udbakke, som tømmes, når centralen er tilbage.
Driftssiden læser agentens lokale tilstand og virker under afbrydelsen.
