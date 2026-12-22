"""Orchestrator: crawl every portal, filter, dedupe, report, persist state.

Exit codes: 0 = run completed (even if individual portals failed),
2 = rules.yaml invalid. Use ``--dry-run`` to parse and log without opening
Issues or touching the state file, ``--validate-rules`` to only check the
rules file.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from datetime import UTC, datetime

from . import enrich, history
from . import projects as projects_mod
from . import rules as rules_mod
from . import state as state_mod
from .notify import TelegramNotifier
from .portals import all_portals
from .portals.base import PortalError
from .report import ProjectUpdate, Reporter, ReportItem, issue_title

LOG = logging.getLogger("crawler")

# Maps a substring of a rules.failing_filter() message to a short, stable
# category label, so the run summary can show *why* listings were dropped
# without needing --verbose. Order matters: first match wins.
_DROP_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("house or land", "not a flat (house/land)"),
    ("non-residential space", "not a flat (commercial)"),
    ("not confirmed to be in search.city", "not confirmed in city"),
    ("does not mention search.city", "locality mismatch"),
    ("banned district", "banned district"),
    ("district", "district not searched"),
    ("below min_area_m2", "area too small"),
    ("above max_area_m2", "area too large"),
    ("below min_price_eur", "price too low"),
    ("above max_price_eur", "price too high"),
    ("above max_price_per_m2", "price/m2 too high"),
    ("below min_rooms", "too few rooms"),
    ("above max_floor", "floor too high"),
    ("ground floor excluded", "ground floor excluded"),
    ("balcony required", "no balcony"),
    ("not in allowed_conditions", "condition not allowed"),
    ("banned street", "banned street"),
    ("banned keyword", "banned keyword"),
)


def _categorize_drop_reason(reason: str) -> str:
    for needle, label in _DROP_CATEGORIES:
        if needle in reason:
            return label
    return "other"


def collect_project_updates(rules: dict, state: state_mod.State) -> list[ProjectUpdate]:
    """Diff the YIM.BA development list against state. Never raises.

    Failures here are logged and swallowed: the development watch is a bonus
    feed and must never cost us the flat digest.
    """
    if not projects_mod.is_enabled(rules):
        return []
    try:
        found = projects_mod.YimbaProjects().fetch(rules)
    except PortalError as exc:
        LOG.warning("project watch failed: %s", exc)
        return []
    except Exception:
        LOG.exception("project watch crashed")
        return []
    LOG.info("project watch: %d projects on the list", len(found))

    # First ever run: adopt the whole backlog silently. Announcing 150 existing
    # developments as "new" would bury the one that actually appears next week.
    seeding = not state["projects"]
    wanted = projects_mod.watched_statuses(rules)
    updates: list[ProjectUpdate] = []
    for project in found:
        status, previous = state_mod.classify_project(state, project)
        state_mod.remember_project(state, project)
        if seeding or status == "seen":
            continue
        if wanted and project.status not in wanted:
            continue
        updates.append(
            ProjectUpdate(
                project=project,
                previous_status=previous if status == "status_change" else None,
            )
        )
    if seeding:
        LOG.info("project watch: seeded %d known projects, reporting from the next run",
                 len(found))
    return updates


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="reality-watch", description=__doc__)
    parser.add_argument("--rules", default=rules_mod.DEFAULT_RULES_PATH,
                        help="path to rules.yaml")
    parser.add_argument("--state", default=state_mod.DEFAULT_STATE_PATH,
                        help="path to state/seen.json")
    parser.add_argument("--history-dir", default=history.DEFAULT_HISTORY_DIR,
                        help="directory for the monthly history/YYYY-MM.md archive")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and log only - no Issues, no state changes")
    parser.add_argument("--validate-rules", action="store_true",
                        help="validate rules.yaml and exit")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return parser.parse_args(argv)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def run(args: argparse.Namespace) -> int:
    try:
        rules = rules_mod.load_rules(args.rules)
    except rules_mod.RulesError as exc:
        LOG.error("%s", exc)
        return 2
    if args.validate_rules:
        LOG.info("%s is valid", args.rules)
        return 0

    dry_run = args.dry_run or _env_flag("DRY_RUN")
    enricher = enrich.GeminiEnricher()
    # Enrich only on real runs (never on the push/dry-run smoke tests) so we
    # don't spend API calls on every commit.
    ai_enabled = enricher.enabled and not dry_run
    if ai_enabled:
        LOG.info("AI enrichment enabled (model %s)", enricher.model)
    state = state_mod.load_state(args.state)
    min_score = rules_mod.min_score_for_issue(rules)

    items: list[ReportItem] = []
    dropped = 0
    drop_reasons: Counter[str] = Counter()
    portals = all_portals()
    state_mod.forget_retired_portals(state, {portal.name for portal in portals})
    for portal in portals:
        try:
            listings = portal.fetch(rules)
            error = None
        except PortalError as exc:
            LOG.warning("portal %s failed: %s", portal.name, exc)
            listings, error = [], str(exc)
        except Exception as exc:
            LOG.exception("portal %s crashed", portal.name)
            listings, error = [], f"unexpected error: {exc}"
        # Phantom cards (no price, area or rooms) are parser drift, not matches:
        # they must not become Issues, and a portal producing only phantoms is
        # as broken as one producing nothing - count only usable listings.
        usable = [listing for listing in listings if listing.has_usable_data]
        if len(usable) < len(listings):
            LOG.warning("portal %s: %d of %d cards had no extractable price/area/rooms "
                        "(parser drift?)", portal.name, len(listings) - len(usable), len(listings))
        streak = state_mod.record_portal_run(state, portal.name, len(usable), error)
        LOG.info("portal %s: %d usable listings (zero-streak: %d)",
                 portal.name, len(usable), streak)

        for listing in usable:
            status, previous = state_mod.classify_listing(state, listing)
            previous_price = previous.get("price_eur") if previous else None
            # Enrich only new / price-changed listings (bounds API calls to the
            # few that will actually be reported), before filtering on the result.
            if status != "seen" and ai_enabled:
                listing = enricher.enrich(listing)
            state_mod.remember_listing(state, listing)
            if status == "seen":
                continue
            reason = rules_mod.failing_filter(listing, rules)
            if reason:
                dropped += 1
                drop_reasons[_categorize_drop_reason(reason)] += 1
                LOG.debug("dropped %s: %s", listing.id, reason)
                continue
            score, breakdown = rules_mod.score_listing(listing, rules)
            if score < min_score:
                dropped += 1
                drop_reasons["score below threshold"] += 1
                LOG.debug("dropped %s: score %d below min_score_for_issue %d",
                          listing.id, score, min_score)
                continue
            twin = state_mod.find_reported_twin(state, listing)
            if twin:
                dropped += 1
                drop_reasons["already reported from another ad"] += 1
                LOG.info("skipped %s: same flat already reported as %s", listing.id, twin)
                continue
            state_mod.mark_reported(state, listing)
            labels = rules_mod.labels_for_score(score, rules)
            price_change = None
            if status == "price_change" and previous_price and listing.price_eur:
                labels = [*labels, "price-drop"]
                price_change = (previous_price, listing.price_eur)
            items.append(
                ReportItem(
                    listing=listing, score=score, breakdown=breakdown,
                    labels=labels, price_change=price_change,
                )
            )

    items.sort(key=lambda item: item.score, reverse=True)
    project_updates = collect_project_updates(rules, state)
    canaries = state_mod.portals_needing_canary(state)

    if drop_reasons:
        LOG.info("drop reasons: %s",
                 ", ".join(f"{label}={count}" for label, count in drop_reasons.most_common()))

    mode = (rules.get("output") or {}).get("mode", "digest")

    if dry_run:
        LOG.info("DRY RUN [%s mode] - %d matches would be reported, %d dropped by filters",
                 mode, len(items), dropped)
        for item in items:
            LOG.info("  would report: %s | labels=%s", issue_title(item), item.labels)
        for update in project_updates:
            LOG.info("  would report project: %s (%s)",
                     update.project.name, update.project.status_label)
        for portal_name, streak in canaries:
            LOG.info("  would open scraper-broken issue for %s (streak %d)",
                     portal_name, streak)
        return 0

    today = datetime.now(UTC).date().isoformat()
    reporter = Reporter()
    created = (
        reporter.report_digest(items)
        if mode == "digest"
        else reporter.report_matches(items)
    )
    created += reporter.report_projects(project_updates, today)
    history_path = history.append_matches(items, args.history_dir)
    if history_path:
        LOG.info("logged %d matches to %s", len(items), history_path)
    notifier = TelegramNotifier()
    notifier.notify_digest(items, today)
    notifier.notify_projects(project_updates, today)
    notifier.notify_broken_portals(
        [(name, streak) for name, streak in canaries if state_mod.canary_alert_due(streak)],
        today,
    )
    for portal_name, streak in canaries:
        reporter.report_scraper_broken(portal_name, streak)

    pruned = state_mod.prune_state(state)
    state_mod.save_state(state, args.state)
    LOG.info("done: %d issues created, %d matches, %d project updates, %d dropped, "
             "%d stale entries pruned",
             created, len(items), len(project_updates), dropped, pruned)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
