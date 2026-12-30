"""Study-room directory and runtime room/seat lookup helpers.

Contains only campus/room display names and runtime lookup against upstream
``/free/filters``, ``/room/stats2``, and ``/room/layoutByDate`` responses.
"""

from __future__ import annotations

from typing import Any

from .client import BookingError, SeatApiClient

STUDY_ROOMS: dict[str, tuple[str, ...]] = {
    "崇山校区图书馆": (
        "三楼智慧研修空间",
        "四楼南自习室",
        "四楼北自习室",
        "三楼理科书库",
        "二楼书库北",
        "二楼书库南",
        "二楼背诵长廊",
        "四楼自习室406",
    ),
    "蒲河校区图书馆": (
        "智慧空间",
        "4楼阅览室",
        "5楼阅览室",
        "6楼阅览室",
        "三楼走廊",
        "四楼走廊",
        "五楼走廊",
        "六楼走廊",
        "704",
        "706",
        "707",
        "708",
        "七楼走廊",
    ),
}


def list_catalog() -> list[dict[str, Any]]:
    """Return campus-grouped study room names for UI selection."""
    return [
        {"name": campus, "rooms": list(rooms)}
        for campus, rooms in STUDY_ROOMS.items()
    ]


def normalize_seat_no(raw: str | int) -> str:
    """Strip leading zeros from pure ASCII digits while keeping lettered seat labels."""
    text = str(raw if raw is not None else "").strip()
    if text.isascii() and text.isdigit():
        return text.lstrip("0") or "0"
    return text


def _campus_matches(candidate: str, target: str, *, exact: bool) -> bool:
    if not target:
        return True
    if not candidate:
        return False
    return candidate == target if exact else (target in candidate or candidate in target)


def _match_room_entry(
    rooms: list[dict[str, Any]],
    campus: str,
    room_name: str,
) -> dict[str, Any] | None:
    passes = (
        (True, True),
        (False, True),
        (True, False),
        (False, False),
    )
    for exact_campus, exact_room in passes:
        for item in rooms:
            if not _campus_matches(item["campus"], campus, exact=exact_campus):
                continue
            rname = item["name"]
            if (rname == room_name) if exact_room else (room_name in rname):
                return item
    return None


def _parse_filters(raw: dict[str, Any]) -> tuple[dict[str, int], list[dict[str, Any]]]:
    buildings: dict[str, int] = {}
    id_to_campus: dict[int, str] = {}
    for row in raw.get("buildings") or []:
        if isinstance(row, list) and len(row) >= 2:
            try:
                bid = int(row[0])
            except (TypeError, ValueError):
                continue
            cname = str(row[1]).strip()
            buildings[cname] = bid
            id_to_campus[bid] = cname
        elif isinstance(row, dict) and row.get("id") is not None:
            try:
                bid = int(row["id"])
            except (TypeError, ValueError):
                continue
            cname = str(row.get("name") or "").strip()
            buildings[cname] = bid
            id_to_campus[bid] = cname

    rooms: list[dict[str, Any]] = []
    for row in raw.get("rooms") or []:
        if isinstance(row, list) and len(row) >= 3:
            try:
                rid = int(row[0])
                bid = int(row[2])
            except (TypeError, ValueError):
                continue
            rooms.append(
                {
                    "room_id": rid,
                    "name": str(row[1]).strip(),
                    "building_id": bid,
                    "campus": id_to_campus.get(bid, ""),
                }
            )
    return buildings, rooms


def resolve_room_id(
    client: SeatApiClient,
    campus: str,
    room_name: str,
    date: str,
) -> int:
    """Resolve ``(campus, room_name)`` to an upstream integer ``room_id``."""
    target_room = str(room_name or "").strip()
    target_campus = str(campus or "").strip()
    if not target_room:
        raise BookingError("请选择或填写自习室名称", 400)

    filters = client.list_filters()
    buildings, rooms = _parse_filters(filters)
    hit = _match_room_entry(rooms, target_campus, target_room)
    if hit is not None:
        return int(hit["room_id"])

    candidate_bids = [
        bid
        for cname, bid in buildings.items()
        if _campus_matches(cname, target_campus, exact=False)
    ]
    for bid in candidate_bids:
        rows = client.list_rooms(bid, date)
        for exact in (True, False):
            for row in rows:
                rname = str(row.get("room") or row.get("name") or row.get("roomName") or "").strip()
                rid = row.get("roomId") if row.get("roomId") is not None else row.get("id")
                if rid is None:
                    continue
                if (rname == target_room) if exact else (target_room in rname):
                    return int(rid)

    raise BookingError(f"未找到自习室：{target_campus + ' ' if target_campus else ''}{target_room}", 404)


def resolve_seat_id(
    client: SeatApiClient,
    campus: str,
    room_name: str,
    seat_no: str | int,
    date: str,
) -> int:
    """Resolve ``(campus, room_name, seat_no)`` to an upstream integer ``seat_id``."""
    target_seat = normalize_seat_no(seat_no)
    if not target_seat:
        raise BookingError("请填写座位号", 400)
    room_id = resolve_room_id(client, campus, room_name, date)
    layout_data = client.get_room_layout(room_id, date)
    layout = layout_data.get("layout") if isinstance(layout_data, dict) else None
    if not isinstance(layout, dict):
        raise BookingError(f"未读取到自习室「{room_name}」的座位布局", 502)
    for cell in layout.values():
        if not isinstance(cell, dict) or cell.get("type") != "seat":
            continue
        if cell.get("id") is None:
            continue
        if normalize_seat_no(cell.get("name") or "") == target_seat:
            return int(cell["id"])
    raise BookingError(f"在「{room_name}」中未找到座位号 {str(seat_no).strip()}", 404)
