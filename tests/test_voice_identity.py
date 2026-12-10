import time
import unittest
from types import SimpleNamespace

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from src.voice_identity import CognitoVoiceIdentity, VoiceIdentityError


class TestCognitoVoiceIdentity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.issuer = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example"
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.keys = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=cls.private_key.public_key()))
        cls.verify = CognitoVoiceIdentity(cls.issuer, ["web", "native"], cls.keys).verify

    def token(self, **fields):
        signing_key = fields.pop("key", self.private_key)
        now = int(time.time())
        claims = {"iss": self.issuer, "sub": "synthetic-user-a", "aud":"web",
                  "token_use":"id", "iat":now, "exp":now + 300}
        claims.update(fields)
        return jwt.encode(claims, signing_key, algorithm="RS256")

    def test_verified_account_is_authoritative(self):
        self.assertEqual(self.verify(self.token(), None), "synthetic-user-a")
        self.assertEqual(self.verify(self.token(aud="native"), "synthetic-user-a"), "synthetic-user-a")
        with self.assertRaises(VoiceIdentityError):
            self.verify(self.token(), "synthetic-user-b")

    def test_invalid_claims_and_absent_or_untrusted_tokens_fail_closed(self):
        cases = [None, "", self.token(key=self.other_key), self.token(aud="other"),
                 self.token(iss="https://invalid.test"), self.token(exp=int(time.time())-1),
                 self.token(token_use="access"),
                 jwt.encode({"sub":"synthetic-user-a"}, "untrusted-signing-key-long-enough",
                            algorithm="HS256")]
        for token in cases:
            with self.subTest(kind=type(token).__name__):
                with self.assertRaises(VoiceIdentityError):
                    self.verify(token, None)

if __name__ == "__main__":
    unittest.main()
