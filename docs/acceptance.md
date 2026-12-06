# Accepttest: udført og afventende

Status pr. 2026-12-06. Det isolerede miljø er `tests/e2e/run.sh`: tre friske Ubuntu 26.04-containere med systemd
(VPS 1 central, VPS 2 og VPS 3 hosting), selvsignerede certifikater, testdomæner under `.test` og en fake MX til
udgående levering. Seneste kørsel: **90 bestået, 0 fejlet**.

| # | Krav | Isoleret miljø | Rigtige VPS'er |
|---|---|---|---|
| 1 | Begge installere på friske servere; `--check`; tilmelding; WordPress og mail for testdomænet | ✅ Udført (1a–1c) | ⏳ Afventer VPS-adgang |
| 1 | HTTPS med Let's Encrypt | Kun selvsigneret | ⏳ Afventer DNS og offentlig IP |
| 1 | WordPress og mail fordelt på to noder (web på VPS 2, mail på VPS 3) | ✅ Udført | ⏳ |
| 2 | Anden kunde på samme noder; isolation af filer, PHP, database, mail; noder kan kun se egne opgaver | ✅ Udført (2, 2b) | ⏳ |
| 3 | Afbrudt provisionering, genkørsel af installere, gentagen levering, forældet revision, central nede | ✅ Udført (3a–3e) | ⏳ (kun i isoleret miljø, jf. kravet om nedetidstest) |
| 4 | Staging: adgangskontrol, HTTPS, `noindex`, mail fanget/blokeret på serveren | ✅ Udført (4) | ⏳ |
| 5 | VPS 3 ud af drift; VPS 1 og VPS 2 fortsætter; tilbagekaldelse | ✅ Udført (4b) | ⏳ Særskilt efter godkendelse |
| – | Lint og enhedstests (29) | ✅ Bestået | – |
| – | CI-workflow på GitHub | Ikke kørt | ⏳ Afventer GitHub-repo |
| – | Deploy-workflow mod VPS 1/2 (og 3) | Ikke kørt | ⏳ Afventer VPS'er, deploy-nøgle, known_hosts og godkendelse af de konkrete VPS'er |

## Kræver ekstern adgang (kan ikke udføres isoleret)

- **DNS:** A/AAAA, MX, SPF, DKIM, DMARC for et rigtigt testdomæne ([mail-dns.md](mail-dns.md)).
- **PTR og udgående port 25** hos VPS-udbyderen, eller relay-valget.
- **Ekstern mailtest:** levering til og fra en ekstern postkasse med `spf=pass`, `dkim=pass`, `dmarc=pass`,
  samt indgående 25 testet udefra.
- **Let's Encrypt**-udstedelse og fornyelse (HTTP-01 via `/var/www/whp-acme`).
- **GitHub Environments** med beskyttelsesregler (afhænger af planen) og første manuelle deploy.

## Fund under udviklingen (Ubuntu 26.04)

- Roundcube 1.6.11 fejler fatalt med PHP 8.5 (`array_first()` findes nu i PHP). Installeren omgår det; se
  [operations.md](operations.md#roundcube-1611-og-php-85).
- Dovecot-pakkens postinst fejler på værter uden IPv6. Installeren omgår det.
- WP-CLI og cron bruger ikke PHP-FPM-poolens `sendmail_path`, så staging-mail kunne slippe ud via Postfix.
  Det er lukket med Postfix' `authorized_submit_users` og nftables pr. staging-identitet, og e2e-testen dækker det.
- WP-CLI er ikke pakket i 26.04. Den hentes som phar med fast SHA-256, og det samme gælder WordPress 7.1.5.

## Registrering af ekstern test

| Dato | Test | Resultat | Udført af |
|---|---|---|---|
| | Udgående mail til ekstern postkasse (SPF/DKIM/DMARC) | | |
| | Indgående mail på port 25 udefra | | |
| | Let's Encrypt for WordPress og webmail | | |
| | Deploy-workflow VPS 1 → VPS 2 | | |
