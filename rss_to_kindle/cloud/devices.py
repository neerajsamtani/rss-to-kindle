"""What a paired Kindle can reach: its owner's finished guides and nothing else.

Requests carry a device token instead of a Cognito session. Answers are tab-separated text,
because the Kindle client is a shell script without a JSON parser.
"""

import base64
import os
import re

from . import access, guides, store

CLIENT = os.path.join(os.path.dirname(__file__), "..", "..", "kindle_client")
FILES = ("sync.sh", "watch.sh", "menu.json", "config.xml", "uninstall.sh")


def respond(status: int, body: str) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "text/plain; charset=utf-8", "cache-control": "no-store"},
        "body": body,
    }


def authenticate(event: dict) -> dict | None:
    scheme, _, token = event.get("headers", {}).get("authorization", "").partition(" ")
    if scheme != "Bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return None
    device = guides.table().get_item(Key={"id": store.digest(token)}, ConsistentRead=True)
    device = device.get("Item")
    if not device or device["kind"] != "device" or not access.member(device["owner"]):
        return None
    return {**device, "token": token}


def manifest(device: dict) -> str:
    lines = ["guides 1"]
    for guide in guides.listed(device["owner"], "guide"):
        if guide["status"] != "ready":
            continue
        url = store.books().generate_presigned_url(
            "get_object",
            Params={"Bucket": os.environ["BUCKET"], "Key": guides.file_key(guide, "guide.mobi")},
            ExpiresIn=300,
        )
        lines.append("\t".join([guide["id"], guide["sha256"], guide["filename"], url]))
    return "\n".join(lines) + "\n"


def seen(device: dict, installed: list[str] | None = None) -> None:
    values: dict = {":now": store.now()}
    expression = "SET seen=:now"
    if installed is not None:
        expression += ", installed=:installed"
        values[":installed"] = installed
    try:
        guides.table().update_item(
            Key={"id": device["id"]},
            UpdateExpression=expression,
            # Never bring back a Kindle that was removed while it was syncing.
            ConditionExpression="attribute_exists(id)",
            ExpressionAttributeValues=values,
        )
    except guides.table().meta.client.exceptions.ConditionalCheckFailedException:
        pass


def acknowledge(device: dict, body: str) -> bool:
    ids = body.split()
    if len(ids) > guides.MAX_GUIDES * 2 or not all(re.fullmatch("[a-f0-9]{64}", i) for i in ids):
        return False
    seen(device, ids)
    return True


def installer(device: dict, api: str) -> str:
    def load(name: str) -> str:
        with open(os.path.join(CLIENT, name), encoding="utf-8") as file:
            return file.read()

    # Both values are generated here from a safe alphabet, so plain quoting is enough.
    parts = [f"#!/bin/sh\nAPI='{api}'\nTOKEN='{device['token']}'\n", load("install.sh")]
    for name in FILES:
        parts.append(f"cat > \"$DIR/{name}\" <<'END_OF_FILE'\n{load(name)}END_OF_FILE\n")
    return "".join([*parts, "finish\n"])


def handler(event, context) -> dict:
    device = authenticate(event)
    if not device:
        return respond(401, "This Kindle is not registered.\n")
    request = event["requestContext"]
    route = request["http"]["method"], event["rawPath"]
    if route == ("GET", "/device/manifest"):
        seen(device)
        return respond(200, manifest(device))
    if route == ("GET", "/device/install"):
        return respond(200, installer(device, os.environ["API"]))
    if route == ("POST", "/device/ack"):
        body = event.get("body") or ""
        if len(body) > 16_384:
            return respond(413, "Too large.\n")
        if event.get("isBase64Encoded"):
            body = base64.b64decode(body).decode("utf-8", "replace")
        return respond(200, "ok\n") if acknowledge(device, body) else respond(400, "Invalid.\n")
    return respond(404, "Not found.\n")
