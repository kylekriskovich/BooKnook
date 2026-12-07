from datetime import date, timedelta

from app.domain.pace import pace

TODAY = date(2026, 12, 7)


def test_last_30_days_divides_by_every_calendar_day():
    days = [(TODAY, 300.0), (TODAY - timedelta(days=40), 999.0)]
    assert pace(days, "last_30", TODAY).pages_per_day == 10.0


def test_last_90_days():
    assert pace([(TODAY - timedelta(days=89), 900.0)], "last_90", TODAY).pages_per_day == 10.0


def test_yearly_average_counts_days_elapsed_this_year():
    result = pace([(date(2026, 1, 1), 341.0)], "year_average", TODAY)
    assert result.pages_per_day == 1.0  # 341 days from 1 Jan to 7 Dec


def test_this_time_last_year_is_the_90_days_from_today_a_year_ago():
    days = [(date(2025, 12, 7), 450.0), (date(2026, 3, 6), 450.0), (date(2026, 3, 7), 999.0)]
    assert pace(days, "last_year", TODAY).pages_per_day == 10.0


def test_an_empty_window_falls_back_and_says_which_was_used():
    result = pace([(TODAY - timedelta(days=60), 900.0)], "last_30", TODAY)
    assert (result.window, result.pages_per_day) == ("last_90", 10.0)
    assert result.label == "last 90 days"


def test_no_reading_at_all_gives_no_pace():
    assert pace([], "last_90", TODAY) is None
