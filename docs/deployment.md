# Deployment: frisk VPS, GitHub Actions, rollback og migreringer

Centralen (VPS 1) har værtsnavnet `app.clientstack.dk`: opret A/AAAA-poster for det, før `install-central.sh` køres med `tls: letsencrypt`. Hostingnoderne bruger `central.url: https://app.clientstack.dk`.

## Engangstrin på en frisk VPS (VPS 1, 2 og evt. 3)

Udføres én gang pr. server af en administrator med root-adgang. Alt andet gør installeren.

1. **Ubuntu Server 26.04 LTS**, opdateret: `apt update && apt full-upgrade`. Sæt værtsnavnet (`hostnamectl
   set-hostname vps2.example.net`). Til mail: bed VPS-udbyderen om PTR (reverse DNS) for nodens IP til
   `mail.hostname`, og om at åbne udgående TCP 25, eller brug relay (se [mail-dns.md](mail-dns.md)).
2. **Deploy-identitet** (dedikeret, kun til CI):

   ```bash
   adduser --system --group --shell /bin/bash --home /var/lib/whp-deploy whp-deploy
   install -d -m 700 -o whp-deploy -g whp-deploy /var/lib/whp-deploy/.ssh
   # offentlig nøgle fra GitHub-secret WHP_DEPLOY_SSH_KEY (ed25519), begrænset til ingen port forwarding:
   echo 'restrict ssh-ed25519 AAAA... whp-deploy@github' > /var/lib/whp-deploy/.ssh/authorized_keys
   chown whp-deploy: /var/lib/whp-deploy/.ssh/authorized_keys; chmod 600 /var/lib/whp-deploy/.ssh/authorized_keys
   ```

3. **Nødvendige privilegier:** Deploy-identiteten må kun køre `whp-deploy` som root:

   ```bash
   echo 'whp-deploy ALL=(root) NOPASSWD: /usr/local/sbin/whp-deploy' > /etc/sudoers.d/whp-deploy
   chmod 440 /etc/sudoers.d/whp-deploy && visudo -cf /etc/sudoers.d/whp-deploy
   # Første gang: kopiér scripts/whp-deploy fra repoet. Senere opdaterer installeren selv filen.
   install -m 0755 -o root -g root scripts/whp-deploy /usr/local/sbin/whp-deploy
   ```

4. **Serverkonfiguration (drift):** Læg `/etc/whp/central.yml` hhv. `/etc/whp/hosting.yml` på serveren
   (0600 root). Konfigurationen og driftshemmelighederne forbliver på serveren; CI leverer kun release-tarballen.
   Hostingnoder får desuden tilmeldingstokenet (`/root/whp-enroll.token`, 0600) og eventuelt centralens CA-fil.
5. **Værtsnøgler:** Hent dem via en betroet kanal (udbyderens konsol: `ssh-keygen -lf
   /etc/ssh/ssh_host_ed25519_key.pub`), sammenlign fingeraftrykket med `ssh-keyscan -t ed25519 vps2.example.net`,
   og gem linjerne i secret `WHP_SSH_KNOWN_HOSTS`. Workflowet kører med `StrictHostKeyChecking=yes`.

## GitHub Actions

| Workflow | Udløser | Hemmeligheder | Indhold |
|---|---|---|---|
| `.github/workflows/ci.yml` | pull requests, push til `main`, manuelt | ingen | lint (shellcheck, yamllint, ansible syntax, pyflakes), tests mod PostgreSQL 18 i `ubuntu:26.04`, e2e på `main`/manuelt |
| `.github/workflows/deploy.yml` | kun manuelt (`workflow_dispatch`) | deploy-SSH-nøgle og værtsnøgler | build release → VPS 1 → VPS 2 (valgfrit VPS 3) |

**Deploy-forløb:**

1. `build`: Kun refs fra `main` og `v*`-tags accepteres. Et rigtigt deploy kræver, at de første 7 tegn af
   commit'en skrives i `confirm`. `scripts/build-release.sh` bygger `whp-<dato>-<sha12>.tar.gz` fra den godkendte
   commit, og samme artefakt bruges på alle maskiner.
2. `central` (VPS 1): preflight (`install-central.sh --check` via `whp-deploy check`), installation og
   kontrol af release, `/healthz` og systemd-enheder.
3. `hosting` (VPS 2): starter først efter centralens kontrol. Preflight, installation og derefter kontrol af
   release, agentens forbindelse til centralen (`central: reachable`) og tjenester.
4. `vps3` (valgfrit testmål, eget miljø `test`).

`targets: preflight-only` (standard) kører kun preflight og ændrer intet. Deployments serialiseres pr. platform
(`concurrency: deploy-platform`) og pr. server (`deploy-vps1/2/3`). På serveren tager installeren desuden en
fil-lås (`/run/whp-install.lock`). Workflowet bruger GitHub-hostede runners.

**Miljøer:** Med en plan, der understøtter GitHub Environments for private repos, opretter du `production`
(VPS 1/2) og `test` (VPS 3), lægger secrets på miljøerne og sætter beskyttelsesregler: required reviewers og
deployment branches = `main` + `v*`. Uden miljøfunktioner sætter du repository-variablen
`WHP_USE_ENVIRONMENTS=false` og lægger secrets på repository-niveau. Manuel start, ref-kontrollen og
bekræftelsen gælder stadig. Pull requests kører kun `ci.yml`, som ikke refererer til nogen secrets.
*(Bemærk: at `environment` kan sættes til en tom streng via et udtryk, er ikke afprøvet på GitHub i denne
leverance. Fejler det, fjernes `environment:`-linjerne.)*

Variabler: `WHP_VPS1_HOST`, `WHP_VPS2_HOST`, `WHP_VPS3_HOST`, `WHP_DEPLOY_USER` (standard `whp-deploy`).
Secrets: `WHP_DEPLOY_SSH_KEY` og `WHP_SSH_KNOWN_HOSTS`.

Samme vej fra en admin-maskine: `scripts/deploy-inventory.sh inventory/<navn>/hosts.yml central check dist/whp-<rel>.tar.gz`.

## Rollback til forrige app-release

Releases ligger side om side i `/opt/whp/releases/<release>`. De 5 nyeste og den forrige bevares.

- **Automatisk:** Bliver den nye release ikke sund (central-API `/healthz` eller agentens driftsside), peger
  installeren `/opt/whp/current` tilbage på den forrige release, genstarter og fejler.
- **Manuelt:**

  ```bash
  ls /opt/whp/releases
  sudo whp-deploy rollback central 202612061015-0123456789ab   # kører den gamle releases installer igen
  ```

  Fra CI: kør deploy-workflowet på den ældre commit eller det ældre tag.

Rollback af app-koden ruller **ikke** databaseskemaet tilbage (se nedenfor).

## Databasemigreringer (særskilt håndtering)

- Migreringer er nummererede SQL-filer (`src/whp/central/migrations/NNNN_*.sql`). De anvendes af `whpctl migrate`
  med den **nye** releases kode, **før** `/opt/whp/current` skiftes. En advisory lock forhindrer samtidige kørsler.
- Hver migrering kører i én transaktion. PostgreSQL har transaktionel DDL, så en fejlende migrering efterlader
  intet halvt anvendt. Installeren stopper, og den gamle release kører videre uændret, fordi skiftet ikke er sket.
- **Regel for nye migreringer:** de skal være *additive* og bagudkompatible med den forrige release (nye
  tabeller/kolonner med default, ingen omdøbning eller sletning i samme release). Så kan app-rollback ske uden
  skema-rollback. Destruktive ændringer deles op over to releases: udvid → tag i brug → ryd op.
- **Hvis en migrering fejler:** Læs fejlen i installer-outputtet. Ret migreringen i en ny commit, og deploy igen.
  Databasen står på seneste fuldførte migrering (`SELECT * FROM schema_migrations`). Der skal ikke ryddes op
  manuelt efter den fejlede migrering, fordi den er rullet tilbage.
- **Tag en backup før migreringer i drift:** `sudo -u postgres pg_dump -Fc whp > /var/backups/whp-<dato>.dump`.
  Gendannelse ved en logisk fejl (migreringen lykkedes, men var forkert): stop `whp-central-api`, gendan med
  `pg_restore --clean -d whp`, rul app-releasen tilbage, og start igen.

## Planlagt nedetid og test

Test med planlagt nedetid (stop af central, nodenedlukning, afbrudt provisionering) køres i det isolerede
testmiljø `tests/e2e/run.sh` og aldrig mod VPS 1/2 i drift. Et rigtigt deploy til VPS'er køres kun, når mål og
adgang er givet, og de konkrete VPS'er er godkendt til den pågældende kørsel.
