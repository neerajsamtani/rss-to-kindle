"""Operator commands. Use AWS_PROFILE and AWS_DEFAULT_REGION to select the target."""

import json
import os
import secrets
import subprocess
import time
import uuid
from io import BytesIO
from zipfile import ZipFile

import boto3
import click
import httpx
from botocore.exceptions import ClientError
from PIL import Image, ImageDraw

CDK = ["npx", "--yes", "aws-cdk@2.1151.0"]


def outputs():
    stack = boto3.client("cloudformation").describe_stacks(StackName="RssToKindle")["Stacks"][0]
    return {row["OutputKey"]: row["OutputValue"] for row in stack["Outputs"]}


@click.group()
def main():
    """Deploy and operate a multi-reader RSS to Kindle stack."""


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
@click.option("--operator", help="Trusted IAM user name. Defaults to the signed-in user or role.")
@click.option("--github-repo", required=True, help="Trusted GitHub owner/repository.")
def operations(operator, github_repo):
    """Trust this repository's AWS deployment workflow."""
    repo = json.loads(
        subprocess.check_output(
            ["gh", "repo", "view", github_repo, "--json", "nameWithOwner"], text=True
        )
    )
    params = {}
    params["GitHubRepository"] = repo["nameWithOwner"]
    params["GitHubRepositoryId"] = subprocess.check_output(
        ["gh", "api", "repos/" + repo["nameWithOwner"], "--jq", ".id"], text=True
    ).strip()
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
def deploy():
    """Bootstrap if necessary and deploy without changing reader preferences."""
    region = boto3.session.Session().region_name
    if not region:
        raise click.ClickException("Set AWS_DEFAULT_REGION or configure the AWS profile region.")
    account = boto3.client("sts").get_caller_identity()["Account"]
    try:
        boto3.client("cloudformation").describe_stacks(StackName="CDKToolkit")
    except ClientError as exc:
        if "does not exist" not in str(exc):
            raise
        subprocess.run([*CDK, "bootstrap", f"aws://{account}/{region}"], check=True)
    subprocess.run(
        [*CDK, "deploy", "--previous-parameters"],
        check=True,
        env={**os.environ, "AWS_REGION": region},
    )
    result = outputs()
    click.echo(result["SiteUrl"])
    if result["AccessMode"] != "invited":
        click.echo("Finish setup with ./kindle-aws google YOUR_EMAIL")
        click.echo("Authorized redirect URI: " + result["GoogleCallback"])


def update_parameters(values: dict[str, str], missing: str):
    """Change some stack parameters, reusing the template and every other parameter."""
    cf = boto3.client("cloudformation")
    stack = cf.describe_stacks(StackName="RssToKindle")["Stacks"][0]
    keys = {param["ParameterKey"] for param in stack["Parameters"]}
    if not keys.issuperset(values):
        raise click.ClickException(missing)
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


def configure_google(owner, client_id, secret):
    if not client_id.endswith(".apps.googleusercontent.com") or not secret or "@" not in owner:
        raise click.ClickException(
            "Provide the owner email, Google web client ID and client secret."
        )
    update_parameters(
        {
            "GoogleClientId": client_id,
            "GoogleClientSecret": secret,
            "GoogleOwner": owner.lower(),
        },
        "Deploy the current CDK stack before enabling Google.",
    )


def site_certificate(acm, hostname: str) -> str:
    """Reuse a pending or issued certificate for the hostname, or request one."""
    pages = acm.get_paginator("list_certificates").paginate(
        CertificateStatuses=["ISSUED", "PENDING_VALIDATION"]
    )
    for page in pages:
        for cert in page["CertificateSummaryList"]:
            if cert["DomainName"] == hostname:
                return cert["CertificateArn"]
    return acm.request_certificate(DomainName=hostname, ValidationMethod="DNS")["CertificateArn"]


def validation_record(acm, arn: str) -> dict | None:
    for _ in range(20):
        cert = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        if cert["Status"] == "ISSUED":
            return None
        options = cert.get("DomainValidationOptions", [])
        if options and "ResourceRecord" in options[0]:
            return options[0]["ResourceRecord"]
        time.sleep(3)
    raise click.ClickException("ACM did not return a validation record. Run the command again.")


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
@click.argument("hostname")
def domain(hostname):
    """Serve the library at HOSTNAME, a subdomain whose DNS you manage elsewhere."""
    hostname = hostname.strip().lower().rstrip(".")
    if "." not in hostname or "/" in hostname:
        raise click.ClickException("Give a bare hostname such as kindle.example.com.")
    # CloudFront only accepts certificates from us-east-1.
    acm = boto3.client("acm", region_name="us-east-1")
    arn = site_certificate(acm, hostname)
    record = validation_record(acm, arn)
    if record:
        click.echo("Add this DNS record, then leave it in place for automatic renewal:")
        click.echo(f"  {record['Type']}  {record['Name']}  ->  {record['Value']}")
        click.echo("Waiting for ACM to validate the certificate...")
        acm.get_waiter("certificate_validated").wait(
            CertificateArn=arn, WaiterConfig={"Delay": 30, "MaxAttempts": 120}
        )
    update_parameters(
        {"SiteDomain": hostname, "SiteCertificateArn": arn},
        "Deploy the current CDK stack before adding a domain.",
    )
    target = outputs()["CloudFrontDomain"]
    click.echo(f"Point DNS for {hostname} at CloudFront:  CNAME  {hostname}  ->  {target}")
    click.echo(f"The library will then be available at https://{hostname}")


@main.command()
def smoke():
    """Check the public boundary and run a synthetic PDF through the preview pipeline."""
    stack = outputs()
    user = "smoke-" + uuid.uuid4().hex
    table = boto3.resource("dynamodb").Table(stack["JobsTable"])
    # Synthetic IAM invocation only. No corresponding Cognito identity exists.
    key = {"id": "member#" + user}
    table.put_item(
        Item={**key, "admin": True, "email": "smoke@example.invalid"},
        ConditionExpression="attribute_not_exists(id)",
    )
    try:
        smoke_preview(stack, user)
    finally:
        table.delete_item(Key=key)


def smoke_preview(stack, user):
    client = boto3.client("lambda")

    def request(method, path, **body):
        event = {
            "rawPath": path,
            "requestContext": {
                "http": {"method": method},
                "authorizer": {"jwt": {"claims": {"token_use": "access", "sub": user}}},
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
                "identity_provider": "Google",
                "response_type": "code",
                "scope": "openid",
                "client_id": settings["client"],
                "redirect_uri": stack["SiteUrl"] + "/",
                "state": secrets.token_urlsafe(24),
                "code_challenge_method": "S256",
                "code_challenge": secrets.token_urlsafe(32),
            },
            follow_redirects=False,
        )
        destination = httpx.URL(authorize.headers.get("location", ""))
        if (
            not authorize.is_redirect
            or destination.scheme != "https"
            or destination.host != "accounts.google.com"
            or destination.params.get("redirect_uri") != stack["GoogleCallback"]
        ):
            raise click.ClickException("Cognito did not redirect to Google.")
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
