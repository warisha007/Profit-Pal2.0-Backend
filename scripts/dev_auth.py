"""Local development sign-in: a throwaway signing key and tokens, so the API can be exercised
without a Supabase project (e.g. offline or in CI). Refuses to run in production.

    python -m scripts.dev_auth init
    python -m scripts.dev_auth token --sub dev-user-1 --email you@example.com [--name "You"]

Point the API at the generated key set with AUTH_JWKS_FILE=.dev-auth/jwks.json.
"""

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm

from app.core.config import get_settings

KEY_DIR = Path(".dev-auth")
PRIVATE_KEY_FILE = KEY_DIR / "private_key.pem"
JWKS_FILE = KEY_DIR / "jwks.json"


def init_keys() -> int:
    if PRIVATE_KEY_FILE.exists():
        print(f"Keys already exist in {KEY_DIR}/")
        return 0
    private_key = Ed25519PrivateKey.generate()
    public_jwk = OKPAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    public_jwk.update(kid=uuid.uuid4().hex[:16], alg="EdDSA", use="sig")

    KEY_DIR.mkdir(exist_ok=True)
    PRIVATE_KEY_FILE.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    JWKS_FILE.write_text(json.dumps({"keys": [public_jwk]}, indent=2), encoding="utf-8")
    print(f"Created {PRIVATE_KEY_FILE} and {JWKS_FILE}")
    return 0


def issue_token(subject: str, email: str, name: str | None, minutes: int) -> int:
    settings = get_settings()
    if settings.is_production:
        print("Refusing to issue development tokens in production.", file=sys.stderr)
        return 1
    if not PRIVATE_KEY_FILE.exists():
        print("Run `python -m scripts.dev_auth init` first.", file=sys.stderr)
        return 1

    private_key = serialization.load_pem_private_key(PRIVATE_KEY_FILE.read_bytes(), password=None)
    key_id = json.loads(JWKS_FILE.read_text(encoding="utf-8"))["keys"][0]["kid"]
    now = int(time.time())
    claims: dict[str, object] = {
        "sub": subject,
        "email": email,
        "iss": settings.auth_issuer,
        "aud": settings.auth_audience,
        "iat": now,
        "exp": now + minutes * 60,
        "amr": [{"method": "password", "timestamp": now}],  # as Supabase sends
    }
    if name:
        claims["name"] = name
    print(jwt.encode(claims, private_key, algorithm="EdDSA", headers={"kid": key_id}))  # type: ignore[arg-type]
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="generate a local signing key")
    token = commands.add_parser("token", help="print a signed access token")
    token.add_argument("--sub", required=True, help="user ID at the identity provider")
    token.add_argument("--email", required=True)
    token.add_argument("--name")
    token.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args()

    if args.command == "init":
        return init_keys()
    return issue_token(args.sub, args.email, args.name, args.minutes)


if __name__ == "__main__":
    sys.exit(main())
