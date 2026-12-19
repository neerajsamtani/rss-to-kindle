"""Cognito triggers for initial federation and every subsequent token issuance."""

import os


def authorize(event, context):
    owner = os.environ["GOOGLE_OWNER"]
    source = event["triggerSource"]
    google = event["userName"].lower().startswith("google_")
    if not owner:
        # Reject federated logins even during a configuration rollback.
        if not google and source != "PreSignUp_ExternalProvider":
            return event
    elif google and (
        source == "PreSignUp_ExternalProvider" or source.startswith("TokenGeneration_")
    ):
        attrs = event["request"]["userAttributes"]
        if attrs.get("email_verified") == "true" and attrs.get("email", "").lower() == owner:
            return event
    raise ValueError("This account cannot access the library.")
