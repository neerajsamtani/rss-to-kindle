from ..feed import filter_recent, parse_feed
from ..fetcher import safe_http_get
from . import access, preferences, store


def poll(event, context) -> None:
    table = store.feeds()
    failures = 0
    if "feed_id" in event:
        item = table.get_item(Key={"id": event["feed_id"]}, ConsistentRead=True).get("Item")
        if not item or not event.get("owner") or item.get("owner") != event["owner"]:
            return
        feeds = [item]
    else:
        feeds = store.all_feeds()
    for feed in feeds:
        user = feed["owner"]
        info = preferences.profile(user)
        if (
            not feed["enabled"]
            or not access.member(user)
            or ("feed_id" not in event and not preferences.scheduled(info))
        ):
            continue
        error = ""
        try:
            page = safe_http_get(feed["url"])
            if page.status_code >= 400:
                raise RuntimeError("Feed unavailable")
            for article in filter_recent(
                parse_feed(page.content, page.url), days=int(info.get("days", 3))
            ):
                if article.url and len(article.url) <= 4096:
                    store.enqueue(
                        user,
                        "rss",
                        article.url,
                        url=article.url,
                        feed=feed["id"],
                        feed_author=article.author[:512],
                        feed_published=article.published[:256],
                        feed_substack=article.is_substack,
                    )
        except Exception as exc:
            print(f"Feed {feed['id']} failed ({type(exc).__name__})")
            error = "Could not check this feed. Verify the URL and retry."
            failures += 1
        try:
            table.update_item(
                Key={"id": feed["id"]},
                ConditionExpression="attribute_exists(id)",
                UpdateExpression="SET checked=:now, #err=:error",
                ExpressionAttributeNames={"#err": "error"},
                ExpressionAttributeValues={":now": store.now(), ":error": error},
            )
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            pass  # Removed during the fetch.
    if failures:
        raise RuntimeError(f"{failures} feed checks failed")
