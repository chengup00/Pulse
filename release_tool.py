"""Reproducible Pulse release. The private signing key never belongs in Git."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parent
TRUST = ROOT / "update-trust.json"
SIGNING = Path(os.environ.get("PULSE_SIGNING_KEY_FILE") or Path.home() / ".pulse-signing" / "chengup00-Pulse.key")
REPO = "chengup00/Pulse"
FILES = {"VERSION", "requirements.txt", "app.py", "monitor.py", "insights.py", "passive.py",
         "precise.py", "pulse_analytics.py", "subapi.py", "quality.py", "updater.py", "fingerprint.py"}


def init_key():
    if TRUST.exists() or SIGNING.exists() or ROOT in SIGNING.resolve().parents:
        raise SystemExit("Use the existing signing key and trust file. Never place the key in this repository.")
    key = Ed25519PrivateKey.generate()
    SIGNING.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with os.fdopen(os.open(SIGNING, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
        out.write(key.private_bytes_raw())
    trust = {"repo": REPO, "public_key": base64.b64encode(key.public_key().public_bytes_raw()).decode()}
    TRUST.write_bytes((json.dumps(trust, indent=2) + "\n").encode())


def build(version):
    files = FILES | {f.relative_to(ROOT).as_posix() for f in (ROOT / "static").iterdir()
                     if f.is_file() and f.suffix in {".css", ".svg", ".js", ".html"}}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as z:
        for name in sorted(files):
            path = ROOT / name
            if path.is_symlink() or ROOT not in path.resolve().parents:
                raise ValueError("Unexpected path")
            body = path.read_text(encoding="utf8").encode("utf8")
            if name.endswith(".py"):
                compile(body, name, "exec")
            if name == "VERSION" and body.strip().decode() != version:
                raise ValueError("VERSION does not match tag")
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            z.writestr(entry, body)
    return stream.getvalue()


def release(token, sign):
    trust = json.loads(TRUST.read_text("utf8"))
    if not re.fullmatch(r"v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", token):
        raise SystemExit("Expected a stable version such as v1.0.0")
    archive = build(token)
    info = {"version": token, "repo": trust["repo"], "sha256": hashlib.sha256(archive).hexdigest(),
            "schema": 1, "runtime": 1}
    body = json.dumps(info, sort_keys=True, separators=(",", ":")).encode()
    public = Ed25519PublicKey.from_public_bytes(base64.b64decode(trust["public_key"], validate=True))
    sig_path = ROOT / "release.sig"
    if sign:
        if ROOT in SIGNING.resolve().parents:
            raise SystemExit("Signing key must be outside repository")
        key = Ed25519PrivateKey.from_private_bytes(SIGNING.read_bytes())
        sig = key.sign(body)
        public.verify(sig, body)
        sig_path.write_bytes(base64.b64encode(sig) + b"\n")
    sig = base64.b64decode(sig_path.read_bytes().strip(), validate=True)
    public.verify(sig, body)
    out = ROOT / "release"
    out.mkdir(exist_ok=True)
    (out / "pulse.sig").write_bytes(base64.b64encode(sig))
    (out / "pulse.json").write_bytes(body)
    (out / "pulse.zip").write_bytes(archive)
    print("Verified", token, info["sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "sign", "verify"))
    parser.add_argument("--tag", default=(ROOT / "VERSION").read_text("ascii").strip())
    args = parser.parse_args()
    if args.action == "init":
        init_key()
    else:
        release(args.tag, args.action == "sign")
