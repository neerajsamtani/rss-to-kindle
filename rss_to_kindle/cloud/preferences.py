"""Private account settings. Only secret fields go to versioned SecureStrings."""

import json
import os
import re

import boto3

from . import store

SERVERS = ("smtp.gmail.com", "smtp.mail.yahoo.com", "smtp.mail.me.com", "smtp.fastmail.com")
SECRET_FIELDS = ("sender_password", "substack_session_cookie", "substack_connect_cookies")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")


def email(value):
    if not isinstance(value, str) or len(value) > 254 or not EMAIL.fullmatch(value):
        raise ValueError("Enter a valid email address.")
    return value.lower()


def profile(user):
    return store.get("settings#" + user) or {"id": "settings#" + user}


def mode(info):
    allowed = os.environ["DELIVERY"]
    return allowed if info.get("delivery") == allowed else "preview"


def scheduled(info):
    return os.environ.get("SCHEDULED") == "yes" and info.get("scheduled", False)


def public(info):
    return {
        "kindle_email": info.get("kindle_email", ""),
        "sender_email": info.get("sender_email", ""),
        "smtp_host": info.get("smtp_host", SERVERS[0]),
        "servers": SERVERS,
        "password_saved": info.get("password_saved", False),
        "cookies": info.get("cookies", False),
        "connected": info.get("connected", []),
        "delivery": mode(info),
        "scheduled": scheduled(info),
        "can_send": os.environ["DELIVERY"] == "smtp",
        "can_schedule": os.environ.get("SCHEDULED") == "yes",
        "days": int(info.get("days", 3)),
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
        "smtp_host",
        "delivery",
        "scheduled",
        "days",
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
    host = data.get("smtp_host", info.get("smtp_host", SERVERS[0]))
    if host not in SERVERS:
        raise ValueError("Choose a supported SMTP server.")
    info.update(smtp_host=host, smtp_port=587)
    for field in ("scheduled", "days", "delivery"):
        if field in data:
            info[field] = data[field]
    if "days" in data and (type(data["days"]) is not int or not 1 <= data["days"] <= 30):
        raise ValueError("Choose a lookback between 1 and 30 days.")
    if not isinstance(info.get("scheduled", False), bool) or (
        info.get("scheduled") and not scheduled(info)
    ):
        raise ValueError("Automatic feed checks are unavailable.")
    if "delivery" in data and data["delivery"] not in ("preview", "smtp"):
        raise ValueError("Invalid delivery option.")
    if info.get("delivery") == "smtp" and mode(info) != "smtp":
        raise ValueError("Email delivery is disabled.")
    if (
        previous.get("delivery") == "ses"
        and info.get("delivery") == "ses"
        and any(previous.get(key) != info.get(key) for key in ("sender_email", "kindle_email"))
    ):
        raise ValueError("Ask the operator to change the SES sender or recipient.")
    private = secrets(user, previous)
    if any(previous.get(k) != info.get(k) for k in ("sender_email", "smtp_host")):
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
