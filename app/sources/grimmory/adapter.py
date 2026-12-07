"""Grimmory data quirks, each turned into one rule here so the rest of BooKnook never sees them.

See docs/ARCHITECTURE-PLAN.md section 3.5 for the full list."""

from __future__ import annotations


# Function Name: merge_fragments
# Description: Grimmory splits one listening/reading stretch into many sessions that all carry the
#   stretch's start time. Merges each same-start, same-type group into one session: the
#   latest-ending row, with durations and progress deltas summed. Rows are never edited in storage,
#   so a stretch still in progress simply re-merges once its new fragments arrive.
# Parameters:
# - sessions (list[dict]): Grimmory-shaped sessions (id, bookType, startTime, endTime,
#   durationSeconds, endProgress, progressDelta).
# Returns: Merged sessions (list[dict]), in their original order of first appearance.
def merge_fragments(sessions: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for session in sessions:
        groups.setdefault((session.get("bookType"), session.get("startTime")), []).append(session)
    merged = []
    for group in groups.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        last = max(group, key=lambda s: s.get("endTime") or "")
        deltas = [s["progressDelta"] for s in group if s.get("progressDelta") is not None]
        merged.append(
            {
                **last,
                "durationSeconds": sum(s.get("durationSeconds") or 0 for s in group),
                "progressDelta": sum(deltas) if deltas else None,
            }
        )
    return merged


# Grimmory keeps one readStatus per Grimmory book; UNREAD/PAUSED/UNSET say nothing either way.
FINISHED_READ_STATUSES = {"READ"}
READING_READ_STATUSES = {"READING", "RE_READING", "PARTIALLY_READ"}
ABANDONED_READ_STATUSES = {"WONT_READ", "ABANDONED"}


# Function Name: target_status
# Description: The BooKnook status a Grimmory book's readStatus asks for.
# Parameters:
# - book (dict): Raw Grimmory book payload.
# Returns: "finished", "reading", "abandoned", or None when the status says nothing.
def target_status(book: dict) -> str | None:
    read_status = book.get("readStatus")
    if read_status in FINISHED_READ_STATUSES:
        return "finished"
    if read_status in READING_READ_STATUSES:
        return "reading"
    if read_status in ABANDONED_READ_STATUSES:
        return "abandoned"
    return None


# Function Name: finished_at
# Description: When a book became finished: Grimmory's dateFinished, else `seen_at` (the moment
#   sync first saw it READ). Applied once, on the move to finished, so reopening a finished book
#   later never shifts it.
# Parameters:
# - book (dict): Raw Grimmory book payload.
# - seen_at (str): ISO instant of this sync.
# Returns: ISO instant (str)
def finished_at(book: dict, seen_at: str) -> str:
    return book.get("dateFinished") or seen_at
