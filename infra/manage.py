"""Operator commands. Use AWS_PROFILE and AWS_DEFAULT_REGION to select the target."""

import json
import os
import secrets
import sqlite3
import subprocess
import time
import uuid
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import boto3
import click
import httpx
from botocore.exceptions import ClientError
from dotenv import dotenv_values
from PIL import Image, ImageDraw

from rss_to_kindle.cloud import store
from rss_to_kindle.config import _parse_feeds

CDK = ["npx", "--yes", "aws-cdk@2.1151.0"]


def outputs():
    stack = boto3.client("cloudformation").describe_stacks(StackName="RssToKindle")["Stacks"][0]
    return {row["OutputKey"]: row["OutputValue"] for row in stack["Outputs"]}


@click.group()
def main():
    """Deploy and operate a single-owner RSS to Kindle stack."""


def targets() -> dict[str, str]:
    pages = boto3.client("cloudformation").get_paginator("list_stack_resources")
    resources = list(pages.paginate(StackName="RssToKindle").search("StackResourceSummaries[]"))
    names = {}
    for key in ("Worker", "Poller", "ApiHandler", "Recovery"):
        (name,) = [
            r["PhysicalResourceId"]
            for r in resources
            if r["ResourceType"] == "AWS::Lambda::Function"
            and r["LogicalResourceId"].startswith(key)
        ]
        names[key + "Function"] = name
    (mapping,) = [
        r["PhysicalResourceId"]
        for r in resources
        if r["ResourceType"] == "AWS::Lambda::EventSourceMapping"
    ]
    return dict(names, QueueMapping=mapping)


def operator_arn(user: str | None) -> str:
    iam_client = boto3.client("iam")
    if user:
        return iam_client.get_user(UserName=user)["User"]["Arn"]
    caller = boto3.client("sts").get_caller_identity()["Arn"]
    kind, _, name = caller.split(":", 5)[5].partition("/")
    if kind == "user":
        return caller
    if kind == "assumed-role":
        # Trust the role itself, not this session; project roles live under a managed path.
        return iam_client.get_role(RoleName=name.split("/")[0])["Role"]["Arn"]
    raise click.ClickException("Sign in as an IAM user or role, not root, or pass --operator.")


@main.command()
@click.option("--email", required=True)
@click.option("--operator", help="Trusted IAM user name. Defaults to the signed-in user or role.")
@click.option("--github-repo", required=True, help="Trusted GitHub owner/repository.")
def operations(email, operator, github_repo):
    """Deploy cost controls and trust this repository's AWS deployment workflow."""
    repo = json.loads(
        subprocess.check_output(
            ["gh", "repo", "view", github_repo, "--json", "nameWithOwner"], text=True
        )
    )
    params = targets()
    params["GitHubRepository"] = repo["nameWithOwner"]
    params["GitHubRepositoryId"] = subprocess.check_output(
        ["gh", "api", "repos/" + repo["nameWithOwner"], "--jq", ".id"], text=True
    ).strip()
    params["NotifyEmail"] = email
    params["OperatorArn"] = operator_arn(operator)
    cmd = [
        *CDK,
        "--app",
        "uv run --frozen --group aws python -m infra.operations",
        "--output",
        ".aws-build/ops.out",
    ]
    subprocess.run([*cmd, "diff", "--no-change-set"], check=True)
    options = [arg for key, value in params.items() for arg in ("--parameters", key + "=" + value)]
    subprocess.run([*cmd, "deploy", *options], check=True)


@main.command()
def resume():
    """Restore default concurrency after the monthly spend has reset."""
    from decimal import Decimal

    budget = boto3.client("budgets", region_name="us-east-1").describe_budget(
        AccountId=boto3.client("sts").get_caller_identity()["Account"],
        BudgetName="RssToKindle-monthly",
    )["Budget"]
    if budget.get("HealthStatus", {}).get("Status") != "HEALTHY" or Decimal(
        budget["CalculatedSpend"]["ActualSpend"]["Amount"]
    ) >= Decimal(budget["BudgetLimit"]["Amount"]):
        raise click.ClickException("Budget is unhealthy or still at its limit.")
    app = targets()
    mapping = app.pop("QueueMapping")
    client = boto3.client("lambda")
    for name in app.values():
        if (
            client.get_function_concurrency(FunctionName=name).get("ReservedConcurrentExecutions")
            == 0
        ):
            client.delete_function_concurrency(FunctionName=name)
    state = client.get_event_source_mapping(UUID=mapping)["State"]
    if state == "Disabled":
        client.update_event_source_mapping(UUID=mapping, Enabled=True)
    elif state not in ("Enabled", "Enabling"):
        raise click.ClickException("Queue mapping is changing. Retry resume shortly.")
    click.echo("Application concurrency restored and queue enabled.")


def invite_owner(pool: str, email: str) -> None:
    client = boto3.client("cognito-idp")
    users = client.list_users(UserPoolId=pool)["Users"]
    if users:
        if any(
            attr["Name"] == "email" and attr["Value"] == email
            for u in users
            for attr in u["Attributes"]
        ):
            click.echo("Owner already invited.")
            return
        raise click.ClickException("This library already has an owner.")
    client.admin_create_user(
        UserPoolId=pool,
        Username=email,
        DesiredDeliveryMediums=["EMAIL"],
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "email_verified", "Value": "true"},
        ],
    )
    click.echo("Cognito sent a temporary password to the owner.")


@main.command()
@click.option("--owner", help="Send a Cognito invitation to this email address.")
@click.option("--delivery", type=click.Choice(["preview", "ses", "smtp"]), default="preview")
@click.option("--schedule/--no-schedule", default=False)
def deploy(owner, delivery, schedule):
    """Bootstrap when necessary and deploy. Safe defaults on every run."""
    region = boto3.session.Session().region_name
    if not region:
        raise click.ClickException("Set AWS_DEFAULT_REGION or configure the AWS profile region.")
    account = boto3.client("sts").get_caller_identity()["Account"]
    if delivery != "preview":
        check_config(delivery)
    try:
        boto3.client("cloudformation").describe_stacks(StackName="CDKToolkit")
    except ClientError as exc:
        if "does not exist" not in str(exc):
            raise
        subprocess.run([*CDK, "bootstrap", f"aws://{account}/{region}"], check=True)
    subprocess.run(
        [
            *CDK,
            "deploy",
            "-c",
            "delivery=" + delivery,
            "-c",
            "schedule=" + ("yes" if schedule else "no"),
        ],
        check=True,
        env={**os.environ, "AWS_REGION": region},
    )
    result = outputs()
    if owner:
        invite_owner(result["UserPool"], owner)
    click.echo(result["SiteUrl"])


def configure_google(owner, client_id, secret):
    if not client_id.endswith(".apps.googleusercontent.com") or not secret or "@" not in owner:
        raise click.ClickException(
            "Provide the owner email, Google web client ID and client secret."
        )
    cf = boto3.client("cloudformation")
    stack = cf.describe_stacks(StackName="RssToKindle")["Stacks"][0]
    values = {
        "GoogleClientId": client_id,
        "GoogleClientSecret": secret,
        "GoogleOwner": owner.lower(),
    }
    keys = {param["ParameterKey"] for param in stack["Parameters"]}
    if not keys.issuperset(values):
        raise click.ClickException("Deploy the current CDK stack before enabling Google.")
    params = [
        {"ParameterKey": key, "ParameterValue": values[key]}
        if key in values
        else {"ParameterKey": key, "UsePreviousValue": True}
        for key in keys
    ]
    cf.update_stack(
        StackName=stack["StackId"],
        UsePreviousTemplate=True,
        Capabilities=["CAPABILITY_NAMED_IAM"],
        Parameters=params,
    )
    cf.get_waiter("stack_update_complete").wait(
        StackName=stack["StackId"], WaiterConfig={"Delay": 10, "MaxAttempts": 90}
    )


@main.command()
@click.argument("owner")
def google(owner):
    """Use a Google Web client for the single verified owner of this library."""
    click.echo("Google authorized redirect URI: " + outputs()["GoogleCallback"])
    client_id = click.prompt("Google client ID")
    secret = click.prompt("Google client secret", hide_input=True)
    configure_google(owner.strip(), client_id.strip(), secret.strip())
    click.echo("Google sign-in enabled.")


@main.command()
@click.argument("email")
def invite(email):
    """Email the first owner a temporary login."""
    invite_owner(outputs()["UserPool"], email)


def check_config(mode):
    name = outputs()["ConfigPath"]
    client = boto3.client("ssm")
    try:
        value = client.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    except client.exceptions.ParameterNotFound as exc:
        raise click.ClickException("Run configure first.") from exc
    settings = json.loads(value)
    if (
        not settings.get("sender_email")
        or not settings.get("kindle_email")
        or (mode == "smtp" and not settings.get("sender_password"))
    ):
        raise click.ClickException("Missing mail settings. Run configure first.")


@main.command()
@click.option("--env-file", type=click.Path(exists=True, path_type=Path), default=".env")
@click.option("--smtp", is_flag=True, help="Also store the SMTP password.")
def configure(env_file, smtp):
    """Replace the worker's encrypted settings from a local file."""
    config = dotenv_values(env_file, interpolate=False)
    session = json.loads(config.get("SUBSTACK_SESSION_COOKIE") or "{}")
    cookies = json.loads(config.get("SUBSTACK_CONNECT_COOKIES") or "{}")
    settings = {
        "kindle_email": config.get("KINDLE_EMAIL", ""),
        "sender_email": config.get("SENDER_EMAIL", ""),
        "substack_session_cookie": session.get("value", ""),
        "substack_connect_cookies": {domain: entry["value"] for domain, entry in cookies.items()},
    }
    if smtp:
        settings.update(
            sender_password=config.get("SENDER_PASSWORD", ""),
            smtp_host=config.get("SMTP_HOST") or "smtp.gmail.com",
            smtp_port=int(config.get("SMTP_PORT") or 587),
        )
    value = json.dumps(settings)
    if len(value.encode()) > 4096:
        raise click.ClickException("Settings exceed 4 KiB. Remove unused Substack cookies.")
    stack = outputs()
    boto3.client("ssm").put_parameter(
        Name=stack["ConfigPath"], Type="SecureString", Value=value, Overwrite=True
    )
    # Share only display metadata. The API has no permission to read the SecureString.
    expirations = [
        int(entry["expires"]) for entry in [session, *cookies.values()] if entry.get("expires")
    ]
    recipient = settings["kindle_email"] or ""
    masked = recipient[:1] + "…@" + recipient.split("@")[-1] if "@" in recipient else ""
    boto3.resource("dynamodb").Table(stack["JobsTable"]).put_item(
        Item={
            "id": "settings",
            "recipient": masked,
            "cookies": bool(session or cookies),
            "expiry": min(expirations, default=0),
            "updated": store.now(),
        }
    )
    click.echo("Encrypted worker configuration replaced.")


@main.command()
@click.option("--sent", type=click.Path(exists=True, path_type=Path))
@click.option("--sqlite", type=click.Path(exists=True, path_type=Path))
@click.option("--feeds-from", type=click.Path(exists=True, path_type=Path))
def migrate(sent, sqlite, feeds_from):
    """Import feed URLs and history without queueing old jobs."""
    stack = outputs()
    if stack["ScheduleEnabled"] != "no":
        raise click.ClickException("Disable the schedule before migration.")
    os.environ.update(JOBS=stack["JobsTable"], FEEDS_TABLE=stack["FeedsTable"])
    count = 0
    if sent:
        for url, entry in json.loads(sent.read_text()).items():
            count += store.create(
                dict(
                    id=store.digest("live:rss:" + url),
                    history="all",
                    source="rss",
                    status="sent",
                    url=url,
                    title=entry.get("title") or url,
                    created=entry.get("sent_at") or store.now(),
                )
            )
    if sqlite:
        with sqlite3.connect(sqlite.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            for row in conn.execute("SELECT * FROM jobs"):
                status = row["status"]
                if status == "sending":
                    status = "uncertain"
                elif status not in ("sent", "failed", "interrupted"):
                    status = "interrupted"
                count += store.create(
                    dict(
                        id=store.digest("legacy:" + row["id"]),
                        history="all",
                        source="legacy",
                        status=status,
                        url=row["url"],
                        title=row["title"] or row["url"],
                        created=row["created_at"],
                        error=row["error"] or "",
                    )
                )
    if feeds_from:
        table = store.feeds()
        for url in _parse_feeds(dotenv_values(feeds_from, interpolate=False).get("FEEDS") or ""):
            try:
                table.put_item(
                    Item=dict(id=store.digest(url), url=url, enabled=True),
                    ConditionExpression="attribute_not_exists(id)",
                )
                count += 1
            except table.meta.client.exceptions.ConditionalCheckFailedException:
                continue
    click.echo(f"Imported {count} new records.")


@main.command()
def smoke():
    """Check the public boundary and run a synthetic PDF through the preview pipeline."""
    stack = outputs()
    if stack["DeliveryMode"] != "preview":
        raise click.ClickException("Smoke tests require preview mode.")
    client = boto3.client("lambda")

    def request(method, path, **body):
        event = {
            "rawPath": path,
            "requestContext": {
                "http": {"method": method},
                "authorizer": {"jwt": {"claims": {"token_use": "access", "sub": "operator-smoke"}}},
            },
            "body": json.dumps(body),
        }
        response = client.invoke(
            FunctionName=stack["ApiFunction"], Payload=json.dumps(event).encode()
        )
        result = json.load(response["Payload"])
        if "FunctionError" in response or result["statusCode"] >= 400:
            raise click.ClickException("API Lambda failed. Inspect its CloudWatch log.")
        return json.loads(result["body"])

    with httpx.Client(timeout=30) as web:
        settings = web.get(stack["SiteUrl"] + "/config.json").raise_for_status().json()
        if (
            settings["api"] != stack["ApiUrl"]
            or web.get(settings["api"] + "/jobs").status_code != 401
        ):
            raise click.ClickException("Unexpected API configuration or missing authorization.")
        for path in ("/", "/library.js", "/style.css", "/library.css"):
            web.get(stack["SiteUrl"] + path).raise_for_status()
        preflight = web.options(
            settings["api"] + "/jobs",
            headers={
                "Origin": stack["SiteUrl"],
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        if (
            not preflight.is_success
            or preflight.headers.get("access-control-allow-origin") != stack["SiteUrl"]
        ):
            raise click.ClickException("The API did not accept the site's origin.")
        authorize = web.get(
            settings["login"] + "/oauth2/authorize",
            params={
                **({"identity_provider": "Google"} if settings.get("provider") == "Google" else {}),
                "response_type": "code",
                "scope": "openid",
                "client_id": settings["client"],
                "redirect_uri": stack["SiteUrl"] + "/",
                "state": secrets.token_urlsafe(24),
                "code_challenge_method": "S256",
                "code_challenge": secrets.token_urlsafe(32),
            },
            follow_redirects=settings.get("provider") != "Google",
        )
        if settings.get("provider") == "Google":
            destination = httpx.URL(authorize.headers.get("location", ""))
            if (
                not authorize.is_redirect
                or destination.scheme != "https"
                or destination.host != "accounts.google.com"
                or destination.params.get("redirect_uri") != stack["GoogleCallback"]
            ):
                raise click.ClickException("Cognito did not redirect to Google.")
        elif not authorize.is_success or authorize.url.path != "/login":
            raise click.ClickException("Cognito did not present the sign-in page.")
        click.echo(
            "CloudFront assets, sign-in redirect, API preflight and anonymous rejection passed."
        )
        if request("GET", "/jobs")["mode"] != "preview":
            raise click.ClickException("The API is not in preview mode.")
        post = request("POST", "/uploads")
        image = Image.new("RGB", (600, 800), "white")
        ImageDraw.Draw(image).text(
            (55, 150), "RSS to Kindle smoke test", fill="black", font_size=32
        )
        pdf = BytesIO()
        image.save(pdf, "PDF")
        web.post(
            post["url"],
            data=post["fields"],
            files={"file": ("sample.pdf", pdf.getvalue(), "application/pdf")},
        ).raise_for_status()
        job = request("POST", "/jobs", upload=post["upload"], request_id=uuid.uuid4().hex)
        for _ in range(60):
            job = request("GET", "/jobs/" + job["id"])
            if job["status"] in ("ready", "failed", "retrying", "uncertain"):
                break
            time.sleep(2)
        if job["status"] != "ready":
            raise click.ClickException("Unexpected job status " + job["status"])
        download = web.get(job["download"])
        if not download.is_success:
            raise click.ClickException(f"Signed download returned HTTP {download.status_code}.")
        data = download.content
        with ZipFile(BytesIO(data)) as epub:
            if epub.read("mimetype") != b"application/epub+zip" or epub.testzip():
                raise click.ClickException("Invalid EPUB.")
        click.echo(
            f"PDF upload, SQS processing and private EPUB download passed ({len(data)} bytes)."
        )


if __name__ == "__main__":
    main()
