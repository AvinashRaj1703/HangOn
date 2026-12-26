import json
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def get_stations_path() -> str:
    custom = (os.environ.get("SAJAG_STATIONS_PATH") or "").strip()
    return os.path.abspath(custom) if custom else os.path.join(BASE_DIR, "stations.json")


def _normalize_station(raw: Dict[str, Any]) -> Dict[str, Any]:
    stn = dict(raw)
    stn["id"] = str(stn.get("id") or "").strip()
    stn["name"] = str(stn.get("name") or "").strip()
    stn["short_name"] = str(stn.get("short_name") or stn["name"] or stn["id"]).strip()
    stn["lat"] = float(stn["lat"])
    stn["lng"] = float(stn["lng"])
    stn["phone"] = str(stn.get("phone") or "").strip()
    duty = str(stn.get("duty_mobile") or stn.get("mobile") or "").strip()
    stn["duty_mobile"] = duty
    stn["mobile"] = duty
    stn["active"] = bool(stn.get("active", True))
    stn["verified_with_sp"] = bool(stn.get("verified_with_sp", False))
    stn["polygon"] = stn.get("polygon") or []
    return stn


def load_stations(path: Optional[str] = None, update_global: bool = True) -> List[Dict[str, Any]]:
    target_path = path or get_stations_path()
    with open(target_path, "r", encoding="utf-8") as f:
        raw_list = json.load(f)
    if not isinstance(raw_list, list) or not raw_list:
        raise ValueError(f"Stations config {target_path} must be a non-empty JSON list.")
    stations = [_normalize_station(item) for item in raw_list]
    if update_global:
        DISTRICT_STATIONS[:] = stations
    return stations


DISTRICT_STATIONS: List[Dict[str, Any]] = []
load_stations(update_global=True)


def get_active_stations(stations: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    source = stations if stations is not None else DISTRICT_STATIONS
    return [s for s in source if s.get("active", True)]


def _normalize_phone_digits(raw: str) -> str:
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits


def validate_stations_config(stations: Optional[List[Dict[str, Any]]] = None, log_warnings: bool = True) -> List[str]:
    source = stations if stations is not None else DISTRICT_STATIONS
    warnings: List[str] = []

    seen_ids: Dict[str, str] = {}
    phone_map: Dict[str, List[str]] = {}
    mobile_map: Dict[str, List[str]] = {}
    unverified_count = 0

    for idx, stn in enumerate(source):
        sid = str(stn.get("id") or f"ROW-{idx}").strip()
        if sid in seen_ids:
            warnings.append(f"Duplicate station id '{sid}'.")
        seen_ids[sid] = stn.get("name", sid)

        if stn.get("lat") is None or stn.get("lng") is None:
            warnings.append(f"Station '{sid}' is missing lat/lng coordinates.")

        p_digits = _normalize_phone_digits(stn.get("phone", ""))
        if p_digits:
            phone_map.setdefault(p_digits, []).append(sid)

        m_digits = _normalize_phone_digits(stn.get("duty_mobile") or stn.get("mobile") or "")
        if m_digits:
            mobile_map.setdefault(m_digits, []).append(sid)

        if not stn.get("verified_with_sp", False):
            unverified_count += 1

    for num, sids in phone_map.items():
        if len(sids) > 1:
            warnings.append(
                f"Duplicate landline phone number '{num}' shared by stations: {', '.join(sids)}."
            )
    for num, sids in mobile_map.items():
        if len(sids) > 1:
            warnings.append(
                f"Duplicate duty_mobile number '{num}' shared by stations: {', '.join(sids)}."
            )

    if unverified_count > 0:
        warnings.append(
            f"{unverified_count} station(s) have unverified numbers/coordinates (verified_with_sp=false). "
            "Verify all numbers/coordinates with the District SP office before go-live; do not present them as official."
        )

    if log_warnings:
        for w in warnings:
            print(f"[STATION CONFIG WARNING] {w}")
    return warnings


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    try:
        radius_km = 6371.0
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return round(radius_km * c, 2)
    except Exception:
        return 1.0


def point_in_polygon(lat: float, lng: float, polygon: List[List[float]]) -> bool:
    """Ray-casting point-in-polygon check where polygon is [[lat, lng], ...]."""
    if not polygon or len(polygon) < 3:
        return False
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        yi, xi = float(polygon[i][0]), float(polygon[i][1])
        yj, xj = float(polygon[j][0]), float(polygon[j][1])
        intersects = ((yi > lat) != (yj > lat)) and (
            lng < (xj - xi) * (lat - yi) / ((yj - yi) if (yj - yi) != 0 else 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def route_station_for_gps(
    lat: Optional[float],
    lng: Optional[float],
    fallback_stn: Optional[Dict[str, Any]] = None,
    stations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Optional[Dict[str, Any]], float, str]:
    """
    Routes GPS coordinates to the responsible active station:
    1) Point-in-polygon match across active stations with defined jurisdiction polygons
    2) Nearest distance (Haversine km) fallback across active stations
    """
    active = get_active_stations(stations)
    if not active:
        return fallback_stn, 0.0, "no_active_stations"

    if lat is None or lng is None:
        return fallback_stn, 0.0, "missing_gps"

    poly_matches: List[Tuple[float, Dict[str, Any]]] = []
    for stn in active:
        poly = stn.get("polygon") or []
        if poly and point_in_polygon(float(lat), float(lng), poly):
            dist = haversine_km(float(lat), float(lng), stn["lat"], stn["lng"])
            poly_matches.append((dist, stn))

    if poly_matches:
        poly_matches.sort(key=lambda item: item[0])
        return poly_matches[0][1], poly_matches[0][0], "polygon"

    nearest_stn = None
    min_dist = float("inf")
    for stn in active:
        dist = haversine_km(float(lat), float(lng), stn["lat"], stn["lng"])
        if dist < min_dist:
            min_dist = dist
            nearest_stn = stn

    if nearest_stn is None:
        return (fallback_stn or active[0]), 1.0, "fallback"
    return nearest_stn, min_dist, "nearest_distance"


def resolve_station(
    station_ref: Optional[str] = None,
    stations: Optional[List[Dict[str, Any]]] = None,
    active_only: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolves a Kaimur Police Station by ID, full name, or short name."""
    source = get_active_stations(stations) if active_only else (stations if stations is not None else DISTRICT_STATIONS)
    if station_ref:
        ref_clean = station_ref.strip().lower()
        for stn in source:
            if (
                stn["id"].lower() == ref_clean
                or stn["name"].lower() == ref_clean
                or stn["short_name"].lower() == ref_clean
                or stn["short_name"].lower() in ref_clean
            ):
                return stn
    return None


def serialize_stations_for_client(stations: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Returns station directory with explicit verification status so unverified numbers are never marked official."""
    source = get_active_stations(stations)
    out = []
    for stn in source:
        verified = bool(stn.get("verified_with_sp", False))
        item = {
            "id": stn["id"],
            "name": stn["name"],
            "short_name": stn["short_name"],
            "jurisdiction": stn.get("jurisdiction", ""),
            "lat": stn["lat"],
            "lng": stn["lng"],
            "pcr_unit": stn.get("pcr_unit", ""),
            "incharge": stn.get("incharge", ""),
            "active": stn.get("active", True),
            "verified_with_sp": verified,
            "number_status": "VERIFIED" if verified else "UNVERIFIED - pending SP office verification",
        }
        if verified:
            item["phone"] = stn.get("phone", "")
            item["duty_mobile"] = stn.get("duty_mobile", "")
        out.append(item)
    return out
