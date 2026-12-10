"""Verify the current Cognito account before voice features access user data."""
import os
from functools import lru_cache
from urllib.parse import urlsplit

import jwt

class VoiceIdentityError(ValueError):
    """Generic, non-sensitive identity verification failure."""

class CognitoVoiceIdentity:
    def __init__(self, issuer, audiences, signing_keys=None):
        parsed = urlsplit(issuer)
        if (parsed.scheme != "https" or not parsed.hostname
            or not parsed.hostname.startswith("cognito-idp.")
            or not parsed.hostname.endswith(".amazonaws.com")
            or not parsed.path.strip("/") or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not audiences):
            raise VoiceIdentityError("Voice identity verification is not configured.")
        self.issuer = issuer
        self.audiences = list(audiences)
        self.keys = signing_keys or jwt.PyJWKClient(issuer + "/.well-known/jwks.json", timeout=4)

    def verify(self, token, requested_user_id=None):
        if not isinstance(token, str) or len(token) > 16384 or token.count(".") != 2:
            raise VoiceIdentityError("Voice authentication failed.")
        try:
            if jwt.get_unverified_header(token).get("alg") != "RS256":
                raise VoiceIdentityError("Voice authentication failed.")
            key = self.keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key=key.key, algorithms=["RS256"], issuer=self.issuer,
                                audience=self.audiences, options={"require": [
                                    "iss", "aud", "sub", "exp", "iat", "token_use"
                                ]})
        except jwt.PyJWTError:
            raise VoiceIdentityError("Voice authentication failed.") from None
        verified_user_id = claims.get("sub")
        if (claims.get("token_use") != "id" or not isinstance(verified_user_id, str)
            or not verified_user_id or (requested_user_id is not None and requested_user_id != verified_user_id)):
            raise VoiceIdentityError("Voice authentication failed.")
        return verified_user_id

@lru_cache(maxsize=1)
def runtime_verifier():
    issuer = os.environ.get("CLARITY_VOICE_COGNITO_ISSUER", "").rstrip("/")
    audiences = tuple(a.strip() for a in os.environ.get("CLARITY_VOICE_COGNITO_AUDIENCES", "").split(",") if a.strip())
    return CognitoVoiceIdentity(issuer, audiences)

def resolve_voice_user_id(token, requested_user_id):
    return runtime_verifier().verify(token, requested_user_id)
