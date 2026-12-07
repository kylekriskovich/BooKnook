import datetime as dt

from app.domain import insights
from app.domain.ledger import LedgerDay

D = dt.date
TODAY = D(2026, 12, 9)  # a Wednesday


def day(d, pages, seconds=600, estimated=False, **by_source):
    return LedgerDay(d, pages, seconds, estimated, by_source={k: list(v) for k, v in by_source.items()})


def test_periods_end_today_and_week_starts_monday():
    week, month, year, all_time = insights.periods(TODAY, D(2025, 3, 1))
    assert (week.start, month.start, year.start, all_time.start) == (D(2026, 12, 7), D(2026, 12, 1), D(2026, 1, 1), D(2025, 3, 1))
    assert {p.end for p in (week, month, year, all_time)} == {TODAY}


def test_fill_periods_totals_pages_days_books_and_usual_pace():
    days = [day(D(2026, 12, 8), 40), day(D(2026, 12, 9), 20), day(D(2026, 11, 30), 100)]
    found = insights.periods(TODAY, D(2026, 11, 30))
    insights.fill_periods(found, days, [D(2026, 12, 8), D(2026, 6, 1)], pages_per_day=10.0)
    week, month, year, all_time = found
    assert (week.pages, week.days_read, week.books_finished, week.usual_pages) == (60, 2, 1, 30.0)
    assert (all_time.pages, all_time.books_finished, all_time.usual_pages) == (160, 2, None)


def test_current_streak_counts_back_from_yesterday_when_today_is_empty():
    days = [day(D(2026, 12, 6), 5), day(D(2026, 12, 7), 5), day(D(2026, 12, 8), 5)]
    assert insights.current_streak(days, TODAY) == 3
    assert insights.current_streak(days, D(2026, 12, 11)) == 0


def test_format_mix_and_monthly_split_pages_by_edition():
    days = [day(D(2026, 1, 5), 30, ebook=(10, 300), audiobook=(20, 1800)), day(D(2026, 2, 1), 5, physical=(5, 600))]
    assert insights.format_mix(days, D(2026, 1, 1), D(2026, 12, 31)) == {
        "ebook": [10, 300], "audiobook": [20, 1800], "physical": [5, 600]}
    jan, feb = insights.monthly(days, 2026, D(2026, 2, 28))
    assert (jan["ebook"], jan["audiobook"], jan["pages"], feb["physical"]) == (10, 20, 30, 5)
    assert round(jan["pages_per_day"], 2) == round(30 / 31, 2)


def test_weekday_and_time_of_day():
    assert insights.by_weekday([day(D(2026, 12, 7), 12)], D(2026, 12, 1), TODAY)[0] == 12  # Monday
    sessions = [(dt.datetime(2026, 1, 1, 7), 60), (dt.datetime(2026, 1, 1, 23), 120), (dt.datetime(2026, 1, 1, 2), 30)]
    assert insights.by_time_of_day(sessions) == {"Morning": 60, "Afternoon": 0, "Evening": 0, "Night": 150}
