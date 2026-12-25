"""HTTP API v2, protected by a Cognito access-token authorizer."""

import json
import os
import time
import uuid
from urllib.parse import urlsplit

import boto3
from boto3.dynamodb.conditions import Key

from ..fetcher import MAX_PDF_BYTES
from . import access, guides, preferences, store


def public(job: dict) -> dict:
    keys = ("id", "status", "source", "created", "updated", "title", "url", "error", "mode")
    result = {k: job[k] for k in keys if k in job}
    result["downloadable"] = bool(job.get("book") and job["expires"] > time.time())
    return result


def url(data: dict) -> str:
    value = data.get("url")
    if isinstance(value, str) and len(value) <= 4096:
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.username is None
                and parsed.port in (None, 80, 443)
            ):
                return value.strip()
        except ValueError:
            pass
    raise ValueError("Enter a public HTTP or HTTPS URL.")


def route(user, member, method: str, path: str, data: dict, query: dict) -> tuple[int, dict]:
    bucket = os.environ["BUCKET"]
    if path == "/jobs" and method == "GET":
        options = {}
        if "cursor" in query:
            previous = store.owned(user, store.identifier(query["cursor"]))
            if previous:
                options["ExclusiveStartKey"] = {
                    k: previous[k] for k in ("id", "history", "created")
                }
        page = store.jobs().query(
            IndexName="history",
            KeyConditionExpression=Key("history").eq(user),
            ScanIndexForward=False,
            Limit=30,
            **options,
        )
        info = preferences.profile(user)
        return 200, {
            "jobs": [public(item) for item in page["Items"]],
            "cursor": page.get("LastEvaluatedKey", {}).get("id"),
            "mode": preferences.mode(info),
            "scheduled": preferences.scheduled(info),
            "warnings": preferences.warnings(info),
        }
    if path == "/settings" and method in ("GET", "PATCH"):
        info = (
            preferences.save(user, data)
            if method == "PATCH"
            else preferences.public(preferences.profile(user))
        )
        if member.get("admin"):
            info["invitations"] = access.invitations()
        info["email"] = member.get("email", "")
        return 200, info
    if path == "/invitations" and method == "POST":
        if not member.get("admin"):
            return 403, {"error": "Only the owner can manage invitations."}
        return 200, {"invitations": access.change(data)}
    if path == "/uploads" and method == "POST":
        upload = uuid.uuid4().hex
        post = store.books().generate_presigned_post(
            Bucket=bucket,
            Key=f"uploads/{user}/{upload}",
            ExpiresIn=300,
            Conditions=[["content-length-range", 1, MAX_PDF_BYTES]],
        )
        return 200, {"upload": upload, **post}
    if path == "/jobs" and method == "POST":
        key = store.identifier(data.get("request_id"))
        if "upload" in data:
            upload = store.identifier(data["upload"])
            title = store.book_title(data.get("title"))
            item = store.enqueue(user, "upload", key, upload=upload, title=title)
        elif "original" in data:
            original = store.owned(user, store.identifier(data["original"]))
            if not original or not public(original)["downloadable"]:
                return 404, {"error": "This book is no longer available."}
            item = store.enqueue(user, "resend", key, original=original["id"])
        else:
            item = store.enqueue(user, "manual", key, url=url(data))
        return 202, public(item)
    if path.startswith("/jobs/") and method == "GET":
        item = store.owned(user, store.identifier(path.removeprefix("/jobs/")))
        if item:
            result = public(item)
            if result["downloadable"]:
                result["download"] = store.books().generate_presigned_url(
                    "get_object", Params={"Bucket": bucket, "Key": item["book"]}, ExpiresIn=300
                )
            return 200, result
    if path == "/feeds" and method == "GET":
        return 200, {"feeds": store.all_feeds(user)}
    if path == "/feeds" and method == "POST":
        address = url(data)
        item = {
            "id": store.digest(user + ":" + address),
            "owner": user,
            "url": address,
            "enabled": True,
        }
        table = store.feeds()
        try:
            table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            return 409, {"error": "Feed already exists."}
        return 201, item
    if path.startswith("/feeds/"):
        key = {"id": store.identifier(path.removeprefix("/feeds/"))}
        table = store.feeds()
        feed = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not feed or feed.get("owner") != user:
            return 404, {"error": "Feed not found."}
        condition = {
            "ConditionExpression": "#o=:owner",
            "ExpressionAttributeNames": {"#o": "owner"},
            "ExpressionAttributeValues": {":owner": user},
        }
        if method == "DELETE":
            table.delete_item(Key=key, **condition)
            return 200, {}
        if method == "PATCH" and isinstance(data.get("enabled"), bool):
            try:
                condition["ExpressionAttributeValues"][":state"] = data["enabled"]
                table.update_item(
                    Key=key,
                    **condition,
                    UpdateExpression="SET enabled=:state",
                )
                return 200, {}
            except table.meta.client.exceptions.ConditionalCheckFailedException:
                pass
        if method == "POST":
            boto3.client("lambda").invoke(
                FunctionName=os.environ["POLLER"],
                InvocationType="Event",
                Payload=json.dumps({"feed_id": key["id"], "owner": user}).encode(),
            )
            return 202, {}
    if path.startswith(("/dictionaries", "/devices")):
        return guides.route(user, method, path, data)
    return 404, {"error": "Resource not found."}


def api(event, context) -> dict:
    request = event["requestContext"]
    claims = request.get("authorizer", {}).get("jwt", {}).get("claims", {})
    if claims.get("token_use") != "access" or not claims.get("sub"):
        return {"statusCode": 403, "body": "{}"}
    user = claims["sub"]
    member = access.member(user)
    if not member:
        return {"statusCode": 403, "body": "{}"}
    try:
        raw = event.get("body") or "{}"
        if len(raw) > 8192 or event.get("isBase64Encoded"):
            raise ValueError("Use the upload form for files.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        status, result = route(
            user,
            member,
            request["http"]["method"],
            event["rawPath"],
            data,
            event.get("queryStringParameters") or {},
        )
    except ValueError as exc:
        status, result = 400, {"error": str(exc)}
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json", "cache-control": "no-store"},
        "body": json.dumps(result),
    }
