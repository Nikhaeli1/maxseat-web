"""
sms_gateway.py - check the MaxSeat texting phone.

The phone is an Android phone with a SIM, running the free "SMS Gateway for Android" app
(https://sms-gate.app) in Cloud server mode. The website hands it the 6-digit confirmation
codes, and the phone texts them to people.

Your username and password are on the app's Home tab (Cloud server section).
If your username starts with a dash, write it as --user=-ABCDE (with the = sign).

    py sms_gateway.py --user=USERNAME --pass=PASSWORD --test 09171234567
        texts that number from the phone, to check it can send

    py sms_gateway.py --user=USERNAME --pass=PASSWORD --list
        shows where the phone forwards texts it RECEIVES (not needed for MaxSeat)

    py sms_gateway.py --user=USERNAME --pass=PASSWORD --remove
        stops the phone forwarding received texts to the website (an older setup used this)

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
    ap = argparse.ArgumentParser(description="Check the MaxSeat texting phone.")
    ap.add_argument("--user", required=True, help="username from the app's Home tab")
    ap.add_argument("--pass", dest="password", required=True, help="password from the app's Home tab")
    ap.add_argument("--site", default=SITE, help=f"website address (default {SITE})")
    ap.add_argument("--test", metavar="NUMBER", help="send a test text to this number")
    ap.add_argument("--list", action="store_true", help="show where the phone forwards received texts")
    ap.add_argument("--remove", action="store_true", help="stop forwarding received texts to the website")
    a = ap.parse_args()

    if a.test:
        num = ph_number(a.test)
        if not num:
            sys.exit("Enter a Philippine mobile number, like 09171234567.")
        call("POST", "/messages", a.user, a.password, {
            "textMessage": {"text": "MaxSeat: your texting phone is set up and working."},
            "phoneNumbers": [num], "ttl": 600,
        })
        print(f"Sent. A text should reach {num} within a minute.")
        print("If it doesn't: open the app on the phone, check the service is running, and check the SIM has load.")
        return

    if a.list or a.remove:
        _, hooks = call("GET", "/webhooks", a.user, a.password)
        hooks = hooks or []
        target = a.site.rstrip("/") + "/api/sms/incoming"
        if a.list:
            if not hooks:
                print("The phone isn't forwarding received texts anywhere. That's fine for MaxSeat.")
            for h in hooks:
                print(f"{h.get('event'):<16} {h.get('url')}")
            return
        ours = [h for h in hooks if h.get("url") == target]
        for h in ours:
            call("DELETE", f"/webhooks/{h['id']}", a.user, a.password)
        print("Removed. The phone no longer forwards received texts." if ours else "Nothing to remove.")
        return

    print("Add --test 09XXXXXXXXX to send a test text. Run with -h to see all options.")


if __name__ == "__main__":
    main()
