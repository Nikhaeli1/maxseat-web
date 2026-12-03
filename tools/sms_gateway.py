"""
sms_gateway.py - connect the MaxSeat texting phone to the website.

The phone is an Android phone with a SIM, running the free "SMS Gateway for Android" app
(https://sms-gate.app) in Cloud server mode. People confirm their number by texting it
"MAXSEAT 123456". This script tells the phone to pass every text it gets to the website,
and can send a test text.

Your username and password are on the app's Home tab (Cloud server section).

    py sms_gateway.py --user USERNAME --pass PASSWORD
        connects the phone to the website (safe to run again)

    py sms_gateway.py --user USERNAME --pass PASSWORD --test 09171234567
        texts that number from the phone, to check it can send

    py sms_gateway.py --user USERNAME --pass PASSWORD --list
        shows where the phone sends its texts

    py sms_gateway.py --user USERNAME --pass PASSWORD --remove
        stops sending texts to the website

Only uses Python's built-in modules. Works on Windows, Mac and Linux.
"""
import argparse
import base64
import json
import re
import sys
import urllib.error
import urllib.request

API = "https://api.sms-gate.app/3rdparty/v1"
SITE = "https://maxseat-final.vercel.app"
# The SMS Gateway server (behind Cloudflare) refuses Python's default "Python-urllib" name
# with "error code: 1010", so say who we are instead.
AGENT = "MaxSeat-Alert/1.0 (sms-gateway setup)"


def call(method, path, user, password, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    req.add_header("User-Agent", AGENT)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode() or "null"
            return resp.status, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        if e.code == 401:
            sys.exit("Wrong username or password. Copy them again from the app's Home tab.")
        sys.exit(f"The SMS Gateway server said {e.code}: {text[:300]}")
    except urllib.error.URLError as e:
        sys.exit(f"Can't reach the SMS Gateway server. Check your internet. ({e.reason})")


def ph_number(value):
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("63"):
        digits = digits[2:]
    elif digits.startswith("0"):
        digits = digits[1:]
    return "+63" + digits if re.fullmatch(r"9\d{9}", digits) else ""


def main():
    ap = argparse.ArgumentParser(description="Connect the MaxSeat texting phone to the website.")
    ap.add_argument("--user", required=True, help="username from the app's Home tab")
    ap.add_argument("--pass", dest="password", required=True, help="password from the app's Home tab")
    ap.add_argument("--site", default=SITE, help=f"website address (default {SITE})")
    ap.add_argument("--test", metavar="NUMBER", help="send a test text to this number")
    ap.add_argument("--list", action="store_true", help="show where the phone sends its texts")
    ap.add_argument("--remove", action="store_true", help="stop sending texts to the website")
    a = ap.parse_args()

    target = a.site.rstrip("/") + "/api/sms/incoming"

    if a.test:
        num = ph_number(a.test)
        if not num:
            sys.exit("Enter a Philippine mobile number, like 09171234567.")
        call("POST", "/messages", a.user, a.password, {
            "textMessage": {"text": "MaxSeat: your texting phone is set up and working."},
            "phoneNumbers": [num], "ttl": 600,
        })
        print(f"Sent. A text should reach {num} within a minute.")
        print("If it doesn't: open the app on the phone, check it says Online, and check the SIM has load.")
        return

    _, hooks = call("GET", "/webhooks", a.user, a.password)
    hooks = hooks or []

    if a.list:
        if not hooks:
            print("The phone isn't sending texts anywhere yet.")
        for h in hooks:
            mark = "  <- MaxSeat" if h.get("url") == target else ""
            print(f"{h.get('event'):<16} {h.get('url')}{mark}")
        return

    ours = [h for h in hooks if h.get("url") == target and h.get("event") == "sms:received"]

    if a.remove:
        for h in ours:
            call("DELETE", f"/webhooks/{h['id']}", a.user, a.password)
        print("Removed." if ours else "Nothing to remove.")
        return

    if ours:
        print(f"Already connected. The phone sends its texts to {target}")
    else:
        call("POST", "/webhooks", a.user, a.password, {"url": target, "event": "sms:received"})
        print(f"Connected. The phone now sends its texts to {target}")
    print()
    print("Last steps, if not done yet:")
    print("  1. In the app on the phone: Settings > Webhooks > Signing Key. Copy it.")
    print("  2. In Vercel > Settings > Environment Variables, add:")
    print("       SMSGATE_USERNAME     (from the app's Home tab)")
    print("       SMSGATE_PASSWORD     (from the app's Home tab)")
    print("       SMSGATE_NUMBER       (the number of the SIM in the phone)")
    print("       SMSGATE_SIGNING_KEY  (from step 1)")
    print("  3. Redeploy. The yellow test-mode boxes go away.")


if __name__ == "__main__":
    main()
