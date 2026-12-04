from typing import Literal, NotRequired, TypedDict

MergedRows = Literal[5, 10, 20, "all"]


class DayLogPrefs(TypedDict):
    preset: Literal["highlights", "everything", "manual"]
    items: dict[str, bool]
    projects: dict[str, bool]


class Prefs(TypedDict):
    day_log: DayLogPrefs | None
    merged_rows: NotRequired[MergedRows | None]
    updated_ms: int | None
    error: NotRequired[str]
