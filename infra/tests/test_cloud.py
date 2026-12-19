import json
import os
import time
import unittest
from io import BytesIO
from unittest.mock import Mock, patch
from zipfile import ZipFile

import boto3
import httpx
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws
from PIL import Image, ImageDraw

from rss_to_kindle.cloud import api, poller, preferences, store, worker
from rss_to_kindle.fetcher import FetchedPage, PublicFetchError

URL = "https://example.org/reading"
REQUEST = {"request_id": "my-test-identifier", "url": URL}


def page(content):
    return FetchedPage(200, httpx.Headers(), content, URL)


class CloudTests(unittest.TestCase):
    @patch.dict(os.environ, AWS_REGION="us-east-2")
    def test_signed_urls_use_regional_bucket_host(self):
        client = store.books()
        upload = client.generate_presigned_post("books-test", "sample.pdf")
        download = client.generate_presigned_url(
            "get_object", Params={"Bucket": "books-test", "Key": "sample.epub"}
        )
        for url in (upload["url"], download):
            self.assertEqual(httpx.URL(url).host, "books-test.s3.us-east-2.amazonaws.com")

    def setUp(self):
        self.enterContext(
            patch.dict(
                os.environ,
                dict(
                    AWS_DEFAULT_REGION="us-east-1",
                    AWS_ACCESS_KEY_ID="testing",
                    AWS_SECRET_ACCESS_KEY="testing",
                    JOBS="jobs",
                    FEEDS_TABLE="feeds",
                    BUCKET="books-test",
                    CONFIG="/config",
                    DELIVERY="preview",
                    SCHEDULED="no",
                ),
            )
        )
        os.environ.pop("AWS_PROFILE", None)
        os.environ.pop("AWS_REGION", None)
        self.enterContext(mock_aws())
        ddb = boto3.client("dynamodb")
        for name, keys in (
            ("jobs", ["id", "history", "created", "pending"]),
            ("feeds", ["id", "owner"]),
        ):
            options = {}
            if name == "jobs":
                options["GlobalSecondaryIndexes"] = [
                    dict(
                        IndexName="history",
                        KeySchema=[
                            dict(AttributeName="history", KeyType="HASH"),
                            dict(AttributeName="created", KeyType="RANGE"),
                        ],
                        Projection=dict(ProjectionType="ALL"),
                    ),
                    dict(
                        IndexName="pending",
                        KeySchema=[dict(AttributeName="pending", KeyType="HASH")],
                        Projection=dict(ProjectionType="KEYS_ONLY"),
                    ),
                ]
            else:
                options["GlobalSecondaryIndexes"] = [
                    dict(
                        IndexName="byOwner",
                        KeySchema=[dict(AttributeName="owner", KeyType="HASH")],
                        Projection=dict(ProjectionType="ALL"),
                    )
                ]
            ddb.create_table(
                TableName=name,
                KeySchema=[dict(AttributeName="id", KeyType="HASH")],
                AttributeDefinitions=[dict(AttributeName=k, AttributeType="S") for k in keys],
                BillingMode="PAY_PER_REQUEST",
                **options,
            )
        os.environ["QUEUE"] = boto3.client("sqs").create_queue(QueueName="test")["QueueUrl"]
        store.books().create_bucket(Bucket="books-test")
        self.fetch = self.enterContext(
            patch(
                "rss_to_kindle.extractor.safe_http_get",
                return_value=page(
                    b"<html><title>Monday reading</title><article><p>"
                    + b"Stories from our town. " * 30
                    + b"</p></article></html>"
                ),
            )
        )

    def request(self, method="POST", path="/jobs", data=REQUEST, status=202, user="test"):
        response = api.api(
            {
                "requestContext": {
                    "http": {"method": method},
                    "authorizer": {"jwt": {"claims": {"token_use": "access", "sub": user}}},
                },
                "rawPath": path,
                "body": json.dumps(data),
            },
            None,
        )
        self.assertEqual(response["statusCode"], status, response)
        return json.loads(response["body"])

    def run_job(self, job_id, attempt=1):
        worker.worker(
            {
                "Records": [
                    {"body": job_id, "attributes": {"ApproximateReceiveCount": str(attempt)}}
                ]
            },
            None,
        )
        return store.get(job_id)

    def test_preview(self):
        self.assertEqual(api.api({"requestContext": {}}, None)["statusCode"], 403)
        job = self.request()
        self.assertEqual(self.request()["id"], job["id"])
        self.request(data={**REQUEST, "url": URL + "/other"}, status=400)
        sqs = boto3.client("sqs")
        messages = sqs.receive_message(QueueUrl=os.environ["QUEUE"], MaxNumberOfMessages=10)[
            "Messages"
        ]
        self.assertEqual([m["Body"] for m in messages], [job["id"]])
        ready = self.run_job(job["id"])
        self.assertEqual(ready["status"], "ready")
        self.run_job(job["id"])
        self.fetch.assert_called_once()
        self.assertIn("download", self.request("GET", "/jobs/" + job["id"], status=200))
        self.assertEqual(self.request("GET", status=200)["jobs"][0]["status"], "ready")
        book = store.books().get_object(Bucket="books-test", Key=ready["book"])["Body"].read()
        self.assertEqual(ZipFile(BytesIO(book)).read("mimetype"), b"application/epub+zip")
        copy = self.request(data={"original": job["id"], "request_id": "another-identifier"})
        self.assertEqual(self.run_job(copy["id"])["status"], "ready")
        self.fetch.assert_called_once()

    def test_upload(self):
        upload = self.request("POST", "/uploads", {}, 200)["upload"]
        pdf = BytesIO()
        image = Image.new("RGB", (300, 400), "white")
        ImageDraw.Draw(image).text((20, 80), "Kindle sample", fill="black", font_size=28)
        image.save(pdf, "PDF")
        store.books().put_object(
            Bucket="books-test", Key="uploads/test/" + upload, Body=pdf.getvalue()
        )
        job = self.request(data={"upload": upload, "request_id": "sample-upload-identifier"})
        self.assertEqual(self.run_job(job["id"])["status"], "ready")
        self.fetch.assert_not_called()

    def test_feed(self):
        feed = self.request("POST", "/feeds", {"url": URL}, 201)
        path = "/feeds/" + feed["id"]
        self.request("PATCH", path, {"enabled": False}, 200)
        with patch.object(
            poller,
            "safe_http_get",
            return_value=page(
                b"<rss version='2.0'><channel><item><link>https://example.org/a</link></item></channel></rss>"
            ),
        ) as fetch:
            poller.poll({}, None)
            fetch.assert_not_called()
            self.request("PATCH", path, {"enabled": True}, 200)
            poller.poll({}, None)
            fetch.assert_not_called()
            os.environ["SCHEDULED"] = "yes"
            preferences.save("test", {"scheduled": True})
            poller.poll({"id": "scheduler-event"}, None)
            poller.poll({}, None)
            self.assertEqual(len(self.request("GET", status=200)["jobs"]), 1)
            os.environ["DELIVERY"] = "ses"
            store.jobs().put_item(
                Item={"id": "settings#test", "scheduled": True, "delivery": "ses"}
            )
            poller.poll({}, None)
            self.assertEqual(len(self.request("GET", status=200)["jobs"]), 2)
        self.request("DELETE", path, {}, 200)
        self.assertEqual(store.all_feeds(), [])

    def test_recover(self):
        with patch.object(
            store, "dispatch", side_effect=EndpointConnectionError(endpoint_url="sqs")
        ):
            item = self.request()
        self.assertIn("pending", store.get(item["id"]))
        store.recover({}, None)
        self.assertNotIn("pending", store.get(item["id"]))
        store.claim(item["id"])
        self.assertIsNone(store.claim(item["id"]))

    def test_retry(self):
        self.fetch.side_effect = PublicFetchError("temporary failure")
        job = self.request()
        for attempt, status in [(1, "retrying"), (2, "retrying"), (3, "failed")]:
            with self.assertRaises(RuntimeError):
                self.run_job(job["id"], attempt)
            self.assertEqual(store.get(job["id"])["status"], status)

    def test_ambiguous_send(self):
        os.environ["DELIVERY"] = "smtp"
        config = dict(
            smtp_host="smtp.example.org",
            smtp_port=587,
            sender_email="from@example.org",
            sender_password="test",
            kindle_email="to@example.org",
        )
        store.jobs().put_item(Item={"id": "settings#test", "delivery": "smtp"})
        job = self.request()
        with (
            patch.object(preferences, "secrets", return_value=config),
            patch.object(worker.smtplib, "SMTP") as smtp,
        ):
            send = smtp.return_value.__enter__.return_value.send_message
            send.side_effect = TimeoutError
            self.assertEqual(self.run_job(job["id"])["status"], "uncertain")
            self.run_job(job["id"])
            send.assert_called_once()

    def test_expired_send_is_never_retried(self):
        job = store.claim(self.request()["id"])
        store.update(job, "sending")
        with patch.object(time, "time", return_value=time.time() + 700):
            self.assertEqual(self.run_job(job["id"])["status"], "uncertain")
        self.fetch.assert_not_called()

    def test_mode_change(self):
        job = self.request()
        preferences.save("test", {"days": 5})
        self.assertEqual(self.run_job(job["id"])["status"], "failed")
        self.fetch.assert_not_called()

    def test_ses_accepts_once(self):
        from unittest.mock import Mock

        os.environ["DELIVERY"] = "ses"
        config = {"sender_email": "sender@example.org", "kindle_email": "kindle@example.org"}
        store.jobs().put_item(Item={"id": "settings#test", "delivery": "ses", **config})
        job = self.request()
        original_client = boto3.client
        ses = Mock()

        def clients(service, **kwargs):
            if service == "sesv2":
                self.assertEqual(kwargs["config"].retries["total_max_attempts"], 1)
                return ses
            return original_client(service, **kwargs)

        with patch.object(boto3, "client", side_effect=clients):
            self.assertEqual(self.run_job(job["id"])["status"], "sent")
            self.run_job(job["id"])
        ses.send_email.assert_called_once()
        payload = ses.send_email.call_args.kwargs
        self.assertEqual(payload["Destination"]["ToAddresses"], ["kindle@example.org"])
        self.assertIn(b"application/epub+zip", payload["Content"]["Raw"]["Data"])

    def test_migration_is_repeatable_and_does_not_dispatch(self):
        from pathlib import Path

        from click.testing import CliRunner

        from infra import manage
        from rss_to_kindle.job_queue import JobStore

        runner = CliRunner()
        with (
            runner.isolated_filesystem(),
            patch.object(
                manage,
                "outputs",
                return_value={"ScheduleEnabled": "no", "JobsTable": "jobs", "FeedsTable": "feeds"},
            ),
        ):
            Path("sent.json").write_text(json.dumps({URL: {"title": "Earlier delivery"}}))
            Path("feeds.env").write_text("FEEDS=https://example.org/feed")
            JobStore(Path("old.db")).enqueue(URL, "request-123456789")
            for _ in range(2):
                result = runner.invoke(
                    manage.main,
                    [
                        "migrate",
                        "test",
                        "--sent",
                        "sent.json",
                        "--sqlite",
                        "old.db",
                        "--feeds-from",
                        "feeds.env",
                    ],
                    catch_exceptions=False,
                )
                self.assertEqual(result.exit_code, 0)
        self.assertEqual(store.jobs().scan()["Count"], 2)
        self.assertEqual(len(store.all_feeds()), 1)
        os.environ["DELIVERY"] = "ses"
        store.jobs().put_item(Item={"id": "settings#test", "delivery": "ses"})
        self.assertEqual(store.enqueue("test", "rss", URL, url=URL)["status"], "sent")
        self.assertNotIn(
            "Messages", boto3.client("sqs").receive_message(QueueUrl=os.environ["QUEUE"])
        )

    def test_operator_defaults_to_the_signed_in_role(self):
        import click

        from infra import manage

        iam = boto3.client("iam")
        role = iam.create_role(
            RoleName="AccountFullAccessRole", Path="/managed/", AssumeRolePolicyDocument="{}"
        )["Role"]["Arn"]
        iam.create_user(UserName="DevAdmin")
        real_client = boto3.client

        def signed_in_as(arn):
            sts = Mock(**{"get_caller_identity.return_value": {"Arn": arn}})
            return patch.object(
                boto3, "client", lambda name: sts if name == "sts" else real_client(name)
            )

        with signed_in_as("arn:aws:sts::123456789012:assumed-role/AccountFullAccessRole/owner"):
            self.assertEqual(manage.operator_arn(None), role)
        self.assertTrue(manage.operator_arn("DevAdmin").endswith(":user/DevAdmin"))
        with (
            signed_in_as("arn:aws:iam::123456789012:root"),
            self.assertRaises(click.ClickException),
        ):
            manage.operator_arn(None)

    def test_last_attempt_timeout_is_reconciled(self):
        job = store.claim(self.request()["id"], attempt=3)
        store.dispatch(job["id"])
        self.assertEqual(store.get(job["id"])["pending"], "active")
        with patch.object(time, "time", return_value=time.time() + 700):
            store.recover({}, None)
        self.assertEqual(store.get(job["id"])["status"], "failed")

    def test_settings_never_expose_credentials(self):
        from pathlib import Path

        from click.testing import CliRunner

        from infra import manage

        runner = CliRunner()
        with (
            runner.isolated_filesystem(),
            patch.object(
                manage,
                "outputs",
                return_value={
                    "ConfigPath": "/config",
                    "JobsTable": "jobs",
                    "DeliveryMode": "smtp",
                    "ScheduleEnabled": "no",
                },
            ),
        ):
            Path(".env").write_text(
                "SENDER_EMAIL=from@example.org\nKINDLE_EMAIL=reader@kindle.com\n"
                'SENDER_PASSWORD=private-password\nSUBSTACK_SESSION_COOKIE={"value":"secret","expires":12345}\n'
            )
            result = runner.invoke(
                manage.main, ["configure", "test", "--smtp"], catch_exceptions=False
            )
            self.assertEqual(result.exit_code, 0)
        self.assertEqual(
            preferences.secrets("test", preferences.profile("test"))["sender_password"],
            "private-password",
        )
        info = self.request("GET", "/settings", status=200)
        self.assertEqual(info["kindle_email"], "reader@kindle.com")
        self.assertTrue(info["cookies"])
        self.assertNotIn("secret", json.dumps(info))
        self.assertNotIn("private-password", json.dumps(info))
        self.assertEqual(self.request("GET", status=200)["jobs"], [])

    def test_two_readers_cannot_access_each_others_books_or_feeds(self):
        job = self.request()
        self.run_job(job["id"])
        other = self.request(user="second")
        self.assertNotEqual(job["id"], other["id"])
        self.assertEqual(
            [j["id"] for j in self.request("GET", status=200, user="second")["jobs"]], [other["id"]]
        )
        self.request("GET", "/jobs/" + job["id"], status=404, user="second")
        self.request(
            data={"original": job["id"], "request_id": "another-request-id"},
            status=404,
            user="second",
        )
        feed = self.request("POST", "/feeds", {"url": URL}, 201)
        self.assertEqual(self.request("GET", "/feeds", status=200, user="second")["feeds"], [])
        for method in ("PATCH", "POST", "DELETE"):
            self.request(method, "/feeds/" + feed["id"], {"enabled": False}, 404, user="second")
        self.assertNotEqual(
            feed["id"], self.request("POST", "/feeds", {"url": URL}, 201, user="second")["id"]
        )
        post = self.request("POST", "/uploads", {}, 200)
        self.assertTrue(post["fields"]["key"].startswith("uploads/test/"))
        with patch.object(poller, "safe_http_get") as fetch:
            poller.poll({"feed_id": feed["id"], "owner": "second"}, None)
            fetch.assert_not_called()

    def test_settings_are_private_and_credentials_are_write_only(self):
        os.environ.update(DELIVERY="smtp", SCHEDULED="yes")
        first = dict(
            sender_email="first@gmail.com",
            kindle_email="reader@kindle.com",
            sender_password="app-pass",
            delivery="smtp",
            scheduled=True,
            substack_session_cookie="private-cookie",
        )
        result = self.request("PATCH", "/settings", first, 200)
        self.assertTrue(result["password_saved"])
        self.assertNotIn("app-pass", json.dumps(result))
        self.assertNotIn("private-cookie", json.dumps(store.jobs().scan()["Items"], default=str))
        other = self.request("GET", "/settings", status=200, user="second")
        self.assertFalse(other["password_saved"])
        self.assertFalse(other["scheduled"])
        self.assertEqual(other["delivery"], "preview")
        self.request("PATCH", "/settings", {"revision": 1, "smtp_host": "localhost"}, 400)
        self.request("PATCH", "/settings", {"revision": 1, "sender_email": "other@gmail.com"}, 400)
        self.request("PATCH", "/settings", {"revision": 1, "days": 7}, 200)
        self.assertEqual(
            preferences.secrets("test", preferences.profile("test"))["sender_password"], "app-pass"
        )
        self.request("PATCH", "/settings", {"revision": 1, "days": 3}, 400)
        self.request(
            "PATCH", "/settings", {"revision": 2, "delivery": "preview", "sender_password": ""}, 200
        )
        self.assertNotIn(
            "sender_password", preferences.secrets("test", preferences.profile("test"))
        )

    def test_invites_and_revocation(self):
        from infra.identity.owner import authorize

        os.environ.update(ACCESS="invited", GOOGLE_OWNER="owner@example.org")

        def sign_in(user, address):
            authorize(
                {
                    "triggerSource": "TokenGeneration_HostedAuth",
                    "userName": "Google_123",
                    "request": {
                        "userAttributes": {"sub": user, "email_verified": "true", "email": address}
                    },
                },
                None,
            )

        sign_in("test", "owner@example.org")
        with self.assertRaises(ValueError):
            sign_in("other", "new@example.org")
        self.request("POST", "/invitations", {"email": "new@example.org"}, 200)
        sign_in("other", "new@example.org")
        self.request("POST", "/invitations", {"email": "third@example.org"}, 403, user="other")
        self.assertNotIn("invitations", self.request("GET", "/settings", status=200, user="other"))
        job = self.request(user="other")
        self.request("POST", "/invitations", {"email": "new@example.org", "remove": True}, 200)
        self.request("GET", status=403, user="other")
        self.assertEqual(self.run_job(job["id"])["status"], "failed")

    def test_each_reader_sends_only_using_their_own_profile(self):
        os.environ["DELIVERY"] = "smtp"
        for name in ("alice", "bob"):
            self.request(
                "PATCH",
                "/settings",
                dict(
                    sender_email=name + "@gmail.com",
                    kindle_email=name + "@kindle.com",
                    sender_password=name + "-secret",
                    delivery="smtp",
                ),
                200,
                user=name,
            )
        with patch.object(worker.smtplib, "SMTP") as smtp:
            server = smtp.return_value.__enter__.return_value
            for name in ("alice", "bob"):
                job = self.request(user=name)
                self.assertEqual(self.run_job(job["id"])["status"], "sent")
                server.login.assert_called_with(name + "@gmail.com", name + "-secret")
                self.assertEqual(
                    str(server.send_message.call_args.args[0]["To"]), name + "@kindle.com"
                )
                self.assertIsInstance(smtp.call_args.args[1], int)

    def test_polling_is_optional_and_same_feed_is_independent(self):
        os.environ["SCHEDULED"] = "yes"
        for name in ("alice", "bob"):
            self.request("POST", "/feeds", {"url": URL}, 201, user=name)
        with patch.object(
            poller,
            "safe_http_get",
            return_value=page(
                b"<rss version='2.0'><channel><item><link>https://example.org/a</link></item></channel></rss>"
            ),
        ):
            preferences.save("alice", {"scheduled": True})
            poller.poll({}, None)
            self.assertEqual(len(self.request("GET", status=200, user="alice")["jobs"]), 1)
            self.assertEqual(self.request("GET", status=200, user="bob")["jobs"], [])
            preferences.save("bob", {"scheduled": True})
            poller.poll({}, None)
            self.assertEqual(len(self.request("GET", status=200, user="bob")["jobs"]), 1)
            self.assertEqual(len(self.request("GET", status=200, user="alice")["jobs"]), 1)

    def test_feed_index_backfill_fallback_stays_private(self):
        from botocore.exceptions import ClientError

        for name in ("alice", "bob"):
            self.request("POST", "/feeds", {"url": URL}, 201, user=name)
        table = store.feeds()
        error = {
            "Code": "ValidationException",
            "Message": "Cannot read from backfilling global secondary index: byOwner",
        }
        with (
            patch.object(store, "feeds", return_value=table),
            patch.object(table, "query", side_effect=ClientError({"Error": error}, "Query")),
        ):
            rows = self.request("GET", "/feeds", status=200, user="alice")["feeds"]
            self.assertEqual([row["owner"] for row in rows], ["alice"])
            error["Code"] = "AccessDeniedException"
            with self.assertRaises(ClientError):
                store.all_feeds("alice")
