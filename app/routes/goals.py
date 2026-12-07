"""The Goals page: a year's goal by month, and a year in review once the year is over."""

import sqlite3
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends

from app import library_check, schemas, stat_tiles
from app.deps import client_today, get_db, require_user
from app.domain import goals as goals_domain
from app.models import User, get_goal
from app.routes.common import finished_entries, ledger_days, stat_years, to_goal_out, to_tile_out

router = APIRouter()

REVIEW_LABELS = [
    "Books finished",
    "Total pages read",
    "Days read",
    "Best streak",
    "Busiest month",
    "Longest book",
    "Fastest finish",
    "Avg rating",
]


def _review(db_connection, user: User, year: int, finished: list, rows) -> list[schemas.StatTileOut]:
    tiles = stat_tiles.build_collection_tiles(finished)
    tiles += stat_tiles.ledger_period_tiles(ledger_days(db_connection, user), date(year, 1, 1), date(year, 12, 31))
    busiest = goals_domain.busiest_month(rows)
    if busiest:
        tiles.append({"label": "Busiest month", "value": busiest.label, "sub": f"{round(busiest.pages):,} pages"})
    by_label = {t["label"]: t for t in tiles}
    if not finished and "Total pages read" not in by_label:
        return []  # nothing read that year
    return [to_tile_out(by_label[label]) for label in REVIEW_LABELS if label in by_label]


@router.get("/api/goals", response_model=schemas.GoalPageOut)
def api_goals(
    today: date = Depends(client_today),
    year: Optional[int] = None,
    user: User = Depends(require_user),
    db_connection: sqlite3.Connection = Depends(get_db),
):
    year = year or today.year
    goal = get_goal(db_connection, user.id, year)
    all_finished = finished_entries(db_connection, user)
    finished = [entry for entry, day in all_finished if day.year == year]
    rows = goals_domain.months(
        year,
        [(entry.id, day) for entry, day in all_finished],
        ledger_days(db_connection, user),
        goal.target_count if goal else None,
        today,
    )
    by_id = {entry.id: entry for entry in finished}
    return schemas.GoalPageOut(
        year=year,
        years=stat_years(db_connection, user, all_finished, today, year),
        is_current=year == today.year,
        goal=to_goal_out(goal),
        finished_count=len(finished),
        months=[
            schemas.GoalMonthOut(
                month=row.month,
                label=row.label,
                books=[
                    schemas.GoalBookOut(
                        entry_id=entry_id,
                        title=by_id[entry_id].book.title,
                        cover_url=by_id[entry_id].book.cover_url,
                    )
                    for entry_id in row.entry_ids
                ],
                pages=round(row.pages),
                estimated=row.estimated,
                cumulative_books=row.cumulative_books,
                target_cumulative=row.target_cumulative,
                future=row.future,
            )
            for row in rows
        ],
        review=_review(db_connection, user, year, finished, rows) if year < today.year else [],
    )
