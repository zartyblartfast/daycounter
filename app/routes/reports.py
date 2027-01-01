"""Reports route — generate annual residency statements."""
import datetime
import hashlib
import os
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    current_app,
    send_from_directory,
)

import base64
import mimetypes

from app.models import db, Travel, EvidenceFile, AnnualStatement
from app.config_manager import get_config
from app.tax_year import (
    current_tax_year,
    tax_year_range,
)
from app.profiles import get_profile_for_tax_year
from app.ledger import year_ledger, planning_status

reports_bp = Blueprint("reports", __name__)



IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tiff', '.tif'}


def _encode_evidence_files(evidence_files, vault_path):
    """Read evidence files from disk and base64-encode images for embedding."""
    encoded = []
    for ef in evidence_files:
        filepath = os.path.join(vault_path, ef.filename)
        entry = {
            'record': ef,
            'is_image': False,
            'data_uri': None,
        }
        ext = os.path.splitext(ef.original_filename)[1].lower()
        if ext in IMAGE_EXTENSIONS and os.path.exists(filepath):
            mime = mimetypes.guess_type(ef.original_filename)[0] or 'image/png'
            try:
                with open(filepath, 'rb') as img_f:
                    b64 = base64.b64encode(img_f.read()).decode('ascii')
                entry['is_image'] = True
                entry['data_uri'] = f'data:{mime};base64,{b64}'
            except Exception:
                pass  # If file can't be read, skip embedding
        encoded.append(entry)
    return encoded

def _generate_statement_html(tax_year_label_str: str) -> str:
    """Generate the HTML content for an annual statement."""
    config = get_config()
    start, end = tax_year_range(tax_year_label_str)

    travels = Travel.query.order_by(Travel.arrival_date).all()
    midnight_data = year_ledger(tax_year_label_str, travels, config=config)

    profile = get_profile_for_tax_year(tax_year_label_str, config)
    risk_status = "N/A"
    if profile:
        risk_status = planning_status(midnight_data, profile)

    # Show original dates, clipping the duration to completed nights in the year.
    cutoff = min(end + datetime.timedelta(days=1), midnight_data["as_of"])
    uk_stays = []
    for stay in travels:
        if stay.is_uk:
            nights = (min(stay.return_date or cutoff, cutoff) - max(stay.arrival_date, start)).days
            if nights > 0:
                uk_stays.append((stay, nights))

    # Evidence for this tax year
    evidence_files = (
        EvidenceFile.query.filter(EvidenceFile.in_year(tax_year_label_str))
        .order_by(EvidenceFile.category, EvidenceFile.uploaded_at)
        .all()
    )

    # Group evidence by category
    evidence_by_cat = {}
    for ef in evidence_files:
        cat = ef.category or "other"
        if cat not in evidence_by_cat:
            evidence_by_cat[cat] = []
        evidence_by_cat[cat].append(ef)

    now = datetime.datetime.now(datetime.timezone.utc)

    # Encode evidence files for embedding in statement
    vault_path = current_app.config["VAULT_PATH"]
    encoded_evidence = _encode_evidence_files(evidence_files, vault_path)

    html = render_template(
        "_statement.html",
        tax_year=tax_year_label_str,
        start=start,
        end=end,
        midnight_data=midnight_data,
        profile=profile,
        risk_status=risk_status,
        uk_stays=uk_stays,
        evidence_files=evidence_files,
        evidence_by_cat=evidence_by_cat,
        encoded_evidence=encoded_evidence,
        generated_at=now,
        config=config,
    )
    return html


@reports_bp.route("/")
def list_reports():
    """List generated reports and provide generation form."""
    statements = AnnualStatement.query.order_by(
        AnnualStatement.generated_at.desc()
    ).all()
    available_years = Travel.available_years(home_from=get_config().get("iom_home_from"))

    return render_template(
        "reports.html",
        statements=statements,
        current_year=current_tax_year(),
        available_years=available_years,
    )


@reports_bp.route("/generate", methods=["POST"])
def generate_report():
    """Generate an annual statement for the selected tax year."""
    tax_year_label_str = request.form.get("tax_year", current_tax_year())

    try:
        html_content = _generate_statement_html(tax_year_label_str)
    except Exception as e:
        flash(f"Error generating report: {e}", "danger")
        return redirect(url_for("reports.list_reports"))

    # Save HTML report
    vault_path = current_app.config["VAULT_PATH"]
    reports_dir = os.path.join(vault_path, "reports")
    os.makedirs(reports_dir, exist_ok=True)

    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    filename = f"statement_{tax_year_label_str}_{timestamp}.html"
    filepath = os.path.join(reports_dir, filename)

    content = html_content.encode("utf-8")
    with open(filepath, "xb") as f:
        f.write(content)
    file_hash = hashlib.sha256(content).hexdigest()

    # Only publish a finished PDF. HTML stays downloadable on renderer failure.
    pdf_path = filepath.removesuffix(".html") + ".pdf"
    pending = pdf_path + ".part"
    try:
        from weasyprint import HTML
        HTML(string=html_content).write_pdf(pending)
        os.replace(pending, pdf_path)
        pdf_ready = True
    except Exception:
        pdf_ready = False
        if os.path.isfile(pending):
            os.remove(pending)

    # Save record
    statement = AnnualStatement(
        tax_year=tax_year_label_str,
        filename=filename,
        file_hash=file_hash,
    )
    db.session.add(statement)
    db.session.commit()

    msg = f"Statement generated for {tax_year_label_str}."
    msg += " PDF version also created." if pdf_ready else " HTML only: PDF generation failed."
    flash(msg, "success" if pdf_ready else "warning")
    return redirect(url_for("reports.list_reports"))


@reports_bp.route("/view/<int:statement_id>")
def view_report(statement_id):
    """View a generated statement in the browser."""
    statement = db.session.get(AnnualStatement, statement_id)
    if not statement:
        flash("Statement not found.", "danger")
        return redirect(url_for("reports.list_reports"))

    vault_path = current_app.config["VAULT_PATH"]
    reports_dir = os.path.join(vault_path, "reports")
    filepath = os.path.join(reports_dir, statement.filename)

    if not os.path.exists(filepath):
        flash("Statement file not found on disk.", "danger")
        return redirect(url_for("reports.list_reports"))

    with open(filepath, "r", encoding="utf-8") as f:
        html_content = f.read()

    return html_content


@reports_bp.route("/download/<int:statement_id>")
def download_report(statement_id):
    """Download a generated statement."""
    statement = db.session.get(AnnualStatement, statement_id)
    if not statement:
        flash("Statement not found.", "danger")
        return redirect(url_for("reports.list_reports"))

    vault_path = current_app.config["VAULT_PATH"]
    reports_dir = os.path.join(vault_path, "reports")

    # Try PDF first
    pdf_name = statement.filename.replace(".html", ".pdf")
    pdf_path = os.path.join(reports_dir, pdf_name)
    if os.path.exists(pdf_path):
        return send_from_directory(
            reports_dir, pdf_name, as_attachment=True
        )

    return send_from_directory(
        reports_dir, statement.filename, as_attachment=True
    )


@reports_bp.route("/delete/<int:statement_id>", methods=["POST"])
def delete_report(statement_id):
    """Delete a generated statement."""
    statement = db.session.get(AnnualStatement, statement_id)
    if not statement:
        flash("Statement not found.", "danger")
    else:
        vault_path = current_app.config["VAULT_PATH"]
        reports_dir = os.path.join(vault_path, "reports")
        # Remove files
        for ext in [".html", ".pdf"]:
            fname = statement.filename.replace(".html", ext)
            fpath = os.path.join(reports_dir, fname)
            if os.path.exists(fpath):
                os.remove(fpath)
        db.session.delete(statement)
        db.session.commit()
        flash("Statement deleted.", "success")
    return redirect(url_for("reports.list_reports"))
