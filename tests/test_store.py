import sqlite3
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from planet.config import Feed
from planet.model import Entry, FeedMeta, Item
from planet.store import Store

A, B = "https://a.example/feed", "https://b.example/feed"


@pytest.fixture
def store() -> Iterator[Store]:
    s = Store.open(":memory:")
    s.sync_subscriptions([Feed(url=A, name="Alpha"), Feed(url=B, name="beta")])
    yield s
    s.close()


def entry(i: int, date: float | None = None, title: str | None = None) -> Entry:
    return Entry(
        entry_id=f"id-{i}",
        title=f"t{i}" if title is None else title,
        link=f"https://e/{i}",
        content=f"<p>{i}</p>",
        date=date,
    )


def ids(items: Sequence[Item]) -> list[str]:
    return [i.entry_id for i in items]


def test_sync_adds_renames_and_drops(store: Store) -> None:
    store.upsert_entries(B, [entry(1, date=1.0)], now=10.0)
    store.sync_subscriptions([Feed(url=A, name="Alpha 2")])
    assert [c.name for c in store.channels()] == ["Alpha 2"]
    assert store.select_items(limit=10) == []  # B's entries went with it


def test_validators_round_trip(store: Store) -> None:
    assert store.validators(A) == (None, None)
    store.record_success(A, FeedMeta(title="T"), '"e"', "lm", now=1.0, processed_with=1)
    assert store.validators(A) == ('"e"', "lm")
    store.record_not_modified(A, '"e2"', "lm", now=2.0)
    assert store.validators(A) == ('"e2"', "lm")


def test_processing_version_is_unknown_until_a_full_fetch(store: Store) -> None:
    assert store.processed_with(A) is None
    store.record_success(A, FeedMeta(), '"e"', None, now=1.0, processed_with=3)
    assert store.processed_with(A) == 3
    # neither a 304 nor a failure processes the feed, so the version stays
    store.record_not_modified(A, '"e"', None, now=2.0)
    store.record_error(A, "HTTP 500", now=3.0)
    assert store.processed_with(A) == 3


def test_error_message_shows_until_next_success(store: Store) -> None:
    store.record_error(A, "HTTP 404", now=1.0)
    assert {c.url: c.message for c in store.channels()}[A] == "HTTP 404"
    store.record_success(A, FeedMeta(), None, None, now=2.0, processed_with=1)
    assert {c.url: c.message for c in store.channels()}[A] is None


def test_upsert_updates_content_and_keeps_known_date(store: Store) -> None:
    store.upsert_entries(A, [entry(1, date=5.0)], now=100.0)
    store.upsert_entries(A, [entry(1, title="edited")], now=200.0)  # date dropped
    (item,) = store.select_items(limit=10)
    assert item.title == "edited"
    assert item.date == 5.0


def test_undated_entries_get_the_epoch_and_sort_last(store: Store) -> None:
    store.upsert_entries(A, [entry(1)], now=100.0)
    store.upsert_entries(B, [entry(2, date=1.0)], now=100.0)
    assert [(i.entry_id, i.date) for i in store.select_items(limit=10)] == [
        ("id-2", 1.0),
        ("id-1", 0.0),
    ]


def test_prune_keeps_newest_per_feed(store: Store) -> None:
    store.upsert_entries(A, [entry(i, date=float(i)) for i in range(15)], now=0.0)
    store.upsert_entries(B, [entry(100, date=1.0)], now=0.0)
    assert store.prune(keep_per_feed=10) == 5
    items = store.select_items(limit=100)
    assert len(items) == 11
    assert min(i.date for i in items if i.channel.url == A) == 5.0


def test_select_newest_first_with_per_feed_cap_and_limit(store: Store) -> None:
    store.upsert_entries(A, [entry(i, date=float(10 + i)) for i in range(5)], now=0.0)
    store.upsert_entries(B, [entry(100 + i, date=float(i + 1)) for i in range(5)], now=0.0)
    assert ids(store.select_items(limit=3, per_feed=2)) == ["id-4", "id-3", "id-104"]
    assert len(store.select_items(limit=100, per_feed=0)) == 10


def test_same_entry_in_two_feeds_appears_once(store: Store) -> None:
    store.upsert_entries(A, [entry(1, date=2.0)], now=0.0)
    store.upsert_entries(B, [entry(1, date=1.0)], now=0.0)
    (item,) = store.select_items(limit=10)
    assert item.channel.url == A


def test_channels_sorted_by_code_point_like_venus(store: Store) -> None:
    assert [c.name for c in store.channels()] == ["Alpha", "beta"]


def test_errors_back_off_exponentially_and_success_resets(store: Store) -> None:
    hour = 3600.0
    assert store.record_error(A, "HTTP 404", now=0.0) == 1 * hour
    assert store.record_error(A, "HTTP 404", now=hour) == hour + 2 * hour
    assert store.record_error(A, "HTTP 404", now=3 * hour) == 3 * hour + 4 * hour
    assert store.backing_off(now=3 * hour) == {A}
    assert store.backing_off(now=7 * hour) == set()  # due again
    store.record_success(A, FeedMeta(), None, None, now=7 * hour, processed_with=1)
    assert store.record_error(A, "HTTP 500", now=8 * hour) == 9 * hour  # count restarted


def test_backing_off_allows_for_schedule_drift(store: Store) -> None:
    store.record_error(A, "HTTP 404", now=1000.0)  # retry at 1000 + 1h
    # the next hourly run starting a few seconds early still tries it
    assert store.backing_off(now=1000.0 + 3600 - 5) == set()
    assert store.backing_off(now=1000.0 + 1800) == {A}


def test_not_modified_resets_backoff(store: Store) -> None:
    store.record_error(A, "timed out after 20s", now=0.0)
    store.record_error(A, "timed out after 20s", now=3600.0)
    store.record_not_modified(A, None, None, now=4 * 3600.0)
    assert store.record_error(A, "HTTP 500", now=5 * 3600.0) == 6 * 3600.0


def test_open_adds_backoff_columns_to_an_existing_cache(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE feeds (url TEXT PRIMARY KEY, name TEXT NOT NULL, title TEXT, link TEXT, "
        "subtitle TEXT, feed_id TEXT, updated REAL, rights TEXT, language TEXT, "
        "author_name TEXT, author_email TEXT, etag TEXT, last_modified TEXT, "
        "last_error TEXT, last_fetched REAL)"
    )
    old.execute("INSERT INTO feeds (url, name, etag) VALUES (?, 'Alpha', '\"e\"')", (A,))
    old.commit()
    old.close()

    store = Store.open(path)
    assert store.validators(A) == ('"e"', None)  # existing data kept
    assert store.processed_with(A) is None  # cached before versions: unknown
    assert store.record_error(A, "HTTP 404", now=0.0) == 3600.0
    store.close()
    Store.open(path).close()  # opening again is a no-op


def test_a_post_whose_id_changed_replaces_its_stored_copy(store: Store) -> None:
    moved = "A post that moved"
    store.upsert_entries(A, [entry(1, title=moved), entry(2, title="Kept")], now=0.0)
    store.upsert_entries(B, [entry(3, title=moved)], now=0.0)
    listed = [entry(4, title=f" {moved} ")]  # id-1 is now id-4
    store.upsert_entries(A, listed, now=1.0)
    assert store.drop_replaced(A, listed) == 1
    # id-2 left the feed under another title: history, kept; B is another feed
    assert sorted(ids(store.select_items(limit=10))) == ["id-2", "id-3", "id-4"]


def test_posts_listed_together_are_distinct_even_with_one_title(store: Store) -> None:
    listed = [entry(1, title="Advent"), entry(2, title="Advent"), entry(3, title="")]
    store.upsert_entries(A, [*listed, entry(4, title="")], now=0.0)
    assert store.drop_replaced(A, listed) == 0  # untitled entries never match
    assert store.drop_replaced(A, listed) == 0  # and nothing changes run to run


def test_delete_entries_removes_only_that_feeds_entries(store: Store) -> None:
    store.upsert_entries(A, [entry(1), entry(2)], now=0.0)
    store.upsert_entries(B, [entry(1)], now=0.0)
    store.delete_entries(A, ["id-1"])
    assert sorted((i.channel.url, i.entry_id) for i in store.select_items(limit=10)) == [
        (A, "id-2"),
        (B, "id-1"),
    ]
