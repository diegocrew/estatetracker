"""Dedupe, price-change detection, pruning, and portal-health tracking."""

from __future__ import annotations

import pathlib
from datetime import date

from crawler.models import Listing
from crawler.state import (
    canary_alert_due,
    classify_listing,
    content_fingerprint,
    empty_state,
    find_reported_twin,
    forget_retired_portals,
    load_state,
    mark_reported,
    portals_needing_canary,
    prune_state,
    record_portal_run,
    remember_listing,
    save_state,
)


def make_listing(listing_id: str = "test:1", price: int | None = 200000) -> Listing:
    return Listing(
        id=listing_id, portal="test", url=f"https://example.sk/{listing_id}",
        title="3 izbový byt", price_eur=price,
    )


def make_repostable(listing_id: str, price: int | None = 370000) -> Listing:
    """A listing with enough signal (price + area + rooms) to fingerprint."""
    return Listing(
        id=listing_id, portal="bazos", url=f"https://reality.bazos.sk/inzerat/{listing_id}",
        title="4 izbovy byt Bratislava Nove Mesto ulica Nova Roznavska",
        price_eur=price, area_m2=95.0, rooms="4+",
    )


class TestDedupe:
    def test_unseen_is_new(self) -> None:
        assert classify_listing(empty_state(), make_listing())[0] == "new"

    def test_remembered_is_seen(self) -> None:
        state = empty_state()
        listing = make_listing()
        remember_listing(state, listing, today=date(2026, 7, 5))
        assert classify_listing(state, listing)[0] == "seen"
        assert listing.first_seen == "2026-07-05"

    def test_first_seen_is_stable(self) -> None:
        state = empty_state()
        remember_listing(state, make_listing(), today=date(2026, 7, 1))
        listing = make_listing()
        remember_listing(state, listing, today=date(2026, 7, 5))
        assert listing.first_seen == "2026-07-01"
        assert state["listings"]["test:1"]["last_seen"] == "2026-07-05"

    def test_small_price_move_is_seen(self) -> None:
        state = empty_state()
        remember_listing(state, make_listing(price=200000))
        assert classify_listing(state, make_listing(price=203000))[0] == "seen"  # +1.5%

    def test_big_price_move_is_price_change(self) -> None:
        state = empty_state()
        remember_listing(state, make_listing(price=200000))
        status, previous = classify_listing(state, make_listing(price=180000))  # -10%
        assert status == "price_change"
        assert previous is not None and previous["price_eur"] == 200000

    def test_price_change_needs_both_prices(self) -> None:
        state = empty_state()
        remember_listing(state, make_listing(price=None))
        assert classify_listing(state, make_listing(price=180000))[0] == "seen"


class TestContentFingerprintFallback:
    """Some bazos ads get auto-reposted every ~30 min under a brand-new numeric
    ID with identical content, which defeats plain ID-based dedupe."""

    def test_fingerprint_requires_area(self) -> None:
        assert content_fingerprint(make_listing()) is None  # no area_m2
        assert content_fingerprint(make_repostable("1")) is not None

    def test_fingerprint_ignores_price(self) -> None:
        """Price must not be part of identity, or a repost with a changed price
        would look like an unrelated new listing instead of a price change."""
        assert content_fingerprint(make_repostable("1", price=370000)) == content_fingerprint(
            make_repostable("2", price=300000)
        )

    def test_repost_with_new_id_is_recognized_as_seen(self) -> None:
        state = empty_state()
        remember_listing(state, make_repostable("bazos:193414689"), today=date(2026, 7, 7))
        repost = make_repostable("bazos:193415124")  # same content, fresh id
        status, previous = classify_listing(state, repost)
        assert status == "seen"
        assert previous is not None and previous["id"] == "bazos:193414689"

    def test_repost_with_new_id_and_changed_price_is_price_change(self) -> None:
        state = empty_state()
        remember_listing(state, make_repostable("bazos:193414689", price=370000))
        repost = make_repostable("bazos:193415124", price=300000)  # -19%, new id
        assert classify_listing(state, repost)[0] == "price_change"

    def test_different_flat_same_price_area_rooms_is_not_falsely_merged(self) -> None:
        """Different title -> different fingerprint, even with identical numbers."""
        state = empty_state()
        remember_listing(state, make_repostable("bazos:1"))
        other = make_repostable("bazos:2")
        other.title = "Celkom iny byt na inej ulici"
        assert classify_listing(state, other)[0] == "new"

    def test_remember_preserves_first_seen_across_reposts(self) -> None:
        state = empty_state()
        remember_listing(state, make_repostable("bazos:193414689"), today=date(2026, 7, 1))
        repost = make_repostable("bazos:193415124")
        remember_listing(state, repost, today=date(2026, 7, 7))
        assert repost.first_seen == "2026-07-01"

    def test_sparse_listing_falls_back_to_id_only_dedupe(self) -> None:
        """No area_m2 -> no fingerprint -> behaves exactly as before this feature."""
        state = empty_state()
        remember_listing(state, make_listing("test:1"))
        assert classify_listing(state, make_listing("test:2"))[0] == "new"


class TestPrune:
    def test_prunes_stale_keeps_fresh(self) -> None:
        state = empty_state()
        remember_listing(state, make_listing("test:old"), today=date(2026, 1, 1))
        remember_listing(state, make_listing("test:fresh"), today=date(2026, 7, 1))
        removed = prune_state(state, today=date(2026, 7, 5))  # cutoff = 2026-03-07
        assert removed == 1
        assert set(state["listings"]) == {"test:fresh"}

    def test_prunes_stale_content_fingerprints_too(self) -> None:
        state = empty_state()
        remember_listing(state, make_repostable("bazos:old"), today=date(2026, 1, 1))
        fresh = make_repostable("bazos:2")
        fresh.title = "Celkom iny byt na inej ulici"  # different fp than "old"
        remember_listing(state, fresh, today=date(2026, 7, 1))
        prune_state(state, today=date(2026, 7, 5))  # cutoff = 2026-03-07
        assert content_fingerprint(make_repostable("bazos:old")) not in state["content_seen"]
        assert content_fingerprint(fresh) in state["content_seen"]


class TestPortalHealth:
    def test_streak_counts_and_resets(self) -> None:
        state = empty_state()
        assert record_portal_run(state, "bazos", 0) == 1
        assert record_portal_run(state, "bazos", 0, error="HTTP 503") == 2
        assert record_portal_run(state, "bazos", 12) == 0

    def test_error_with_listings_still_counts_as_failure(self) -> None:
        state = empty_state()
        assert record_portal_run(state, "bazos", 5, error="anti-bot") == 1

    def test_canary_after_three_zero_runs(self) -> None:
        state = empty_state()
        for _ in range(3):
            record_portal_run(state, "bazos", 0)
        record_portal_run(state, "reality", 7)
        assert portals_needing_canary(state) == [("bazos", 3)]


class TestPersistence:
    def test_roundtrip(self, tmp_path: pathlib.Path) -> None:
        path = str(tmp_path / "state" / "seen.json")
        state = empty_state()
        remember_listing(state, make_listing(), today=date(2026, 7, 5))
        record_portal_run(state, "bazos", 3)
        save_state(state, path)
        loaded = load_state(path)
        assert loaded["listings"]["test:1"]["first_seen"] == "2026-07-05"
        assert loaded["portal_health"]["bazos"]["zero_streak"] == 0

    def test_missing_file_is_empty_state(self, tmp_path: pathlib.Path) -> None:
        assert load_state(str(tmp_path / "nope.json")) == empty_state()

    def test_legacy_flat_layout(self, tmp_path: pathlib.Path) -> None:
        path = tmp_path / "seen.json"
        path.write_text('{"x:1": {"first_seen": "2026-01-01", "url": "u", "hash": "h"}}')
        loaded = load_state(str(path))
        assert "x:1" in loaded["listings"]
        assert loaded["portal_health"] == {}


def test_canary_alert_fires_at_threshold_then_weekly() -> None:
    assert [n for n in range(40) if canary_alert_due(n)] == [3, 17, 31]


def test_retired_portal_health_is_forgotten() -> None:
    state = empty_state()
    for _ in range(3):
        record_portal_run(state, "retired", 0)
        record_portal_run(state, "bazos", 5)
    forget_retired_portals(state, {"bazos"})
    assert set(state["portal_health"]) == {"bazos"}
    assert portals_needing_canary(state) == []


class TestCrossPortalTwins:
    REALITY = "https://www.reality.sk/byty/zlava-krasny-4i-byt-budatinska-ul-87-m2/JuLPpi2RcJy/"
    NEHN = "https://www.nehnutelnosti.sk/detail/JuLPpi2RcJy/iny-nazov-inzeratu"
    TOPREALITY = "https://www.topreality.sk/zlava-krasny-4i-byt-budatinska-ul-87-m2-r9401734.html"

    @staticmethod
    def ad(url: str, price: int | None = 346990) -> Listing:
        portal = url.split(".")[1]
        return Listing(id=f"{portal}:{url}", portal=portal, url=url, title="t", price_eur=price)

    def reported(self, url: str, price: int | None = 346990):
        state = empty_state()
        listing = self.ad(url, price)
        remember_listing(state, listing)
        mark_reported(state, listing)
        return state

    def test_shared_code_matches_despite_other_title(self) -> None:
        assert find_reported_twin(self.reported(self.REALITY), self.ad(self.NEHN))
        assert find_reported_twin(self.reported(self.REALITY), self.ad(self.NEHN, None))

    def test_same_title_and_price_matches(self) -> None:
        assert find_reported_twin(self.reported(self.REALITY), self.ad(self.TOPREALITY))

    def test_same_title_without_price_does_not_match(self) -> None:
        state = self.reported(self.REALITY)
        assert find_reported_twin(state, self.ad(self.TOPREALITY, None)) is None

    def test_changed_price_is_reported_again(self) -> None:
        state = self.reported(self.REALITY)
        assert find_reported_twin(state, self.ad(self.NEHN, 320000)) is None

    def test_twin_that_was_only_seen_does_not_hide_the_flat(self) -> None:
        state = empty_state()
        remember_listing(state, self.ad(self.REALITY))
        assert find_reported_twin(state, self.ad(self.NEHN)) is None

    def test_listing_is_not_its_own_twin(self) -> None:
        assert find_reported_twin(self.reported(self.REALITY), self.ad(self.REALITY)) is None

    def test_reported_mark_survives_later_runs(self) -> None:
        state = self.reported(self.REALITY)
        remember_listing(state, self.ad(self.REALITY, 320000))
        entry = next(iter(state["listings"].values()))
        assert (entry["price_eur"], entry["reported_price"]) == (320000, 346990)

    def test_different_flats_with_same_title_opening_are_kept_apart(self) -> None:
        base = "krasny-zrekonstruovany-a-zariadeny-4i-byt-v-petrzalke-"
        state = self.reported(f"https://www.topreality.sk/{base}budatinska-r9401734.html")
        other = self.ad(f"https://www.nehnutelnosti.sk/detail/JuxGwrVISC9/{base}svabinskeho")
        assert find_reported_twin(state, other) is None

    def test_truncated_bazos_title_matches(self) -> None:
        title = "exkluzivne-na-predaj-priestranny-4-izbovy-byt-s-loggiou-ruzinov"
        state = self.reported(f"https://www.topreality.sk/{title}-r9401734.html")
        bazos = self.ad(f"https://reality.bazos.sk/inzerat/198/{title[:55]}.php")
        assert find_reported_twin(state, bazos)
