# Tests

| Niveau | Kommando | Indhold |
|---|---|---|
| Lint | `scripts/lint.sh` | shellcheck, yamllint, `ansible-playbook --syntax-check`, pyflakes, validering af eksempelkonfigurationer |
| Enheds- og integrationstests | `scripts/test.sh` | pytest i en `ubuntu:26.04`-container mod en midlertidig PostgreSQL 18: opgavevalidering, konfiguration, transaktioner, tilmelding, rotation, autorisation, forældede revisioner, gentagne rapporter |
| Ende-til-ende | `tests/e2e/run.sh [--keep]` | Tre systemd-containere med frisk Ubuntu 26.04 (VPS 1–3); begge installere og hele accepttesten |

CI (`.github/workflows/ci.yml`) kører lint og tests på pull requests uden secrets. E2e kører på `main` og manuelt.

## E2e-miljøet

`tests/e2e/run.sh` bygger en release af arbejdstræet, starter `vps1` (central), `vps2` og `vps3` (hosting) på et
isoleret Docker-netværk med testdomæner under `.test`, og kører `tests/e2e/acceptance.sh`:

| Trin | Indhold |
|---|---|
| 1a | `install-central.sh --check` og installation, første administrator, kunde, domæne, tokens |
| 1b | `install-hosting.sh --check` og installation på vps2/vps3, tilmelding, token slettet |
| 1c | WordPress på vps2 og mail på vps3 for testdomænet: HTTPS, wp-admin-login, IMAP/POP3/587/465, SMTP 25 indgående, ingen åben relay, DKIM-signatur, levering til en fake MX |
| 2, 2b | Anden kunde på samme noder: filer, PHP, database og postkasser er adskilt; en node kan kun hente og kvittere egne opgaver |
| 3a | Agent og helper dræbes midt i en provisionering; opgaven genoptages og fuldføres uden dubletter |
| 3b | Begge installere køres igen; data og identiteter bevares |
| 3c, 3d | Gentaget levering af gennemført opgave; forældet revision afvises |
| 3e | Centralen stoppes: websites, mail og driftsside virker; status leveres bagefter |
| 4 | Staging-instans: Basic Auth, HTTPS, `noindex`, mail fanges lokalt via PHP, `sendmail` og SMTP afvises |
| 4b | VPS 3 stoppes: VPS 1 og VPS 2 forbliver sunde, og nye opgaver til VPS 2 gennemføres |

TLS er selvsigneret (central-CA'en distribueres i testkonfigurationen). Let's Encrypt, rigtig DNS, PTR og ekstern
mail kan ikke testes isoleret (se [acceptance.md](acceptance.md)).

**Variabler:**

- `E2E_ARTIFACT_DIR`: mappe med `wordpress-7.1.5.tar.gz` og `wp-cli.phar` til netværk, hvor containerne ikke må
  hente dem. Checksummerne kontrolleres stadig af installeren.
- `E2E_CGROUP2_DIR`: monteret cgroup2-hierarki til værter med cgroup v1. systemd 259 i containerne kræver cgroup2.
