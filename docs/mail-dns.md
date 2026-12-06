# Mail: DNS, porte, levering og ekstern test

## Porte og protokoller (mail-rollen)

| Port | Tjeneste | Krav |
|---|---|---|
| 25 | SMTP server-til-server (indgående MX) | `mail.inbound_mx: true`. TLS tilbydes (`may`). Kun mail til egne domæner modtages (ingen åben relay). AUTH er slået fra |
| 587 | Submission (RFC 6409) | STARTTLS **påkrævet** (`smtpd_tls_security_level=encrypt`). AUTH kun efter TLS. Afsender skal matche login |
| 465 | Submission med implicit TLS (RFC 8314) | `mail.submission_465: true` (standard) |
| 143 / 993 | IMAP med STARTTLS / IMAPS | Dovecot 2.4, klartekst-login kun over TLS |
| 110 / 995 | POP3 med STLS / POP3S | samme |
| 443 | Roundcube (`mail.webmail_hostname`) | HTTPS |

## Udgående levering: direkte eller relay

`outbound.mode` i `hosting.yml` gælder både mail-rollen og WordPress-mail på rene web-noder:

- **`direct`:** Postfix leverer direkte til modtagerens MX på TCP 25. Kræver, at udbyderen ikke blokerer
  udgående 25, samt PTR og SPF.
- **`relay`:** Mail sendes via en autentificeret SMTP-relay på udbyderens submission-port (587 med påkrævet TLS
  eller 465). Credentials ligger i en fil (`relay_credentials_file`, én linje `bruger:adgangskode`, 0600), som
  installeren lægger i `/etc/postfix/whp/relay_passwd` (0600 root). **Relayen erstatter kun den udgående vej.**
  Indgående MX på port 25 er uændret.

Preflight (`--check`) tester `direct` ved en TCP-forbindelse til `outbound.probe_host:25`. Er porten blokeret,
viser den konsekvensen: al udgående mail bliver i køen og returneres efter 5 dage. Den anbefaler at bede
udbyderen åbne porten eller at sætte `outbound.mode: relay`. For `relay` testes TLS og login mod relayen.
**Indgående 25 kan kun testes udefra** og vises som `INFO` med en testkommando.

## DNS-poster

Pr. node (hos DNS-udbyderen):

| Navn | Type | Værdi | Formål |
|---|---|---|---|
| `mail.vps2.example.net` | A / AAAA | nodens IPv4 / IPv6 | MX-mål, SMTP-banner, certifikat |
| `webmail.vps2.example.net` | A / AAAA | nodens IP | Roundcube |
| nodens IP | **PTR** (hos VPS-udbyderen) | `mail.vps2.example.net` | Krav fra de fleste modtagere ved direkte levering |

Pr. domæne. De præcise værdier, inkl. DKIM-nøglen genereret på noden, vises på driftssiden og i
`whpctl task show <maildomain-task-id>`:

| Navn | Type | Værdi |
|---|---|---|
| `kunde1.example` | MX | `10 mail.vps3.example.net.` (noden med mail-rollen for domænet) |
| `kunde1.example` | TXT | `v=spf1 mx a:mail.vps3.example.net -all` (ved relay: tilføj relayens `include:`) |
| `whp._domainkey.kunde1.example` | TXT | `v=DKIM1; h=sha256; k=rsa; p=…` |
| `_dmarc.kunde1.example` | TXT | `v=DMARC1; p=quarantine; rua=mailto:postmaster@kunde1.example` (start gerne med `p=none`) |
| `www.kunde1.example` | A / AAAA | IP for web-noden (kan være en anden node end mail) |

Preflight kontrollerer, at mail- og webmail-navnet peger på serveren, og at PTR matcher (`node.public_ipv4`).
Punkter, der kræver handling hos DNS- eller VPS-udbyderen, markeres `ACTION`.

## Ekstern test (særskilt, med et testdomæne)

Udføres, når DNS og PTR er sat. Kan ikke udføres i det isolerede testmiljø.

1. **Udgående:** Send fra Roundcube eller med `swaks --server mail.vps3.example.net:587 --tls --auth-user
   info@kunde1.example --to <ekstern adresse>` til en ekstern postkasse (fx en Gmail-konto). Kontrollér i den
   modtagne mails headere: `spf=pass`, `dkim=pass` (d=kunde1.example, s=whp), `dmarc=pass`. Brug også
   <https://www.mail-tester.com/> eller lignende.
2. **Indgående:** Fra en ekstern konto sendes til `info@kunde1.example`. Kontrollér modtagelse via IMAP, og
   fra en anden maskine: `nc -vz mail.vps3.example.net 25`.
3. **Relay:** Gentag punkt 1 med `outbound.mode: relay`, og kontrollér i `journalctl -u postfix`, at
   `relay=[relay-host]:587` bruges.
4. Registrér resultaterne i `docs/acceptance.md`.
