"""Run only inside a fresh GitHub Actions Compose project with disposable state."""
import http.cookiejar
import json
import os
from pathlib import Path
import sys
import urllib.request


def run(action):
    assert os.environ.get("GITHUB_ACTIONS") == "true" and action in ("setup", "login")
    url = "http://127.0.0.1:18967"
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def api(path, payload=None):
        request = urllib.request.Request(url + "/api/" + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Origin": url, "Content-Type": "application/json", "X-Pulse": "1"})
        with client.open(request, timeout=10) as response:
            return json.load(response)

    secret = os.environ["PULSE_PASSWORD"]
    credentials = {"username": "ci-admin", "password": secret[:20]}
    assert api("auth/status")["setup"] == (action == "setup")
    if action == "setup":
        credentials["setup_password"] = secret
    api("auth/" + action, credentials)
    assert api("auth/status")["user"]["role"] == "admin"
    info = api("system/version")
    assert info["enabled"] and info["repo"] == "chengup00/Pulse"
    assert info["current"] == Path("VERSION").read_text("ascii").strip()
    print("Compose", action, "and version management OK")


if __name__ == "__main__":
    run(sys.argv[1])
