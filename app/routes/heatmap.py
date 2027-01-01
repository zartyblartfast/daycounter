"""Heatmap route — visual calendar of UK presence."""
import datetime
import calendar
from flask import Blueprint, render_template, request

from app.config_manager import get_config
from app.models import Travel
from app.tax_year import (
    current_tax_year,
    tax_year_range,
    next_tax_year,
)
from app.profiles import get_profile_for_tax_year, risk_badge_class
from app.uk_midnights import compute_country_breakdown
from app.ledger import year_ledger, planning_status

heatmap_bp = Blueprint("heatmap", __name__)


def _build_calendar_data(tax_year_label_str: str, day_status: dict, day_details: dict):
    """Build month-by-month calendar grid data for the heatmap.

    Returns list of dicts, one per month in the tax year:
    [
        {
            'year': 2026, 'month': 4, 'name': 'April 2026',
            'weeks': [  # list of weeks, each week is list of 7 day-cells
                [None, None, ..., {'date': date, 'day': 6, 'status': 'uk', ...}, ...],
                ...
            ]
        },
        ...
    ]
    """
    start, end = tax_year_range(tax_year_label_str)

    # Tax year spans April YYYY to April YYYY+1
    # Months: Apr, May, Jun, Jul, Aug, Sep, Oct, Nov, Dec, Jan, Feb, Mar, (Apr 1-5)
    months = []
    current_date = start
    while current_date <= end:
        y, m = current_date.year, current_date.month
        last_day = calendar.monthrange(y, m)[1]

        month_name = f"{calendar.month_name[m]} {y}"
        # Build weeks grid
        # Start from the 1st of the month for proper alignment
        first_weekday = datetime.date(y, m, 1).weekday()  # 0=Mon
        weeks = []
        week = [None] * first_weekday

        for day_num in range(1, last_day + 1):
            d = datetime.date(y, m, day_num)
            if start <= d <= end:
                status = day_status.get(d, "out_of_range")
                detail = day_details.get(d, {})
                cell = {
                    "date": d,
                    "day": day_num,
                    "status": status,
                    "destination": detail.get("destination", ""),
                    "travel_id": detail.get("travel_id"),
                    "inferred": detail.get("inferred", False),
                }
            else:
                cell = {
                    "date": d,
                    "day": day_num,
                    "status": "out_of_range",
                    "destination": "",
                    "travel_id": None,
                }
            week.append(cell)
            if len(week) == 7:
                weeks.append(week)
                week = []

        if week:
            week.extend([None] * (7 - len(week)))
            weeks.append(week)

        months.append({
            "year": y,
            "month": m,
            "name": month_name,
            "weeks": weeks,
        })

        # Move to next month
        if m == 12:
            current_date = datetime.date(y + 1, 1, 1)
        else:
            current_date = datetime.date(y, m + 1, 1)

    return months


def _get_available_tax_years(home_from=None):
    """Include intermediate tax years and preserve the planning horizon."""
    years = set(Travel.available_years(home_from=home_from))
    if Travel.query.filter(Travel.return_date.is_(None)).first():
        horizon = current_tax_year()
        for _ in range(5):
            horizon = next_tax_year(horizon)
            years.add(horizon)
    return sorted(years)


@heatmap_bp.route("/")
def heatmap_view():
    """Render the heatmap page."""
    config = get_config()
    selected_ty = request.args.get("tax_year", current_tax_year())
    available_years = _get_available_tax_years(config.get("iom_home_from"))

    # Get travels and compute midnights
    travels = Travel.query.order_by(Travel.arrival_date).all()
    midnight_data = year_ledger(selected_ty, travels, config=config)

    # Profile and risk
    profile = get_profile_for_tax_year(selected_ty, config)
    risk_status = "N/A"
    badge_class = "bg-secondary"
    if profile:
        risk_status = planning_status(midnight_data, profile)
        badge_class = risk_badge_class(risk_status)

    # Evidence counts per date
    evidence_counts = {}
    attached = {t.id: len(t.evidence_files) for t in travels}
    for day, detail in midnight_data["day_details"].items():
        evidence_counts[day] = attached.get(detail["travel_id"], 0)

    # Per-country breakdown
    country_breakdown = compute_country_breakdown(midnight_data["past"])

    # Build calendar grid
    calendar_data = _build_calendar_data(
        selected_ty, midnight_data["day_status"], midnight_data["day_details"]
    )

    return render_template(
        "heatmap.html",
        tax_year=selected_ty,
        available_years=available_years,
        calendar_data=calendar_data,
        midnight_data=midnight_data,
        profile=profile,
        risk_status=risk_status,
        badge_class=badge_class,
        evidence_counts=evidence_counts,
        country_breakdown=country_breakdown,
    )
