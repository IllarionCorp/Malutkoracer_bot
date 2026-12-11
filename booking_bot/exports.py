from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .storage import Availability, Booking, SpectatorBooking


def _cell(value: str) -> str:
    return escape(" ".join(value.split()).replace("\\", "\\\\").replace("|", "\\|"))


def roster_markdown(window: Availability, participants: list[Booking], spectators: list[SpectatorBooking],
                    timezone: ZoneInfo) -> str:
    def local(timestamp: int) -> str:
        return datetime.fromtimestamp(timestamp, timezone).strftime("%d.%m.%Y %H:%M")

    lines = [
        "# Участники и зрители",
        "",
        f"Окно #{window.id}: {local(window.starts_at)} — {local(window.ends_at)}.",
        "",
        f"Часовой пояс: {timezone.key}.",
        "",
        "## Участники",
        "",
        "| Госномер | Забронированное время |",
        "| --- | --- |",
    ]
    for booking in participants:
        lines.append(f"| {_cell(booking.car_plate)} | "
                     f"{local(booking.starts_at)} — {local(booking.ends_at)} ({booking.hours} ч) |")
    if not participants:
        lines.extend(["", "Нет подтверждённых броней."])
    lines.extend(["", "## Зрители", "", "| Госномер |", "| --- |"])
    lines.extend(f"| {_cell(booking.car_plate)} |" for booking in spectators)
    if not spectators:
        lines.extend(["", "Нет записей зрителей."])
    return "\n".join(lines) + "\n"
