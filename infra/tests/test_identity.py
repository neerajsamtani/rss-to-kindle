import os
import unittest
from unittest.mock import patch

from infra.identity.owner import authorize


@patch.dict(os.environ, GOOGLE_OWNER="reader@example.com")
class OwnerTests(unittest.TestCase):
    def event(self, source, name="Google_123", email="Reader@example.com", verified="true"):
        return {
            "triggerSource": source,
            "userName": name,
            "request": {"userAttributes": {"email": email, "email_verified": verified}},
        }

    def test_verified_owner_only(self):
        for source in (
            "PreSignUp_ExternalProvider",
            "TokenGeneration_HostedAuth",
            "TokenGeneration_RefreshTokens",
        ):
            event = self.event(source)
            self.assertIs(authorize(event, None), event)
            for values in (
                {"name": "other"},
                {"email": "stranger@example.com"},
                {"verified": "false"},
                {"email": ""},
            ):
                with self.assertRaises(ValueError):
                    authorize(self.event(source, **values), None)

    def test_unconfigured_pool_blocks_everyone(self):
        with patch.dict(os.environ, GOOGLE_OWNER=""):
            for source in ("PreSignUp_AdminCreateUser", "TokenGeneration_Authentication"):
                event = self.event(source, name="local")
                with self.assertRaises(ValueError):
                    authorize(event, None)
            for source in ("PreSignUp_ExternalProvider", "TokenGeneration_RefreshTokens"):
                with self.assertRaises(ValueError):
                    authorize(self.event(source), None)
