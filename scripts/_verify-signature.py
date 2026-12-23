#!/usr/bin/env python3
"""Verify <file> against <file>.sig and the committed RELEASE_PUBLIC_KEY_B64.

    scripts/_verify-signature.py <file>

The one signature gate of the release scripts: it checks with the exact key the
in-app updater holds, so nothing the updater would reject gets published. Exits
non-zero on a mismatch.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# This tree's key, not that of a finbreak copy installed in the venv.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from finbreak.services.update_key import RELEASE_PUBLIC_KEY_B64


def main(signed: Path) -> None:
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(RELEASE_PUBLIC_KEY_B64))
    signature = signed.with_name(signed.name + ".sig").read_bytes()
    try:
        key.verify(signature, signed.read_bytes())
    except InvalidSignature:
        sys.exit(f"release: {signed.name} FAILED SIGNATURE VERIFICATION — refusing it")
    print(f"release: {signed.name} verified against the committed public key")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
