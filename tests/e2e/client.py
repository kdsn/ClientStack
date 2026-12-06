"""End-to-end client checks run from another container (vps1).

  client.py mail HOST USER PASSFILE [--send-to ADDR --subject S] [--expect-subject S]
  client.py sender-mismatch HOST USER PASSFILE FROM
  client.py webmail URL USER PASSFILE
  client.py login-fails HOST USER PASSFILE

TLS verification is disabled because the test network uses self-signed
certificates; production uses Let's Encrypt.
"""

import http.cookiejar
import imaplib
import poplib
import re
import smtplib
import ssl
import sys
import time
import urllib.parse
import urllib.request

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def pw(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def mail(host, user, passfile, args):
    p = pw(passfile)
    send_to = args[args.index("--send-to") + 1] if "--send-to" in args else None
    subject = args[args.index("--subject") + 1] if "--subject" in args else "e2e"
    expect = args[args.index("--expect-subject") + 1] if "--expect-subject" in args else None
    s = smtplib.SMTP(host, 587, timeout=20)
    s.ehlo()
    try:
        s.login(user, p)
        raise SystemExit("FAIL: 587 accepted AUTH before STARTTLS")
    except smtplib.SMTPNotSupportedError:
        print("587: AUTH not offered before STARTTLS")
    s.starttls(context=CTX)
    s.login(user, p)
    if send_to:
        s.sendmail(user, [send_to], f"From: {user}\r\nTo: {send_to}\r\nSubject: {subject}\r\n\r\nhello\r\n")
        print(f"587: sent to {send_to}")
    s.quit()
    s = smtplib.SMTP_SSL(host, 465, context=CTX, timeout=20)
    s.login(user, p)
    s.quit()
    print("465: implicit TLS + AUTH ok")
    i = imaplib.IMAP4(host, 143)
    i.starttls(ssl_context=CTX)
    i.login(user, p)
    i.logout()
    print("143: IMAP STARTTLS + login ok")
    deadline = time.time() + 30
    while True:
        i = imaplib.IMAP4_SSL(host, 993, ssl_context=CTX)
        i.login(user, p)
        i.select("INBOX")
        found = True
        if expect:
            typ, data = i.search(None, "SUBJECT", f'"{expect}"')
            found = bool(data and data[0].split())
        i.logout()
        if found or time.time() > deadline:
            break
        time.sleep(2)
    if expect and not found:
        raise SystemExit(f"FAIL: message with subject {expect!r} not found")
    print("993: IMAPS ok" + (f", found {expect!r}" if expect else ""))
    for port in (110, 995):
        if port == 995:
            c = poplib.POP3_SSL(host, 995, context=CTX)
        else:
            c = poplib.POP3(host, 110)
            c.stls(context=CTX)
        c.user(user)
        c.pass_(p)
        n, size = c.stat()
        c.quit()
        print(f"{port}: POP3 ok ({n} messages)")


def sender_mismatch(host, user, passfile, sender):
    s = smtplib.SMTP(host, 587, timeout=20)
    s.starttls(context=CTX)
    s.login(user, pw(passfile))
    try:
        s.sendmail(sender, [user], f"From: {sender}\r\nSubject: spoof\r\n\r\nx\r\n")
    except smtplib.SMTPException as exc:
        print(f"refused as expected: {type(exc).__name__}")
        return
    raise SystemExit(f"FAIL: {user} could send as {sender}")


def login_fails(host, user, passfile):
    i = imaplib.IMAP4_SSL(host, 993, ssl_context=CTX)
    try:
        i.login(user, pw(passfile))
    except imaplib.IMAP4.error:
        print("login refused as expected")
        return
    raise SystemExit(f"FAIL: {user} logged in with another mailbox's password")


def webmail(url, user, passfile):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=CTX),
                                         urllib.request.HTTPCookieProcessor(jar))
    page = opener.open(url).read().decode()
    token = re.search(r'name="_token" value="([^"]+)"', page).group(1)
    data = urllib.parse.urlencode({"_token": token, "_task": "login", "_action": "login", "_timezone": "UTC",
                                   "_url": "", "_user": user, "_pass": pw(passfile)}).encode()
    resp = opener.open(url + "?_task=login", data)
    body = resp.read().decode()
    if "_task=mail" in resp.geturl() or 'rcmail.set_env({"task":"mail"' in body or '"task":"mail"' in body:
        print("webmail: login ok")
        return
    raise SystemExit("FAIL: webmail login did not reach the mailbox")


if __name__ == "__main__":
    cmd, *rest = sys.argv[1:]
    if cmd == "mail":
        mail(rest[0], rest[1], rest[2], rest[3:])
    elif cmd == "sender-mismatch":
        sender_mismatch(*rest)
    elif cmd == "login-fails":
        login_fails(*rest)
    elif cmd == "webmail":
        webmail(*rest)
    else:
        raise SystemExit(f"unknown command {cmd}")
