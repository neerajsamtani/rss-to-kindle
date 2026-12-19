"""Only the Cognito trigger and the operator can establish a membership."""

import os

from . import store
from .preferences import email


def member(user):
    if os.environ.get("ACCESS") != "invited":
        return {"admin": False}
    record = store.get("member#" + user)
    if not record or not (record.get("admin") or record["email"] in invitations()):
        return None
    return record


def invitations():
    return sorted((store.get("invitations") or {}).get("emails", []))


def change(data):
    address = email(data.get("email"))
    remove = data.get("remove", False)
    if not isinstance(remove, bool):
        raise ValueError("Invalid invitation.")
    table = store.jobs()
    try:
        table.update_item(
            Key={"id": "invitations"},
            UpdateExpression=("DELETE" if remove else "ADD") + " emails :email",
            ConditionExpression="attribute_not_exists(emails) OR size(emails) < :limit",
            ExpressionAttributeValues={":email": {address}, ":limit": 51 if remove else 50},
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("The library supports up to 50 invitations.") from None
    return invitations()
