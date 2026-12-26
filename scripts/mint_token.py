#!/usr/bin/env python3
"""Development only: JWT_SECRET=... scripts/mint_token.py alice"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time


def mint(user: str, secret: str, ttl: int = 3600) -> str:
    def encode(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    claims = {"sub": user, "iss": "issuehub", "aud": "issue-api", "exp": int(time.time()) + ttl}
    signing = f"{encode(b'{\"alg\":\"HS256\",\"typ\":\"JWT\"}')}.{encode(json.dumps(claims).encode())}"
    return f"{signing}.{encode(hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest())}"


if __name__ == "__main__":
    print(mint(sys.argv[1], os.environ["JWT_SECRET"]))
