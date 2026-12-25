"""Character guides and the Kindles that download them, managed from the web app."""

import os
import re
import secrets
import time
from datetime import datetime

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

from . import preferences, store

MAX_GUIDES = 50
MAX_DEVICES = 5
ACTIVE = ("queued", "reading", "building")
# Longer than the queue takes to give up on a worker that keeps dying.
STALLED = 90 * 60
FILES = ("characters.json", "guide.mobi")


def table():
    return boto3.resource("dynamodb").Table(os.environ["GUIDES"])


def file_key(guide: dict, name: str) -> str:
    return f"dictionaries/{guide['owner']}/{guide['id']}/{name}"


def owned(user: str, item_id: str, kind: str) -> dict | None:
    item = table().get_item(Key={"id": item_id}, ConsistentRead=True).get("Item")
    return item if item and item["owner"] == user and item["kind"] == kind else None


def listed(user: str, kind: str) -> list[dict]:
    options = {"IndexName": "byOwner", "KeyConditionExpression": Key("owner").eq(user)}
    items = []
    while True:
        page = table().query(**options, ScanIndexForward=False)
        items += [item for item in page["Items"] if item["kind"] == kind]
        if "LastEvaluatedKey" not in page:
            return items
        options["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def public(guide: dict) -> dict:
    result = {key: guide[key] for key in ("id", "title", "status", "error") if key in guide}
    for key in ("done", "total"):
        result[key] = int(guide[key]) if key in guide else None
    age = time.time() - datetime.fromisoformat(guide["updated"]).timestamp()
    if guide["status"] in ACTIVE and age > STALLED:
        result.update(status="failed", error="This stopped partway. Try again to continue.")
    return result


def public_device(device: dict) -> dict:
    return {
        "id": device["id"],
        "name": device["name"],
        "seen": device.get("seen"),
        "installed": device.get("installed", []),
    }


def dispatch(guide: dict) -> None:
    try:
        boto3.client("sqs").send_message(
            QueueUrl=os.environ["GUIDE_QUEUE"],
            MessageBody=guide["id"],
        )
    except (BotoCoreError, ClientError):
        change(guide, status="failed", error="The guide could not be started. Try again.")


def change(guide: dict, **fields) -> bool:
    """Update a guide unless it was removed."""
    fields["updated"] = store.now()
    clauses, names, values = [], {}, {}
    for index, (key, value) in enumerate(fields.items()):
        names[f"#{index}"] = key
        values[f":{index}"] = value
        clauses.append(f"#{index}=:{index}")
    try:
        table().update_item(
            Key={"id": guide["id"]},
            UpdateExpression="SET " + ", ".join(clauses),
            ConditionExpression="attribute_exists(id)",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return False
    guide.update(fields)
    return True


def create(user: str, data: dict) -> dict:
    upload = store.identifier(data.get("upload"))
    title = store.book_title(data.get("title"))
    if not preferences.profile(user).get("openrouter_saved"):
        raise ValueError("Add your OpenRouter API key in Settings first.")
    guide_id = store.digest(f"{user}:guide:{upload}")
    if existing := owned(user, guide_id, "guide"):
        return existing
    if len(listed(user, "guide")) >= MAX_GUIDES:
        raise ValueError(f"Remove a guide first. The limit is {MAX_GUIDES}.")
    try:
        store.books().head_object(Bucket=os.environ["BUCKET"], Key=f"uploads/{user}/{upload}")
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            raise ValueError("The upload was not found. Upload the EPUB again.") from None
        raise
    now = store.now()
    guide = dict(
        id=guide_id,
        kind="guide",
        owner=user,
        upload=upload,
        title=title,
        status="queued",
        created=now,
        updated=now,
    )
    try:
        table().put_item(Item=guide, ConditionExpression="attribute_not_exists(id)")
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return owned(user, guide_id, "guide") or guide
    dispatch(guide)
    return guide


def retry(guide: dict) -> dict:
    """Continue a failed guide from its saved work."""
    problem = ValueError("Only a failed guide can be tried again.")
    if public(guide)["status"] != "failed":
        raise problem
    try:
        result = table().update_item(
            Key={"id": guide["id"]},
            UpdateExpression="SET #status=:queued, updated=:now REMOVE #error",
            # Two clicks must not start, and pay for, two builds.
            ConditionExpression="updated=:seen",
            ExpressionAttributeNames={"#status": "status", "#error": "error"},
            ExpressionAttributeValues={
                ":queued": "queued",
                ":now": store.now(),
                ":seen": guide["updated"],
            },
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        raise problem from None
    dispatch(result)
    return result


def remove(guide: dict) -> None:
    # The record goes first so a running worker stops and no Kindle is offered missing files.
    table().delete_item(Key={"id": guide["id"]})
    delete_files(guide)


def delete_files(guide: dict) -> None:
    store.books().delete_objects(
        Bucket=os.environ["BUCKET"],
        Delete={"Objects": [{"Key": file_key(guide, name)} for name in FILES]},
    )


def add_device(user: str, data: dict) -> dict:
    name = data.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,60}", name.strip()):
        raise ValueError("Give this Kindle a name of up to 60 characters.")
    if len(listed(user, "device")) >= MAX_DEVICES:
        raise ValueError(f"Remove a Kindle first. The limit is {MAX_DEVICES}.")
    # Only the hash is stored, so the token can be shown once and never again.
    token = secrets.token_urlsafe(32)
    device = dict(
        id=store.digest(token), kind="device", owner=user, name=name.strip(), created=store.now()
    )
    table().put_item(Item=device)
    return {**public_device(device), "token": token}


def route(user: str, method: str, path: str, data: dict) -> tuple[int, dict]:
    if path == "/dictionaries" and method == "GET":
        return 200, {
            "dictionaries": [public(g) for g in listed(user, "guide")],
            "devices": [public_device(d) for d in listed(user, "device")],
            "ready": bool(preferences.profile(user).get("openrouter_saved")),
        }
    if path == "/dictionaries" and method == "POST":
        return 202, public(create(user, data))
    if path.startswith("/dictionaries/"):
        guide = owned(user, store.identifier(path.removeprefix("/dictionaries/")), "guide")
        if not guide:
            return 404, {"error": "Guide not found."}
        if method == "PATCH":
            return 202, public(retry(guide))
        if method == "DELETE":
            remove(guide)
            return 200, {}
        if method == "GET":
            result = public(guide)
            if guide["status"] == "ready":
                result["download"] = store.books().generate_presigned_url(
                    "get_object",
                    Params={
                        "Bucket": os.environ["BUCKET"],
                        "Key": file_key(guide, "guide.mobi"),
                        "ResponseContentDisposition": f'attachment; filename="{guide["filename"]}"',
                    },
                    ExpiresIn=300,
                )
            return 200, result
    if path == "/devices" and method == "POST":
        return 201, add_device(user, data)
    if path.startswith("/devices/") and method == "DELETE":
        device = owned(user, store.identifier(path.removeprefix("/devices/")), "device")
        if not device:
            return 404, {"error": "Kindle not found."}
        table().delete_item(Key={"id": device["id"]})
        return 200, {}
    return 404, {"error": "Resource not found."}
