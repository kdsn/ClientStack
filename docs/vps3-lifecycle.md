# VPS 3: midlertidig test- og ekstra hostingnode

Under udvikling er VPS 3 integrationstestmål og ekstra hostingnode til test af opdelt web og mail. Efter
produktionsstart tages den ud af drift og kan genetableres, når den behøves. Intet på VPS 1 og VPS 2 afhænger
af VPS 3:

- Centralen og VPS 2 kalder aldrig VPS 3. Noder forbinder kun udgående til centralen.
- Deploy-runners er GitHub-hostede. Deploy-workflowets standardmål er VPS 1 og 2; VPS 3 er et særskilt,
  valgfrit job.
- Backups (se operations.md) må ikke lægges på VPS 3.

## Ud af drift

Nedlukningen foretages særskilt efter godkendelse. Rækkefølge:

1. **Ingen aktive kundetjenester på VPS 3:**

   ```bash
   sudo whpctl service list --server vps3
   ```

   Listen skal være tom eller kun indeholde testressourcer. Kundetjenester flyttes først. I denne leverance
   gøres det ved at oprette tjenesten på en anden node og flytte data manuelt; automatisk flytning er ikke med.
   Testressourcer afbrydes: DNS fjernes, og testdomænets MX/A peges væk fra VPS 3.
2. **Tilbagekald agentens adgang:**

   ```bash
   sudo whpctl server revoke vps3
   ```

   Identiteten afvises herefter med det samme (401), og ubrugte tokens udløber. Handlingen står i
   revisionsloggen (`whpctl audit`).
3. **Fjern fra inventory og CI:** Slet `test`-gruppen i `inventory/<navn>/hosts.yml`, og slet variablen
   `WHP_VPS3_HOST` (samt evt. miljøet `test`) i GitHub. Fjern VPS 3's linje fra `WHP_SSH_KNOWN_HOSTS`.
4. **Kontrollér VPS 1 og 2**, før maskinen slukkes:

   ```bash
   sudo whpctl server list
   sudo whp-deploy status central                          # på VPS 1
   sudo whp-deploy status hosting                          # på VPS 2
   ```

   Kør evt. deploy-workflowet med `preflight-only`. Når VPS 3 er slukket, gentages kontrollen. e2e-testen
   (trin 4b) viser forløbet: VPS 3 stoppes, VPS 1 og 2 forbliver sunde, og VPS 2 modtager stadig nye opgaver.
5. Sluk/slet maskinen hos udbyderen.

## Genetablering

VPS 1 og 2 påvirkes ikke:

1. Frisk Ubuntu 26.04 og engangstrin fra [deployment.md](deployment.md) (deploy-identitet, `whp-deploy`,
   værtsnøgle i `WHP_SSH_KNOWN_HOSTS`).
2. Nyt tilmeldingstoken: `sudo whpctl server token --name vps3 --roles web,mail --out /root/vps3.token`.
   Servernavnet kan genbruges efter `revoke`. Den gamle identitet forbliver ugyldig.
3. `/etc/whp/hosting.yml` (fx `config/hosting.example.yml` med `name: vps3`) og token på maskinen.
4. Tilføj `test`-gruppen og `WHP_VPS3_HOST` igen, og kør deploy-workflowet med `targets: vps3-test-node` (eller
   `install-hosting.sh` lokalt).
