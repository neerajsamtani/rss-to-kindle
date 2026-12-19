"""Cognito triggers for initial federation and every subsequent token issuance."""

import os

import boto3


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
        address = attrs.get("email", "").lower()
        if not address or attrs.get("email_verified") != "true":
            raise ValueError("A verified Google email is required.")
        if os.environ.get("ACCESS") == "invited":
            table = boto3.resource("dynamodb").Table(os.environ["JOBS"])
            admin = address == owner
            if not admin:
                invites = table.get_item(Key={"id": "invitations"}, ConsistentRead=True).get(
                    "Item", {}
                )
                if address not in invites.get("emails", []):
                    raise ValueError("Ask the library owner for an invitation.")
            if source.startswith("TokenGeneration_"):
                table.put_item(
                    Item={"id": "member#" + attrs["sub"], "email": address, "admin": admin}
                )
            return event
        if address == owner:
            return event
    raise ValueError("This account cannot access the library.")
