# WordPress production og staging

`production` og `staging` er en egenskab ved hver WordPress-instans: i datamodellen (`services.environment`), i
opgaven (`environment` i `wordpress.instance.ensure`) og i provisioneringen. Det er ikke det samme som GitHub
Environments, som kun styrer deployment af selve platformen.

```bash
sudo whpctl wordpress assign --domain kunde1.example --server vps2 --env production --hostname www.kunde1.example ...
sudo whpctl wordpress assign --domain kunde1.example --server vps3 --env staging    --hostname staging.kunde1.example ...
```

- Begge instanser deler `site_id`. Hver har eget instans-ID, værtsnavn, filer (`/srv/www/<id>`),
  procesidentitet, database og databasebruger samt egne hemmeligheder.
- Staging kan ligge på VPS 3 under udvikling eller på enhver hostingnode med web-rollen med samme adskillelse,
  når VPS 3 er slukket.

## Beskyttelse af staging

| Krav | Håndhævelse |
|---|---|
| Adgangskontrol | HTTP Basic Auth i nginx; brugernavn `staging`, adgangskode genereret på noden i `/etc/whp/secrets/sites/<id>/staging-access.pass` (0600 root) |
| HTTPS | Som production (Let's Encrypt eller selvsigneret), HTTP omdirigeres |
| `noindex` | `X-Robots-Tag: noindex, nofollow, noarchive` på alle svar, `robots.txt` med `Disallow: /` og WordPress-indstillingen `blog_public = 0` |
| Ingen mail til rigtige modtagere | 1) FPM-poolens `php_admin_value[sendmail_path]` (kan ikke overskrives fra PHP) peger på `whp-mailsink`, som gemmer mails som filer i `/srv/www/<id>/mailsink/` (eller `/bin/false` med `web.staging_mail: disabled`); 2) Postfix' `authorized_submit_users` afviser lokal afsendelse fra staging-identiteter (dækker WP-CLI og cron, hvor poolens indstilling ikke gælder); 3) nftables afviser udgående TCP 25/465/587/2525 fra staging-identiteternes uid (dækker SMTP-plugins) |

Det verificeres af e2e-testens trin 4.

## Ikke med i denne leverance

Automatisk kloning af production til staging, synkronisering af kundedata og promovering fra staging til
production venter med vilje. Staging provisioneres som en tom instans. Brug testdata.
