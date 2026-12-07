from datetime import date

from app.domain.goals import busiest_month, months
from app.domain.ledger import LedgerDay

TODAY = date(2026, 3, 15)


def test_months_count_books_and_pages_against_the_goals_share():
    rows = months(
        2026,
        [(1, date(2026, 1, 20)), (2, date(2026, 3, 2)), (3, date(2025, 12, 31))],
        [LedgerDay(date(2026, 1, 5), 100, 0), LedgerDay(date(2026, 3, 1), 40, 0, estimated=True)],
        24,
        TODAY,
    )
    jan, feb, mar, apr = rows[:4]
    assert (jan.entry_ids, jan.pages, jan.cumulative_books, jan.target_cumulative) == ([1], 100, 1, 2)
    assert (feb.entry_ids, feb.cumulative_books, feb.target_cumulative) == ([], 1, 4)
    assert (mar.entry_ids, mar.pages, mar.estimated, mar.cumulative_books) == ([2], 40, True, 2)
    assert (mar.future, apr.future) == (False, True)
    assert rows[11].target_cumulative == 24


def test_months_without_a_goal_have_no_target():
    rows = months(2026, [], [], None, TODAY)
    assert len(rows) == 12 and all(r.target_cumulative is None for r in rows)


def test_busiest_month_is_the_one_with_most_pages():
    rows = months(2026, [], [LedgerDay(date(2026, 2, 1), 10, 0), LedgerDay(date(2026, 5, 1), 30, 0)], None, TODAY)
    assert busiest_month(rows).label == "May"
    assert busiest_month(months(2026, [], [], None, TODAY)) is None
