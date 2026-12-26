"""Opaque, signed pagination cursors bound to one project."""

import base64
import hashlib
import hmac

from .errors import Invalid


class CursorCodec:
    def __init__(self, secret: str):
        self._secret = secret.encode()

    def _sign(self, project: str, seq: str) -> str:
        return hmac.new(self._secret, f"{project}:{seq}".encode(), hashlib.sha256).hexdigest()[:32]

    def encode(self, project: str, seq: int) -> str:
        raw = f"{seq}.{self._sign(project, str(seq))}"
        return base64.urlsafe_b64encode(raw.encode()).decode()

    def decode(self, project: str, cursor: str) -> int:
        try:
            seq, sig = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii").split(".")
        except ValueError:
            raise Invalid("invalid cursor") from None
        if not hmac.compare_digest(sig, self._sign(project, seq)):
            raise Invalid("invalid cursor")
        return int(seq)
