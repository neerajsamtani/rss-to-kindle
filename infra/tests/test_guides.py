"""Character guides: web API, generation worker, and the Kindle client talking to its API."""

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import boto3

from infra.tests import test_cloud
from rss_to_kindle.cloud import devices, guide_worker, guides, preferences, store
from rss_to_kindle.dictionary.characters import ModelError
from rss_to_kindle.dictionary.epub import SECTION_CHARS, read_book
from tests.test_dictionary import epub

UPLOAD = "a" * 32
BOOK = epub(
    {f"{i}.xhtml": f"<p>Mara{i} waved.</p><p>{'x' * (SECTION_CHARS - 100)}</p>" for i in range(4)}
)


def answer(system, user):
    passage = user.partition("<passage>")[2]
    who = next(f"Mara{i}" for i in range(4) if f"Mara{i} waved" in passage)
    fact = {"text": f"Waver {who}.", "quote": f"{who} waved"}
    return {"characters": [{"who": who, "names": [], "identity": [fact]}]}


def compiled(profiles, title, identifier, language, target, compiler):
    target.write_text(json.dumps([title, language, [p.names[0] for p in profiles]]))


class GuideCase(unittest.TestCase):
    request = test_cloud.CloudTests.request

    def setUp(self):
        test_cloud.CloudTests.setUp(self)
        sqs = boto3.client("sqs")
        self.enterContext(
            patch.dict(
                os.environ,
                GUIDES="guides",
                GUIDE_QUEUE=sqs.create_queue(QueueName="guides")["QueueUrl"],
                API="https://api.example.test",
            )
        )
        boto3.client("dynamodb").create_table(
            TableName="guides",
            KeySchema=[dict(AttributeName="id", KeyType="HASH")],
            AttributeDefinitions=[
                dict(AttributeName=k, AttributeType="S") for k in ("id", "owner", "created")
            ],
            BillingMode="PAY_PER_REQUEST",
            GlobalSecondaryIndexes=[
                dict(
                    IndexName="byOwner",
                    KeySchema=[
                        dict(AttributeName="owner", KeyType="HASH"),
                        dict(AttributeName="created", KeyType="RANGE"),
                    ],
                    Projection=dict(ProjectionType="ALL"),
                )
            ],
        )
        self.model = self.enterContext(
            patch.object(guide_worker, "openrouter", return_value=answer)
        )
        self.enterContext(patch.object(guide_worker.pipeline, "find_compiler", return_value="k"))
        self.enterContext(patch.object(guide_worker.pipeline, "compile_dictionary", compiled))
        store.books().put_object(Bucket="books-test", Key=f"uploads/test/{UPLOAD}", Body=BOOK)
        preferences.save("test", {"revision": 0, "openrouter_key": "sk-or-test"})

    def add(self):
        return self.request(path="/dictionaries", data={"upload": UPLOAD})

    def files(self):
        found = store.books().list_objects_v2(Bucket="books-test", Prefix="dictionaries/")
        return [item["Key"].rsplit("/", 1)[1] for item in found.get("Contents", [])]

    def work(self, remaining=900_000, attempt=1):
        """Run queued messages until the queue is empty."""
        sqs, queue = boto3.client("sqs"), os.environ["GUIDE_QUEUE"]
        runs = 0
        while messages := sqs.receive_message(QueueUrl=queue).get("Messages"):
            for message in messages:
                sqs.delete_message(QueueUrl=queue, ReceiptHandle=message["ReceiptHandle"])
                runs += 1
                record = {
                    "body": message["Body"],
                    "attributes": {"ApproximateReceiveCount": str(attempt)},
                }
                left = remaining if callable(remaining) else lambda: remaining
                guide_worker.worker(
                    {"Records": [record]}, SimpleNamespace(get_remaining_time_in_millis=left)
                )
        return runs

    def listed(self, user="test"):
        return self.request("GET", "/dictionaries", {}, 200, user)

    def built(self, guide_id, user="test"):
        key = f"dictionaries/{user}/{guide_id}/guide.mobi"
        return json.loads(store.books().get_object(Bucket="books-test", Key=key)["Body"].read())


class GuideTests(GuideCase):
    def test_guide_is_made_once(self):
        guide = self.add()
        self.assertEqual(guide["status"], "queued")
        self.assertEqual(self.add()["id"], guide["id"])
        self.work()
        (shown,) = self.listed()["dictionaries"]
        self.assertEqual((shown["status"], shown["title"]), ("ready", "Tale"))
        self.assertEqual(self.built(guide["id"]), ["Tale", "en", [f"Mara{i}" for i in range(4)]])
        details = self.request("GET", "/dictionaries/" + guide["id"], {}, 200)
        self.assertIn("guide.mobi", details["download"])
        # Nothing that quotes the book is kept, and a finished guide isn't paid for twice.
        self.assertEqual(self.files(), ["guide.mobi"])
        self.request("PATCH", "/dictionaries/" + guide["id"], {}, 400)
        self.add()
        self.assertEqual(self.work(), 0)

    def test_simultaneous_requests_build_once(self):
        self.add()
        # The second request looked before the first one was saved.
        with patch.object(guides, "owned", side_effect=[None, self.stored()]):
            self.add()
        self.assertEqual(self.work(), 1)
        failed = {**self.stored(), "status": "failed"}
        guides.table().put_item(Item=failed)
        guides.retry(failed)
        with self.assertRaises(ValueError):
            guides.retry(failed)

    def stored(self):
        return guides.table().scan()["Items"][0]

    def count(self):
        self.calls = 0

        def complete(system, user):
            self.calls += 1
            return answer(system, user)

        return complete

    def test_long_book_continues_in_another_invocation(self):
        self.add()
        clock = iter([900_000, 1_000] * 10)
        with patch.object(guide_worker, "openrouter", return_value=self.count()):
            self.assertGreater(self.work(remaining=lambda: next(clock)), 1)
        self.assertEqual(self.calls, 4)
        self.assertEqual(self.listed()["dictionaries"][0]["status"], "ready")

    def test_removal_stops_the_worker(self):
        guide = self.add()

        def interrupted(system, user):
            self.request("DELETE", "/dictionaries/" + guide["id"], {}, 200)
            return answer(system, user)

        self.model.return_value = interrupted
        self.work()
        self.assertEqual(self.listed()["dictionaries"], [])
        self.assertEqual(self.files(), [])

    def test_failures_are_explained_and_can_be_retried(self):
        guide = self.add()
        self.model.return_value = lambda *_: (_ for _ in ()).throw(ModelError("Out of credit."))
        self.work()
        (shown,) = self.listed()["dictionaries"]
        self.assertEqual((shown["status"], shown["error"]), ("failed", "Out of credit."))
        self.model.return_value = answer
        self.request("PATCH", "/dictionaries/" + guide["id"], {})
        self.work()
        self.assertEqual(self.listed()["dictionaries"][0]["status"], "ready")
        self.assertNotIn("error", self.listed()["dictionaries"][0])

    def test_unexpected_and_expired_failures_are_reported(self):
        guide = self.add()
        with patch.object(guide_worker, "read", side_effect=OSError):
            with self.assertRaises(RuntimeError):
                self.work(attempt=3)
        self.assertIn("could not be built", self.listed()["dictionaries"][0]["error"])
        store.books().delete_object(Bucket="books-test", Key=f"uploads/test/{UPLOAD}")
        self.request("PATCH", "/dictionaries/" + guide["id"], {})
        self.work()
        self.assertIn("expired", self.listed()["dictionaries"][0]["error"])

    def test_stalled_guide_is_reported(self):
        guide = self.add()
        guides.table().update_item(
            Key={"id": guide["id"]},
            UpdateExpression="SET updated=:old",
            ExpressionAttributeValues={":old": "2026-01-01T00:00:00+00:00"},
        )
        self.assertEqual(self.listed()["dictionaries"][0]["status"], "failed")

    def test_requests_are_validated_and_private(self):
        for upload in ("b" * 32, "../x", None):
            self.request(path="/dictionaries", data={"upload": upload}, status=400)
        # Another reader has no key yet, and can't use someone else's upload or guide.
        self.assertFalse(self.listed("second")["ready"])
        data = {"upload": UPLOAD}
        self.request(path="/dictionaries", data=data, status=400, user="second")
        preferences.save("second", {"revision": 0, "openrouter_key": "sk-or-second"})
        self.request(path="/dictionaries", data=data, status=400, user="second")
        guide = self.add()
        for method in ("GET", "PATCH", "DELETE"):
            self.request(method, "/dictionaries/" + guide["id"], {}, 404, "second")
        self.assertEqual(self.listed("second")["dictionaries"], [])

    def test_key_is_never_returned(self):
        info = self.request("GET", "/settings", {}, 200)
        self.assertTrue(info["openrouter_saved"])
        self.assertNotIn("sk-or", json.dumps(info))

    def test_uploaded_epub_is_delivered_unchanged(self):
        job = self.request(data={"upload": UPLOAD, "request_id": "epub-request-0001"})
        done = test_cloud.CloudTests.run_job(self, job["id"])
        self.assertEqual((done["status"], done["title"]), ("ready", "Tale"))
        stored = store.books().get_object(Bucket="books-test", Key=done["book"])
        self.assertEqual(stored["Body"].read(), BOOK)

    def test_chosen_title_is_used_for_the_book_and_its_guide(self):
        chosen = {"upload": UPLOAD, "title": " My Tale "}
        job = self.request(data={**chosen, "request_id": "epub-request-0002"})
        done = test_cloud.CloudTests.run_job(self, job["id"])
        self.assertEqual((done["status"], done["title"]), ("ready", "My Tale"))
        stored = store.books().get_object(Bucket="books-test", Key=done["book"])
        self.assertEqual(read_book(stored["Body"].read()).title, "My Tale")
        guide = self.request(path="/dictionaries", data=chosen)
        self.work()
        self.assertEqual(self.built(guide["id"])[0], "My Tale")
        for title in ("a\nb", "x" * 201, 5):
            data = {**chosen, "title": title, "request_id": "epub-request-0003"}
            self.request(data=data, status=400)
            self.request(path="/dictionaries", data=data, status=400)


class DeviceTests(GuideCase):
    def setUp(self):
        super().setUp()
        self.device = self.request(path="/devices", data={"name": "My Kindle"}, status=201)

    def call(self, path, method="GET", body=None, token=None):
        return devices.handler(
            {
                "requestContext": {"http": {"method": method}},
                "rawPath": path,
                "headers": {"authorization": "Bearer " + (token or self.device["token"])},
                "body": body,
            },
            None,
        )

    def test_token_is_shown_once_and_revocable(self):
        self.assertNotIn(self.device["token"], json.dumps(self.listed()))
        self.assertNotIn(self.device["token"], str(guides.table().scan()["Items"]))
        self.assertEqual(self.call("/device/manifest")["statusCode"], 200)
        for token in ("x" * 43, "", self.device["id"]):
            self.assertEqual(self.call("/device/manifest", token=token or " ")["statusCode"], 401)
        self.request("DELETE", "/devices/" + self.device["id"], {}, 404, "second")
        self.request("DELETE", "/devices/" + self.device["id"], {}, 200)
        self.assertEqual(self.call("/device/manifest")["statusCode"], 401)

    def test_revoked_member_loses_device_access(self):
        store.jobs().delete_item(Key={"id": "member#test"})
        self.assertEqual(self.call("/device/manifest")["statusCode"], 401)

    def test_manifest_lists_only_the_owners_finished_guides(self):
        self.add()
        self.assertEqual(self.call("/device/manifest")["body"], "guides 1\n")
        self.work()
        guide = self.listed()["dictionaries"][0]
        _, line, end = self.call("/device/manifest")["body"].split("\n")
        fields = line.split("\t")
        self.assertEqual((fields[0], end), (guide["id"], ""))
        self.assertRegex(fields[2], r"^character-guide-tale-[a-f0-9]{8}\.mobi$")
        other = self.request(path="/devices", data={"name": "K"}, status=201, user="second")
        self.assertEqual(self.call("/device/manifest", token=other["token"])["body"], "guides 1\n")

    def test_acknowledgement_is_validated(self):
        good = "c" * 64 + "\n"
        self.assertEqual(self.call("/device/ack", "POST", good)["statusCode"], 200)
        self.assertEqual(self.listed()["devices"][0]["installed"], ["c" * 64])
        for body in ("nonsense", good * 200, "x" * 20_000):
            self.assertGreaterEqual(self.call("/device/ack", "POST", body)["statusCode"], 400)

    def test_device_names_and_count_are_limited(self):
        for name in ("", " ", "a\nb", "x" * 61, 5):
            self.request(path="/devices", data={"name": name}, status=400)
        for index in range(4):
            self.request(path="/devices", data={"name": str(index)}, status=201)
        self.request(path="/devices", data={"name": "one too many"}, status=400)


class ClientTests(GuideCase):
    """Runs the shell client in a temporary directory instead of /mnt/us."""

    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.damage = self.offline = False
        case = self

        class Proxy(BaseHTTPRequestHandler):
            def reply(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                if path.startswith("/s3/"):
                    key = unquote(path.removeprefix("/s3/"))
                    obj = store.books().get_object(Bucket="books-test", Key=key)
                    body = obj["Body"].read()
                    return self.reply(200, body[:-1] if case.damage else body)
                if case.offline:
                    return self.reply(200, b"<html>Sign in to Wi-Fi</html>")
                size = int(self.headers.get("Content-Length") or 0)
                result = devices.handler(
                    {
                        "requestContext": {"http": {"method": self.command}},
                        "rawPath": path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": self.rfile.read(size).decode(),
                    },
                    None,
                )
                body = result["body"].replace(
                    "https://books-test.s3.us-east-1.amazonaws.com/", f"{case.url}/s3/"
                )
                self.reply(result["statusCode"], body.encode())

            do_POST = do_GET  # noqa: N815

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Proxy)
        self.url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        os.environ["API"] = self.url
        token = self.request(path="/devices", data={"name": "K"}, status=201)["token"]
        response = devices.handler(
            {
                "requestContext": {"http": {"method": "GET"}},
                "rawPath": "/device/install",
                "headers": {"authorization": "Bearer " + token},
            },
            None,
        )
        self.installer = self.local(response["body"])
        self.home = self.root / "us/extensions/character-guides"
        self.books = self.root / "us/documents/dictionaries"

    def local(self, script):
        return (
            script.replace("/mnt/us", str(self.root / "us"))
            .replace("/tmp/character-guides.lock", str(self.root / "lock"))
            .replace("/etc/upstart", str(self.root / "no-upstart"))
        )

    def sh(self, *args, script=None):
        return subprocess.run(
            ["sh", *args], input=script, capture_output=True, text=True, timeout=60
        )

    def sync(self):
        return self.sh(str(self.home / "sync.sh"))

    def test_guides_are_installed_repaired_and_removed(self):
        guide = self.add()
        self.work()
        result = self.sh(script=self.installer)
        self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout)
        self.assertIn("Use Sync Dictionaries in KUAL", result.stdout)
        (book,) = self.books.iterdir()
        self.assertEqual(len(json.loads(book.read_text())[2]), 4)
        device = self.listed()["devices"][0]
        self.assertEqual(device["installed"], [guide["id"]])
        self.assertIn("up to date", self.sync().stdout)

        # Pairing again starts from an empty record, which has to be filled in.
        guides.table().update_item(Key={"id": device["id"]}, UpdateExpression="REMOVE installed")
        self.sync()
        self.assertEqual(self.listed()["devices"][0]["installed"], [guide["id"]])

        book.unlink()
        self.damage = True
        result = self.sync()
        self.assertEqual(result.returncode, 1)
        self.assertIn("arrived damaged", result.stdout)
        self.assertFalse(book.exists())
        self.damage = False
        self.assertEqual(self.sync().returncode, 0)
        self.assertTrue(book.exists())

        # A Wi-Fi login page is not an empty library, and other dictionaries are never touched.
        mine = self.books / "character-guide-mine.mobi"
        mine.write_text("sideloaded")
        self.offline = True
        self.assertEqual(self.sync().returncode, 1)
        self.assertTrue(book.exists())
        self.offline = False
        self.request("DELETE", "/dictionaries/" + guide["id"], {}, 200)
        self.assertIn("Removed", self.sync().stdout)
        self.assertEqual(list(self.books.iterdir()), [mine])
        self.assertEqual(self.listed()["devices"][0]["installed"], [])
        self.assertFalse((self.root / "lock").exists())

    def test_hostile_manifest_cannot_choose_other_files(self):
        self.sh(script=self.installer)
        body = b"bad"
        digest = hashlib.sha256(body).hexdigest()
        store.books().put_object(Bucket="books-test", Key="x", Body=body)
        names = ("../../evil", "character-guide-../x.mobi", "character-guide-$(id).mobi", "a.mobi")
        lines = ["\t".join(["d" * 64, digest, n, f"{self.url}/s3/x"]) for n in names] + [
            "\t".join(["e" * 64, digest, "character-guide-a.mobi", "file:///etc/passwd"])
        ]
        with patch.object(devices, "manifest", return_value="\n".join(["guides 1", *lines, ""])):
            result = self.sync()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("Skipped"), 5)
        self.assertEqual(list(self.books.iterdir()), [])

    def test_only_one_sync_runs_and_a_dead_one_does_not_block(self):
        self.sh(script=self.installer)
        lock = self.root / "lock"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()))
        self.assertIn("Another sync", self.sync().stdout)
        (lock / "pid").write_text("999999")
        self.assertIn("up to date", self.sync().stdout)

    def test_truncated_installer_does_nothing(self):
        result = self.sh(script=self.installer[: self.installer.index("finish\n", 5000)])
        self.assertNotIn("Checking", result.stdout)
        self.assertFalse((self.home / "config").exists())


if __name__ == "__main__":
    unittest.main()
