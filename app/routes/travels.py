"""Travel CRUD routes."""
import datetime
from flask import Blueprint, render_template, request, redirect, url_for, flash

from app.config_manager import get_config
from app.models import db, Travel
from app.ledger import mismatched
from app.tax_year import tax_year_range

travels_bp = Blueprint("travels", __name__)


def _parse_travel_form(form):
    """Parse and validate travel form data.

    Returns (data_dict, error_message). If error_message is not None,
    validation failed.
    """
    departure_date = datetime.date.fromisoformat(form["departure_date"])
    arrival_date = datetime.date.fromisoformat(form["arrival_date"])
    destination_country = form["destination_country"].strip()
    is_uk = "is_uk" in form
    return_date = (
        datetime.date.fromisoformat(form["return_date"])
        if form.get("return_date")
        else None
    )
    notes = form.get("notes", "").strip() or None

    if not destination_country:
        return None, "Enter a destination. Leave unresolved nights unassigned until confirmed."
    if mismatched(destination_country, is_uk):
        return None, "UK Stay does not match the destination. Check the destination and UK Stay box."

    if return_date is not None and arrival_date > return_date:
        return None, "Arrival date must be on or before the return date."

    return {
        "departure_date": departure_date,
        "arrival_date": arrival_date,
        "destination_country": destination_country,
        "is_uk": is_uk,
        "return_date": return_date,
        "notes": notes,
    }, None


@travels_bp.route("/")
def list_travels():
    """List all travel records with optional tax year filter."""
    filter_ty = request.args.get("tax_year", "")
    available_years = Travel.available_years()

    query = Travel.query.order_by(Travel.arrival_date.desc())

    if filter_ty:
        try:
            start, end = tax_year_range(filter_ty)
            query = query.filter(Travel.in_period(start, end))
        except ValueError:
            flash(f"Invalid tax year filter: {filter_ty}", "warning")

    travels = query.all()

    return render_template(
        "travels.html",
        travels=travels,
        home_from=get_config().get("iom_home_from"),
        filter_ty=filter_ty,
        available_years=available_years,
    )


@travels_bp.route("/add", methods=["GET", "POST"])
def add_travel():
    """Add a new travel record."""
    if request.method == "POST":
        try:
            data, error = _parse_travel_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("travel_form.html", travel=None, action="Add")

            travel = Travel(**data)
            db.session.add(travel)
            db.session.commit()
            flash("Travel record added successfully.", "success")
            return redirect(url_for("travels.list_travels"))
        except (ValueError, KeyError) as e:
            flash(f"Error adding travel: {e}", "danger")

    return render_template("travel_form.html", travel=None, action="Add")


@travels_bp.route("/edit/<int:travel_id>", methods=["GET", "POST"])
def edit_travel(travel_id):
    """Edit an existing travel record."""
    travel = db.session.get(Travel, travel_id)
    if not travel:
        flash("Travel record not found.", "danger")
        return redirect(url_for("travels.list_travels"))

    if request.method == "POST":
        try:
            data, error = _parse_travel_form(request.form)
            if error:
                flash(error, "danger")
                return render_template("travel_form.html", travel=travel, action="Edit")

            travel.departure_date = data["departure_date"]
            travel.arrival_date = data["arrival_date"]
            travel.destination_country = data["destination_country"]
            travel.is_uk = data["is_uk"]
            travel.return_date = data["return_date"]
            travel.notes = data["notes"]
            db.session.commit()
            flash("Travel record updated successfully.", "success")
            return redirect(url_for("travels.list_travels"))
        except (ValueError, KeyError) as e:
            flash(f"Error updating travel: {e}", "danger")

    return render_template("travel_form.html", travel=travel, action="Edit")


@travels_bp.route("/delete/<int:travel_id>", methods=["POST"])
def delete_travel(travel_id):
    """Delete a travel record."""
    travel = db.session.get(Travel, travel_id)
    if not travel:
        flash("Travel record not found.", "danger")
    elif travel.evidence_files:
        flash("This trip has linked evidence. Move or unlink it in the Evidence Vault first.", "warning")
        return redirect(url_for("evidence.list_evidence", travel_id=travel.id))
    else:
        db.session.delete(travel)
        db.session.commit()
        flash("Travel record deleted.", "success")
    return redirect(url_for("travels.list_travels"))
