"""Where the keys live (ADR 0014).

- The **master key** (KEK, 32 bytes) never goes in the database. It comes from
  `KIAKIA_MASTER_KEY` (base64url) if set, for servers and CI; otherwise from the **macOS
  Keychain** (service "kiakia", account "master-key"), created there on first use. It is passed
  to `security` on stdin, never as a command-line argument other programs could see.
- **Data keys** (DEKs) are random, wrapped with the master key (AES-256-GCM) and stored in the
  `encryption_keys` table. Rotating the master key only means re-wrapping these rows.

Losing the master key means losing the encrypted details (that is the point), so ADR 0014
explains how to back it up (Keychain is included in Time Machine and iCloud Keychain).
"""

import base64
import os
import secrets
import subprocess
import sys

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from kiakia.config import ConfigError

_SERVICE, _ACCOUNT = "kiakia", "master-key"
_WRAP_AAD = b"kiakia:data-key:v1"


def decode_master_key(text: str) -> bytes:
    try:
        key = base64.urlsafe_b64decode(text.strip() + "=" * (-len(text.strip()) % 4))
    except ValueError:
        key = b""
    if len(key) != 32:
        raise ConfigError("KIAKIA_MASTER_KEY must be 32 random bytes, base64url-encoded.")
    return key


def master_key(configured: str) -> bytes:
    """The KEK: from settings if given, else from the macOS Keychain (made on first use)."""
    if configured:
        return decode_master_key(configured)
    if sys.platform != "darwin":
        raise ConfigError(
            "Set KIAKIA_MASTER_KEY (32 random bytes, base64url). On macOS it is kept in the Keychain."
        )
    found = subprocess.run(  # noqa: S603 (fixed program and arguments)
        ["/usr/bin/security", "find-generic-password", "-s", _SERVICE, "-a", _ACCOUNT, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode == 0:
        return decode_master_key(found.stdout)
    new = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    added = subprocess.run(  # the secret goes through stdin, not argv
        ["/usr/bin/security", "-i"],
        input=f"add-generic-password -s {_SERVICE} -a {_ACCOUNT} -l 'Kiakia master key' -w {new}\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if added.returncode != 0:
        raise ConfigError("Couldn't save Kiakia's master key in the Keychain. Set KIAKIA_MASTER_KEY instead.")
    return decode_master_key(new)


def data_keys(conn: psycopg.Connection, kek: bytes) -> dict[int, bytes]:
    """Every data key for this database, unwrapped. Makes the first one if there is none,
    under an advisory lock so two processes starting together don't make two."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('kiakia:data-key'))")
        cur.execute("SELECT id, wrapped FROM encryption_keys ORDER BY id")
        rows = cur.fetchall()
        if not rows:
            nonce = os.urandom(12)
            wrapped = nonce + AESGCM(kek).encrypt(nonce, secrets.token_bytes(32), _WRAP_AAD)
            cur.execute("INSERT INTO encryption_keys (wrapped) VALUES (%s) RETURNING id, wrapped", (wrapped,))
            rows = cur.fetchall()
    keys: dict[int, bytes] = {}
    for key_id, wrapped in rows:
        raw = bytes(wrapped)
        try:
            keys[int(key_id)] = AESGCM(kek).decrypt(raw[:12], raw[12:], _WRAP_AAD)
        except InvalidTag:
            raise ConfigError(
                "The master key doesn't match this database's data key (was KIAKIA_MASTER_KEY or the "
                "Keychain entry changed?). Restore the original master key; see docs/adr/0014."
            ) from None
    return keys
