"""send_keygen.py — make the Ed25519 key pair that signs "Send this reply" taps (send_approval.py).

Writes the private seed (base64, one line) to the key path send_approval reads (mode 0600) and the public key (raw 32
bytes, base64, one line) beside it as <key>.pub, which is what the sending device's helper is built with. Refuses to
overwrite an existing key: a new key is a new key id (rotation). Prints only the two paths and the key id.
Usage: send_keygen.py [--key-id <id>]
"""
from __future__ import annotations

import argparse
import base64
import os
import sys

import send_approval


def make(key_id: str, path: str) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    if os.path.exists(path) or os.path.exists(path + ".pub"):
        raise FileExistsError(f"{path} exists: a new key needs a new key id")
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    k = Ed25519PrivateKey.generate()
    seed = k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(base64.b64encode(seed).decode() + "\n")
        with open(path + ".pub", "w") as f:
            f.write(base64.b64encode(pub).decode() + "\n")
    except BaseException:
        for p in (path, path + ".pub"):          # a half-written pair would block this key id for good
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass
        raise
    return path + ".pub"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-id", default=send_approval.KEY_ID)
    a = ap.parse_args()
    p = send_approval.key_path(a.key_id)
    try:
        pub = make(a.key_id, p)
    except FileExistsError as e:
        print(f"refused: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"key_id={a.key_id}\nprivate={p}\npublic={pub}")
