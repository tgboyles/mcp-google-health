#!/usr/bin/env python3
"""Check Google Health API access: read steps, then log and delete one test meal.

Uses only the standard library. Tokens stay in memory and are never saved.

    python3 scripts/check_access.py .secrets/client.json
"""
import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone

API = "https://health.googleapis.com/v4"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE_PREFIX = "https://www.googleapis.com/auth/googlehealth."
SCOPES = [
    SCOPE_PREFIX + name
    for name in (
        "activity_and_fitness.readonly",
        "nutrition.readonly",
        "nutrition.writeonly",
    )
]
LOGIN_TIMEOUT_SECONDS = 180


class CheckFailed(Exception):
    pass


def request(method, url, token=None, body=None, form=None):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise CheckFailed(f"{method} {url} returned {error.code}:\n{detail}") from None
    except OSError as error:
        raise CheckFailed(f"{method} {url} failed: {error}") from None


def sign_in(client):
    """Run the OAuth desktop flow with PKCE and return an access token."""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    result = {}

    class Callback(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if query.get("state") != state:
                self.send_error(400, "Unexpected request")
                return
            result.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and return to the terminal.")

        def log_message(self, *args):
            pass  # The callback URL contains the authorization code.

    with http.server.HTTPServer(("127.0.0.1", 0), Callback) as server:
        redirect_uri = f"http://127.0.0.1:{server.server_port}"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "consent",
        })
        print(f"Opening your browser to sign in. If it does not open, visit:\n{url}\n")
        webbrowser.open(url)
        server.timeout = 1
        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        while not result and time.monotonic() < deadline:
            server.handle_request()

    if not result:
        raise CheckFailed("Sign-in timed out.")
    if "code" not in result:
        raise CheckFailed(f"Sign-in failed: {result.get('error', 'no code returned')}")

    tokens = request("POST", TOKEN_URL, form={
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "code": result["code"],
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    })
    missing = set(SCOPES) - set(tokens.get("scope", "").split())
    if missing:
        names = ", ".join(sorted(s.replace(SCOPE_PREFIX, "") for s in missing))
        raise CheckFailed(f"Not all permissions were granted. Missing: {names}")
    return tokens["access_token"]


def civil(day):
    return {"date": {"year": day.year, "month": day.month, "day": day.day},
            "time": {"hours": 0, "minutes": 0, "seconds": 0, "nanos": 0}}


def daily_steps(token, days=7):
    """Return (date, steps) pairs, newest first. Steps is None when not recorded."""
    tomorrow = datetime.now().date() + timedelta(days=1)
    response = request(
        "POST", f"{API}/users/me/dataTypes/steps/dataPoints:dailyRollUp", token,
        {"range": {"start": civil(tomorrow - timedelta(days=days)), "end": civil(tomorrow)},
         "windowSizeDays": 1})
    rows = []
    for point in response.get("rollupDataPoints", []):
        date = point["civilStartTime"]["date"]
        count = point.get("steps", {}).get("countSum")
        rows.append((f"{date['year']}-{date['month']:02}-{date['day']:02}", count))
    return rows


def create_test_meal(token):
    """Log a 1 kcal snack and return its resource name.

    Never retried: the API ignores client IDs, so a retry could create a duplicate.
    """
    start = datetime.now().astimezone().replace(microsecond=0) - timedelta(minutes=5)
    offset = f"{int(start.utcoffset().total_seconds())}s"

    def stamp(moment):
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    operation = request(
        "POST", f"{API}/users/me/dataTypes/nutrition-log/dataPoints", token,
        {"nutritionLog": {
            "interval": {"startTime": stamp(start), "startUtcOffset": offset,
                         "endTime": stamp(start + timedelta(minutes=1)),
                         "endUtcOffset": offset},
            "foodDisplayName": "API access test (safe to delete)",
            "mealType": "SNACK",
            "energy": {"kcal": 1},
            "totalCarbohydrate": {"grams": 0},
            "totalFat": {"grams": 0},
            "nutrients": [{"nutrient": "PROTEIN", "quantity": {"grams": 0.25}}],
        }})
    name = operation.get("response", {}).get("name")
    if not name:
        raise CheckFailed(
            "The write returned no entry name, so it cannot be cleaned up automatically. "
            "Look for 'API access test' in Google Health.\n" + json.dumps(operation, indent=2))
    return name


def delete_meal(token, name):
    operation = request(
        "POST", f"{API}/users/me/dataTypes/nutrition-log/dataPoints:batchDelete", token,
        {"names": [name]})
    if operation.get("error") or not operation.get("done"):
        raise CheckFailed("Delete was not confirmed:\n" + json.dumps(operation, indent=2))


def run(token):
    request("GET", f"{API}/users/me/identity", token)
    print("PASS  Account is linked to Google Health")

    rows = daily_steps(token)
    print(f"PASS  Read steps ({len(rows)} days returned)")
    for date, count in rows:
        print(f"        {date}  {count if count is not None else 'not recorded'}")

    name = create_test_meal(token)
    print("PASS  Logged a test meal")
    try:
        meal = request("GET", f"{API}/{name}", token)
        kcal = meal.get("nutritionLog", {}).get("energy", {}).get("kcal")
        if kcal != 1:
            raise CheckFailed(f"Read the meal back with {kcal} kcal, expected 1.")
        print("PASS  Read the test meal back")
    finally:
        try:
            delete_meal(token, name)
        except CheckFailed:
            print(f"FAIL  Test meal was NOT deleted: {name}", file=sys.stderr)
            raise
        print("PASS  Deleted the test meal")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("client_json", help="Desktop OAuth client file from Google Cloud")
    args = parser.parse_args()
    try:
        with open(args.client_json) as file:
            client = json.load(file).get("installed")
        if not client:
            raise CheckFailed("This is not a Desktop app OAuth client file.")
        run(sign_in(client))
    except (CheckFailed, OSError, ValueError) as error:
        print(f"FAIL  {error}", file=sys.stderr)
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
