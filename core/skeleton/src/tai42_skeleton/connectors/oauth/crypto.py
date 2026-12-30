"""AES-GCM-256 wrap/unwrap for the connector engine's sealed blobs.

Blob layout: [1-byte format version] || [12-byte nonce] || [ciphertext + 16-byte
GCM tag]. The leading version byte (``0x01``) names the blob format version, so a
reader detects a blob written in a different format instead of misreading it.
Encryption always uses the current ``CONNECTORS_KEK``; decryption trial-decrypts a
key ring — the current key followed by any ``CONNECTORS_KEK_PREVIOUS`` keys — so a KEK
rotation can serve blobs still under a superseded key until the re-encrypt sweep
converges. Every blob is bound through its associated data (``aad``) to the one record it
was sealed for, a stored row or an in-flight flow, so it opens in no other's place.
"""

from __future__ import annotations

import os
from typing import ClassVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from tai42_contract.connectors.errors import ConnectorError
from tai42_contract.errors import ErrorKind

from tai42_skeleton.connectors.settings import connector_crypto_secrets

_KEK_FORMAT_VERSION = 0x01
_NONCE_LEN = 12
_TAG_LEN = 16


class ConnectorKeyConfigError(ConnectorError):
    """A key the connectors need is missing or malformed at use time; the text names its setting, never its value.

    ``code`` is the machine-readable word of the refusal.
    """

    # A capability this deployment cannot serve until configured.
    __tai_error_kind__ = ErrorKind.UNAVAILABLE

    code: ClassVar[str]


class ConnectorEncryptionConfigError(ConnectorKeyConfigError):
    """Raised when CONNECTORS_KEK, or a key of CONNECTORS_KEK_PREVIOUS, is missing or malformed at use time."""

    code = "connectors-kek-misconfigured"


class ConnectorStateKeyConfigError(ConnectorKeyConfigError):
    """Raised when CONNECTORS_STATE_HMAC_KEY is missing or malformed at use time."""

    code = "connectors-state-key-misconfigured"


class ConnectorBlobUnreadableError(ConnectorError):
    """Raised when no key of the decrypt ring opens a sealed blob."""


def ensure_kek() -> bytes:
    """Return the current KEK used to encrypt blobs, or raise a config error."""
    try:
        return connector_crypto_secrets().require_kek_bytes()
    except (RuntimeError, ValueError) as exc:
        raise ConnectorEncryptionConfigError(str(exc)) from exc


def ensure_decrypt_ring() -> list[bytes]:
    """Return the decrypt key ring — the current KEK first, then any previous KEKs.

    Raises a config error when the current KEK is missing/malformed.
    """
    try:
        return connector_crypto_secrets().require_decrypt_ring_bytes()
    except (RuntimeError, ValueError) as exc:
        raise ConnectorEncryptionConfigError(str(exc)) from exc


def ensure_state_hmac_key() -> bytes:
    """Return the key that signs the OAuth state, or raise a config error."""
    try:
        return connector_crypto_secrets().require_state_hmac_key_bytes()
    except (RuntimeError, ValueError) as exc:
        raise ConnectorStateKeyConfigError(str(exc)) from exc


def _aad(aad: str) -> bytes:
    return aad.encode("ascii")


def encrypt(plaintext: bytes, *, aad: str) -> bytes:
    """Wrap ``plaintext`` under the current KEK, binding ``aad`` as associated data."""
    if not isinstance(plaintext, (bytes, bytearray)):
        raise TypeError("plaintext must be bytes")
    kek = ensure_kek()
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(kek).encrypt(nonce, bytes(plaintext), _aad(aad))
    return bytes([_KEK_FORMAT_VERSION]) + nonce + ct


def _decrypt_with_ring(blob: bytes, *, aad: str, ring: list[bytes]) -> tuple[bytes, int]:
    """Trial-decrypt ``blob`` against ``ring``, returning ``(plaintext, ring_index)`` for the first opener.

    ``ring`` is ordered current key first, then each previous key.
    A blob no ring key can open raises :class:`ConnectorBlobUnreadableError` rather than
    returning a silently-undecrypted blob. The shape/version guards run
    before any key is tried, so a wrong format fails as a ``ValueError`` (not a tag
    mismatch).
    """
    if not isinstance(blob, (bytes, bytearray)):
        raise TypeError("blob must be bytes")
    blob = bytes(blob)
    if len(blob) < 1 + _NONCE_LEN + _TAG_LEN:
        raise ValueError("blob too short to contain version+nonce+tag")
    version = blob[0]
    if version != _KEK_FORMAT_VERSION:
        raise ValueError(f"unsupported connector token-blob format version byte: {version:#04x}")
    nonce, ct = blob[1 : 1 + _NONCE_LEN], blob[1 + _NONCE_LEN :]
    associated = _aad(aad)
    for index, key in enumerate(ring):
        try:
            return AESGCM(key).decrypt(nonce, ct, associated), index
        except InvalidTag:
            continue
    raise ConnectorBlobUnreadableError(
        "no key of the CONNECTORS_KEK ring opens this blob: "
        "a wrong CONNECTORS_KEK, a corrupted blob or a blob sealed for another record"
    )


def decrypt(blob: bytes, *, aad: str) -> bytes:
    """Unwrap ``blob`` via the decrypt key ring, with ``aad`` as associated data."""
    plaintext, _ = _decrypt_with_ring(blob, aad=aad, ring=ensure_decrypt_ring())
    return plaintext


def decrypt_reporting_key(blob: bytes, *, aad: str) -> tuple[bytes, bool]:
    """Decrypt via the ring, returning ``(plaintext, under_current_key)``.

    Used by the re-encrypt sweep to skip a blob already under the current key: the
    current key is ring index 0, so ``under_current_key`` is ``True`` only when the
    current key opened the blob.
    """
    plaintext, index = _decrypt_with_ring(blob, aad=aad, ring=ensure_decrypt_ring())
    return plaintext, index == 0
