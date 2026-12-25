"""Private account settings. Only secret fields go to versioned SecureStrings."""

import json
import os
import re
from datetime import UTC, date, datetime

import boto3

from . import store

GMAIL = "smtp.gmail.com"
SECRET_FIELDS = (
    "sender_password",
    "substack_session_cookie",
    "substack_connect_cookies",
    "openrouter_key",
)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")


def email(value):
    if not isinstance(value, str) or len(value) > 254 or not EMAIL.fullmatch(value):
        raise ValueError("Enter a valid email address.")
    return value.lower()


def profile(user):
    return store.get("settings#" + user) or {"id": "settings#" + user}


def mode(info):
    if info.get("delivery") == "smtp" and info.get("smtp_host", GMAIL) == GMAIL:
        return "smtp"
    return "preview"


def scheduled(info):
    return info.get("scheduled", False)


def warnings(info):
    today = datetime.now(UTC).date()
    result = []
    for name, expiry in sorted(info.get("expiries", {}).items()):
        days = (date.fromisoformat(expiry) - today).days
        if days <= 14:
            label = "Substack session" if name == "session" else name
            when = "expired on" if days < 0 else "expires on"
            result.append(f"{label} {when} {expiry}.")
    return result


def public(info):
    return {
        "kindle_email": info.get("kindle_email", ""),
        "sender_email": info.get("sender_email", ""),
        "password_saved": info.get("password_saved", False),
        "cookies": info.get("cookies", False),
        "openrouter_saved": info.get("openrouter_saved", False),
        "connected": info.get("connected", []),
        "delivery": mode(info),
        "scheduled": scheduled(info),
        "expiries": info.get("expiries", {}),
        "warnings": warnings(info),
        "notify": info.get("notify", False),
        "revision": int(info.get("revision", 0)),
    }


def parameter(user):
    return os.environ["CONFIG"] + "/users/" + store.digest(user)


def secrets(user, info):
    if not info.get("version"):
        return {}
    value = boto3.client("ssm").get_parameter(
        Name=f"{parameter(user)}:{info['version']}", WithDecryption=True
    )
    return json.loads(value["Parameter"]["Value"])


def save(user, data):
    previous = profile(user)
    revision = int(previous.get("revision", 0))
    if data.get("revision", 0) != revision:
        raise ValueError("Settings changed. Reopen Settings to load them.")
    info = previous.copy()
    allowed = {
        "kindle_email",
        "sender_email",
        "delivery",
        "scheduled",
        "expiries",
        "notify",
        "revision",
        *SECRET_FIELDS,
    }
    if data.keys() - allowed:
        raise ValueError("Unsupported setting.")
    for field in ("kindle_email", "sender_email"):
        if field in data:
            info[field] = "" if data[field] == "" else email(data[field])
    if info.get("kindle_email") and not re.fullmatch(
        r".+@(?:free\.)?kindle\.(?:com|cn|co\.jp|de|fr|it|es|co\.uk|com\.au|com\.br|ca|in)",
        info["kindle_email"],
    ):
        raise ValueError("Enter your Send to Kindle address, such as reader@kindle.com.")
    for field in ("scheduled", "notify"):
        if field in data:
            if not isinstance(data[field], bool):
                raise ValueError("Invalid preference.")
            info[field] = data[field]
    if "delivery" in data:
        if data["delivery"] not in ("preview", "smtp"):
            raise ValueError("Invalid delivery option.")
        info["delivery"] = data["delivery"]
    info.update(smtp_host=GMAIL)
    info.pop("days", None)
    private = secrets(user, previous)
    if (
        previous.get("sender_email") != info.get("sender_email")
        or previous.get("smtp_host", GMAIL) != GMAIL
    ):
        private.pop("sender_password", None)
    for field in SECRET_FIELDS:
        if field not in data:
            continue
        value = data[field]
        if field == "substack_connect_cookies":
            if not isinstance(value, dict) or any(
                not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+", k) for k in value
            ):
                raise ValueError("Use a JSON object mapping publication domains to cookies.")
            values = value.values()
        else:
            values = [value]
        if any(not isinstance(v, str) or not v.isascii() or not v.isprintable() for v in values):
            raise ValueError("Use single-line credentials.")
        if value:
            private[field] = value
        else:
            private.pop(field, None)
    if mode(info) == "smtp" and not (
        info.get("sender_email") and info.get("kindle_email") and private.get("sender_password")
    ):
        raise ValueError("Kindle delivery needs a destination, sender and app password.")
    if info.get("notify") and not (info.get("sender_email") and private.get("sender_password")):
        raise ValueError("Email reminders require your Gmail address and app password.")
    dates = data.get("expiries", previous.get("expiries", {}))
    if not isinstance(dates, dict):
        raise ValueError("Invalid cookie expiry dates.")
    keys = set(private.get("substack_connect_cookies", {}))
    if private.get("substack_session_cookie"):
        keys.add("session")
    info["expiries"] = {}
    for key in keys:
        value = dates.get(key)
        if value:
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("Enter a valid expiry date.")
            info["expiries"][key] = date.fromisoformat(value).isoformat()
    # Reuse the sparse pending index to find reminders without scanning job history.
    if info.get("notify") and info["expiries"]:
        info["pending"] = "reminders"
    else:
        info.pop("pending", None)
    payload = json.dumps(private)
    if len(payload.encode()) > 4096:
        raise ValueError("Credentials exceed 4 KiB. Remove unused publication cookies.")
    if (private or previous.get("version")) and (
        any(k in data for k in SECRET_FIELDS)
        or bool(private.get("sender_password")) != bool(previous.get("password_saved"))
    ):
        info["version"] = boto3.client("ssm").put_parameter(
            Name=parameter(user),
            Value=payload,
            Type="SecureString",
            Overwrite=True,
            Tier="Standard",
        )["Version"]
    info.update(
        password_saved=bool(private.get("sender_password")),
        cookies=bool(private.get("substack_session_cookie")),
        openrouter_saved=bool(private.get("openrouter_key")),
        connected=sorted(private.get("substack_connect_cookies", {})),
        revision=revision + 1,
    )
    table = store.jobs()
    try:
        table.put_item(
            Item=info,
            ConditionExpression="attribute_not_exists(id) OR #r = :r",
            ExpressionAttributeNames={"#r": "revision"},
            ExpressionAttributeValues={":r": revision},
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("Settings changed. Reopen Settings to load them.") from None
    return public(info)


def queue_reminders():
    """Run with the six-hour schedule even for readers without active feeds."""
    from boto3.dynamodb.conditions import Key

    options = {"IndexName": "pending", "KeyConditionExpression": Key("pending").eq("reminders")}
    table = store.jobs()
    while True:
        page = table.query(**options)
        for item in page["Items"]:
            user = item["id"].removeprefix("settings#")
            info = profile(user)
            if info.get("notify") and warnings(info):
                boto3.client("sqs").send_message(
                    QueueUrl=os.environ["QUEUE"], MessageBody="remind#" + user
                )
        if "LastEvaluatedKey" not in page:
            break
        options["ExclusiveStartKey"] = page["LastEvaluatedKey"]
