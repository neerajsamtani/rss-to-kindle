"""Owner-scoped jobs. The conditional insert is both the dedup record and the outbox."""

import hashlib
import os
import re
import time
from datetime import UTC, datetime

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

ACTIVE = ("fetching", "extracting", "building", "sending")
UNCERTAIN = "Mail acceptance is unknown. Check your Kindle before submitting again."


def now() -> str:
    return datetime.now(UTC).isoformat()


def identifier(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,80}", value):
        raise ValueError("Invalid request identifier.")
    return value


def book_title(value) -> str:
    """Validate the title a reader typed. Blank means the one inside the file."""
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 200 or not value.isprintable():
        raise ValueError("Use a title of up to 200 characters.")
    return value.strip()


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def jobs():
    return boto3.resource("dynamodb").Table(os.environ["JOBS"])


def feeds():
    return boto3.resource("dynamodb").Table(os.environ["FEEDS_TABLE"])


def books():
    # Newly created buckets redirect global requests, breaking browser uploads.
    region = os.environ.get("AWS_REGION") or os.environ["AWS_DEFAULT_REGION"]
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=boto3.session.Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def get(job_id: str) -> dict | None:
    return jobs().get_item(Key={"id": job_id}, ConsistentRead=True).get("Item")


def create(item: dict) -> bool:
    table = jobs()
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def owned(user, job_id):
    item = get(job_id)
    return item if item and item.get("history") == user else None


def enqueue(user: str, source: str, key: str, **fields) -> dict:
    from . import preferences

    profile = preferences.profile(user)
    mode = preferences.mode(profile)
    # A preview must never suppress a later live RSS delivery.
    namespace = "preview" if mode == "preview" else "live"
    job_id = digest(f"{user}:{namespace}:{source}:{key}")
    item = dict(
        id=job_id,
        source=source,
        mode=mode,
        status="queued",
        created=now(),
        history=user,
        revision=profile.get("revision", 0),
        pending="yes",
        **fields,
    )
    if not create(item):
        existing = get(job_id)
        if any(existing.get(k) != fields.get(k) for k in ("url", "upload", "original")):
            raise ValueError("That request key was already used for a different book.")
        return existing
    try:
        dispatch(job_id)
    except (BotoCoreError, ClientError):
        # Recovery runs independently of the submitter, including after a hard timeout.
        print(f"Dispatch deferred for {job_id}")
    return item


def dispatch(job_id: str) -> None:
    boto3.client("sqs").send_message(QueueUrl=os.environ["QUEUE"], MessageBody=job_id)
    table = jobs()
    try:
        table.update_item(
            Key={"id": job_id},
            UpdateExpression="REMOVE #p",
            ConditionExpression="#p=:waiting",
            ExpressionAttributeNames={"#p": "pending"},
            ExpressionAttributeValues={":waiting": "yes"},
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        pass  # Already claimed or dispatched by another invocation.


def recover(event, context) -> None:
    page = jobs().query(
        IndexName="pending", KeyConditionExpression=Key("pending").eq("yes"), Limit=100
    )
    for item in page["Items"]:
        dispatch(item["id"])

    # A timeout on the last SQS receive has no subsequent worker to update the UI.
    active = jobs().query(
        IndexName="pending", KeyConditionExpression=Key("pending").eq("active"), Limit=100
    )
    for item in active["Items"]:
        job = get(item["id"])
        if not job or job.get("pending") != "active" or job["lease"] >= time.time():
            continue
        if job["status"] == "sending":
            update(job, "uncertain", error=UNCERTAIN)
        elif job["attempt"] >= 3:
            update(job, "failed", error="The worker timed out. Try a smaller document.")


def claim(job_id: str, attempt: int = 1) -> dict | None:
    table = jobs()
    job = get(job_id)
    if not job or job["status"] not in ("queued", "retrying", *ACTIVE):
        return None
    if job.get("lease", 0) > time.time():
        return None
    if job["status"] == "sending":
        update(job, "uncertain", error=UNCERTAIN)
        return None
    try:
        return table.update_item(
            Key={"id": job_id},
            ConditionExpression="#s=:old AND (attribute_not_exists(#l) OR #l < :now)",
            UpdateExpression="SET #s=:next, #l=:until, #u=:updated, #p=:active, #a=:attempt REMOVE #e",
            ExpressionAttributeNames={
                "#s": "status",
                "#e": "error",
                "#p": "pending",
                "#l": "lease",
                "#u": "updated",
                "#a": "attempt",
            },
            ExpressionAttributeValues={
                ":old": job["status"],
                ":active": "active",
                ":attempt": attempt,
                ":next": "fetching",
                ":now": int(time.time()),
                ":until": int(time.time()) + 660,
                ":updated": now(),
            },
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return None


def update(job: dict, status: str, **fields) -> None:
    values = dict(status=status, updated=now(), **fields)
    names = {f"#k{i}": key for i, key in enumerate(values)}
    params = {f":v{i}": v for i, v in enumerate(values.values())}
    assigns = [f"#k{i}=:v{i}" for i in range(len(values))]
    expression = "SET " + ", ".join(assigns)
    names["#l"] = "lease"
    if status not in ACTIVE:
        names["#p"] = "pending"
        expression += " REMOVE #l, #p"
    jobs().update_item(
        Key={"id": job["id"]},
        UpdateExpression=expression,
        ConditionExpression="#l=:lease AND #k0=:previous",
        ExpressionAttributeNames=names,
        ExpressionAttributeValues={**params, ":lease": job["lease"], ":previous": job["status"]},
    )
    job.update(values)


def all_feeds(user=None) -> list[dict]:
    table = feeds()

    def collect(read, **options):
        items = []
        while True:
            page = read(**options)
            items.extend(
                f for f in page["Items"] if f.get("owner") and (user is None or f["owner"] == user)
            )
            if "LastEvaluatedKey" not in page:
                return items
            options["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    if user is None:
        return collect(table.scan, ConsistentRead=True)
    try:
        return collect(
            table.query, IndexName="byOwner", KeyConditionExpression=Key("owner").eq(user)
        )
    except ClientError as exc:
        # CloudFormation can finish before a newly added index accepts queries.
        error = exc.response["Error"]
        if (
            error["Code"] != "ValidationException"
            or "backfilling global secondary index" not in error["Message"]
        ):
            raise
        return collect(table.scan, ConsistentRead=True, FilterExpression=Attr("owner").eq(user))
