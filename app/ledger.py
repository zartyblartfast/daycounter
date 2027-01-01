"""One London-local cutoff for the dashboard, statements and APIs."""
from datetime import date, timedelta

from app import tax_year
from app.profiles import compute_risk_status
from app.uk_midnights import compute_uk_midnights_for_tax_year, detect_overlaps


def location(country):
    name = " ".join(country.casefold().replace(".", "").split())
    if name in {"uk", "gb", "gbr", "united kingdom", "great britain", "england",
                "wales", "scotland", "northern ireland"}:
        return "uk"
    if name in {"iom", "im", "imn", "isle of man"}:
        return "isle_of_man"
    return "other"


def mismatched(country, is_uk):
    kind = location(country)
    return (kind == "uk" and not is_uk) or (kind == "isle_of_man" and is_uk)


def coverage(past):
    counts = dict(uk=0, isle_of_man=0, other=0, unassigned=0)
    gaps = []
    for day, entry in past.items():
        if entry["status"] == "unknown":
            counts["unassigned"] += 1
            if not gaps or gaps[-1]["until"] != day:
                gaps.append(dict(start=day, nights=0))
            gaps[-1].update(end=day, until=day + timedelta(days=1))
            gaps[-1]["nights"] += 1
        elif entry["status"] == "uk":
            counts["uk"] += 1
        elif location(entry["destination"]) == "isle_of_man":
            counts["isle_of_man"] += 1
        else:
            counts["other"] += 1
    return counts, gaps


def year_ledger(year, travels, *, config, today=None):
    today = today or tax_year.london_today()
    start, end = tax_year.tax_year_range(year)
    relevant = [t for t in travels if t.arrival_date <= end and
                (t.return_date is None or t.return_date > start)]
    # A blank return can explain past nights, never a future booking.
    intervals = [dict(id=t.id, arrival_date=t.arrival_date, return_date=t.return_date or today,
                      is_uk=t.is_uk, destination_country=t.destination_country) for t in relevant]
    raw = compute_uk_midnights_for_tax_year(year, intervals)
    opened = [t for t in relevant if t.return_date is None]
    conflicts = [t for t in relevant if mismatched(t.destination_country, t.is_uk)]
    overlaps = [w for w in detect_overlaps(relevant, today=today)
                if w["overlap_start"] <= end and w["overlap_end"] > start]
    days = raw["day_details"]
    home_from = config.get("iom_home_from")
    home_from = date.fromisoformat(home_from) if home_from else None
    past = {d: entry for d, entry in days.items() if d < today}
    for d, entry in days.items():
        # Group island aliases under one label without editing the travel record.
        if entry["status"] == "non_uk" and location(entry["destination"]) == "isle_of_man":
            entry["destination"] = "Isle of Man"
        if d >= today:
            status = entry["status"]
            entry["status"] = "future" if status == "unknown" else "planned_" + status
    if home_from:
        # A night between departure and arrival is not necessarily a night at home.
        transit = [(t.departure_date, t.arrival_date) for t in travels
                   if t.departure_date < t.arrival_date and t.arrival_date > start
                   and t.departure_date <= end]
        for day, entry in past.items():
            if (day >= home_from and entry["status"] == "unknown"
                    and not any(left <= day < right for left, right in transit)):
                entry.update(status="non_uk", destination="Isle of Man", inferred=True)
    counts, gaps = coverage(past)
    uk_dates = [d for d in raw["uk_midnight_dates"] if d < today]
    return {
        "as_of": today,
        "total": len(uk_dates),
        "uk_midnight_dates": uk_dates,
        "planned_uk": sum(e["status"] == "planned_uk" for e in days.values()),
        "day_details": days,
        "day_status": {d: e["status"] for d, e in days.items()},
        "past": past,
        "completed": counts,
        "home_from": home_from,
        "inferred_iom": sum(bool(e.get("inferred")) for e in past.values()),
        "gaps": gaps,
        "open_stays": opened,
        "overlaps": overlaps,
        "conflicts": conflicts,
        "review": bool(gaps or opened or overlaps or conflicts),
    }


def planning_status(ledger, profile, include_plans=False):
    if not profile:
        return "N/A"
    count = ledger["total"] + (ledger["planned_uk"] if include_plans else 0)
    status = compute_risk_status(count, profile)
    if status == "GREEN" and (ledger["review"] or not ledger["past"]):
        return "REVIEW"
    return status
