"""End-to-end checks with invented stays and an isolated vault."""
from datetime import date
from io import BytesIO

import pytest

from app import create_app, tax_year
from app.models import db, Travel, EvidenceFile
from app.routes.reports import _generate_statement_html


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2026, 4, 16), raising=False)
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "VAULT_PATH": str(tmp_path / "vault"),
    })
    with app.app_context():
        try:
            yield app.test_client()
        finally:
            db.session.remove()
            db.engine.dispose()


def trip(client, start, end="", country="United Kingdom", uk=True):
    data = dict(departure_date=start, arrival_date=start, return_date=end,
                destination_country=country)
    if uk:
        data["is_uk"] = "on"
    return client.post("/travels/add", data=data)


def test_plans_are_not_history(client):
    trip(client, "2026-04-06", "2026-04-08")
    trip(client, "2026-04-16", "2026-04-20")
    status = client.get("/api/status?tax_year=2026-2027").json
    assert status["midnights_used"] == 2
    assert status["planned_uk"] == 4
    assert status["as_of"] == "2026-04-16"
    assert status["risk_status"] == "REVIEW"
    assert client.get("/api/midnights").json["dates"] == ["2026-04-06", "2026-04-07"]
    heatmap = client.get("/api/heatmap").json
    assert heatmap["total_uk_midnights"] == 2
    assert heatmap["days"]["2026-04-16"]["status"] == "planned_uk"
    assert heatmap["days"]["2026-04-20"]["status"] == "future"


def test_open_stay_and_gaps(client):
    trip(client, "2026-04-06", "2026-04-09", "Isle of Man", False)
    trip(client, "2026-04-11", "2026-04-12", "France", False)
    trip(client, "2026-04-14")
    trip(client, "2026-04-22", "2026-04-25")
    status = client.get("/api/status").json
    assert status["planned_uk"] == 3
    assert status["midnights_used"] == 2
    assert status["completed"] == {"uk": 2, "isle_of_man": 3, "other": 1, "unassigned": 4}
    assert status["open_stays"] == 1
    assert status["gaps"] == [
        {"start": "2026-04-09", "end": "2026-04-10", "nights": 2},
        {"start": "2026-04-12", "end": "2026-04-13", "nights": 2},
    ]
    assert status["risk_status"] == "REVIEW"
    html = client.get("/").text
    assert "Midnights by Country" not in html.split("</title>")[0]
    assert "Midnights by Country" in html.split("</title>")[1]
    assert "09 Apr" in html and "10 Apr" in html
    assert "arrival_date=2026-04-09" in html and "return_date=2026-04-11" in html
    assert "Confirm return" in html and "3 planned UK" in html
    assert "2 completed UK" in client.get("/heatmap/").text
    form = client.get("/travels/add?arrival_date=2026-04-09&return_date=2026-04-11").text
    assert 'value="2026-04-09"' in form and 'value="2026-04-11"' in form
    assert Travel.query.count() == 4


def attach(client, trip_id, year="2026-2027"):
    result = client.post("/evidence/upload", data={
        "travel_id": str(trip_id), "tax_year": year,
        "file": (BytesIO(b"synthetic ticket"), "sample-ticket.pdf"),
    })
    assert result.status_code == 302
    return EvidenceFile.query.one().id


def test_protect_linked_evidence(client):
    trip(client, "2026-04-06", "2026-04-08")
    trip(client, "2026-04-09", "2026-04-10")
    file_id = attach(client, 1)
    response = client.post("/travels/delete/1", follow_redirects=True)
    assert EvidenceFile.query.count() == 1
    assert Travel.query.count() == 2
    assert b"linked evidence" in response.data
    url = f"/evidence/link/{file_id}"
    page = client.get("/evidence/").text
    assert url in page
    token = page.split('name="link_token" value="')[1].split('"')[0]
    client.post(url, data={"link_token": token, "travel_id": "999"})
    assert EvidenceFile.query.one().travel_id == 1
    client.post(url, data={"link_token": token, "travel_id": "2"})
    assert EvidenceFile.query.one().travel_id == 2
    client.post("/travels/delete/1")
    assert Travel.query.one().id == 2
    client.post(url, data={"link_token": token, "travel_id": ""})
    client.post("/travels/delete/2")
    assert EvidenceFile.query.one().travel_id is None
    assert b"sample-ticket.pdf" in client.get("/evidence/").data
    with client.get(f"/evidence/download/{file_id}") as download:
        assert download.data == b"synthetic ticket"


def test_year_boundary_keeps_stay_and_document(client):
    trip(client, "2026-04-04", "2026-04-08")
    attach(client, 1, "2025-2026")
    trip(client, "2026-04-01", "2026-04-06", "France", False)
    trip(client, "2026-04-18", "2026-04-20")
    filtered = client.get("/api/travels?tax_year=2026-2027").json["travels"]
    assert sorted(t["id"] for t in filtered) == [1, 3]
    assert "04 Apr 2026" in client.get("/travels/?tax_year=2026-2027").text
    for year in ("2025-2026", "2026-2027"):
        report = _generate_statement_html(year)
        assert "04 Apr 2026" in report and "08 Apr 2026" in report
        assert 'class="year-nights">2</td>' in report
        assert "sample-ticket.pdf" in report
        assert "Document hash:" not in report
        assert "sample-ticket.pdf" in client.get("/evidence/?tax_year=" + year).text
    assert "Provisional" in report
    assert "18 Apr 2026" not in report
    assert EvidenceFile.query.count() == 1


@pytest.mark.parametrize("country,uk", [("United Kingdom", False), ("U.K.", False),
                                        ("Isle of Man", True), ("IOM", True)])
def test_contradictions_require_correction(client, country, uk):
    result = trip(client, "2026-04-09", "2026-04-11", country, uk)
    assert Travel.query.count() == 0
    assert "UK Stay" in result.text and "does not match" in result.text
    assert 'value="2026-04-09"' in result.text
    assert 'value="' + country + '"' in result.text
    assert 'id="night-preview"' in result.text
    assert 'data-destination="Isle of Man"' in result.text


def test_legacy_mismatch_flagged_not_changed(client):
    day = date(2026, 4, 6)
    db.session.add(Travel(departure_date=day, arrival_date=day, return_date=date(2026, 4, 16),
                          destination_country="UK", is_uk=False))
    db.session.commit()
    status = client.get("/api/status").json
    assert status["risk_status"] == "REVIEW"
    assert status["conflicts"] == 1
    assert "Check UK Stay" in client.get("/").text
    assert not Travel.query.one().is_uk


def test_planning_warning_and_evidence_counts(client):
    trip(client, "2026-04-06", "2026-04-16", "Isle of Man", False)
    trip(client, "2026-04-20", "2026-05-25")
    status = client.get("/api/status").json
    assert status["risk_status"] == "GREEN"
    assert status["projected_status"] == "RED"
    assert status["trips_without_evidence"] == 1
    assert "including plans" in client.get("/").text
    attach(client, 1)
    assert client.get("/api/status").json["trips_without_evidence"] == 0
    assert "sample-ticket" not in client.get("/api/status").text


def test_new_tax_year_does_not_inherit_future_nights(client, monkeypatch):
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2026, 4, 6))
    trip(client, "2026-04-05", "2026-04-07")
    today = client.get("/api/status").json
    assert today["midnights_used"] == 0 and today["planned_uk"] == 1
    assert today["gaps"] == []
    assert client.get("/api/status?tax_year=2025-2026").json["midnights_used"] == 1
    assert "0 completed nights" in client.get("/").text
    assert "0 planned UK" not in client.get("/").text


def test_vault_defaults_to_current_year_and_rejects_foreign_link_change(client):
    trip(client, "2025-05-12", "2025-05-13")
    file_id = attach(client, 1, "2025-2026")
    form = client.get("/evidence/").text.split('id="tax_year"')[1].split("</select>")[0]
    assert 'value="2026-2027" selected' in form
    response = client.post(f"/evidence/link/{file_id}", data={"travel_id": ""},
                           headers={"Origin": "https://foreign.invalid"})
    assert response.status_code == 403
    assert EvidenceFile.query.one().travel_id == 1


def test_statement_fallback_and_no_overwrite(client, monkeypatch):
    import hashlib
    import sys
    from pathlib import Path
    from types import SimpleNamespace
    from app.models import AnnualStatement

    class FailedPDF:
        def __init__(self, string):
            pass

        def write_pdf(self, *args):
            raise RuntimeError("PDF renderer unavailable")

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=FailedPDF))
    for _ in range(2):
        page = client.post("/reports/generate", data={"tax_year": "2026-2027"}, follow_redirects=True)
        assert "HTML only" in page.text and "PDF version also created" not in page.text
    statements = AnnualStatement.query.all()
    assert len({s.filename for s in statements}) == 2
    for saved in statements:
        html = Path(client.application.config["VAULT_PATH"]) / "reports" / saved.filename
        assert hashlib.sha256(html.read_bytes()).hexdigest() == saved.file_hash
        with client.get(f"/reports/download/{saved.id}") as download:
            assert download.data == html.read_bytes()


def test_home_base_only_fills_uncovered_completed_nights(client):
    trip(client, "2026-04-08", "2026-04-10", "Isle of Man", False)
    trip(client, "2026-04-11", "2026-04-13")
    trip(client, "2026-04-14", "2026-04-15", "France", False)
    trip(client, "2026-04-17", "2026-04-19")
    before = client.get("/api/travels").json
    client.post("/settings/save", data={"iom_home_from": "2026-04-08"})
    status = client.get("/api/status").json
    assert status["completed"] == dict(uk=2, isle_of_man=5, other=1, unassigned=2)
    assert status["inferred_iom"] == 3
    assert status["planned_uk"] == 2
    assert status["gaps"] == [dict(start="2026-04-06", end="2026-04-07", nights=2)]
    assert client.get("/api/travels").json == before
    client.post("/settings/save", data={"iom_home_from": "invalid"})
    assert client.get("/api/status").json == status
    client.post("/settings/save", data={"iom_home_from": ""})
    assert client.get("/api/status").json["completed"]["unassigned"] == 5


def test_home_base_provenance_and_planning(client):
    client.post("/settings/save", data={"iom_home_from": "2026-04-01"})
    trip(client, "2026-04-06", "2026-04-09", "Isle of Man", False)
    trip(client, "2026-04-09", "2026-04-11")
    trip(client, "2026-04-18", "2026-05-20")
    status = client.get("/api/status").json
    assert not status["needs_review"] and status["risk_status"] == "GREEN"
    assert status["projected_status"] == "RED"
    days = client.get("/api/heatmap").json["days"]
    assert days["2026-04-11"] == dict(status="non_uk", destination="Isle of Man",
                                      travel_id=None, inferred=True)
    for day in ("06", "09", "16", "18"):
        assert not days["2026-04-" + day].get("inferred")
    assert 'name="iom_home_from"' in client.get("/settings/").text
    assert "Log trips away" in client.get("/travels/").text
    assert status["completed"]["isle_of_man"] == 8
    dashboard = client.get("/").text
    assert "Isle of Man</dt>" in dashboard and ">8</dd>" in dashboard
    assert "inferred" not in dashboard.lower() and "3 recorded" not in dashboard
    statement = _generate_statement_html("2026-2027")
    assert "Isle of Man midnights</td><td>8</td>" in statement
    assert "inferred" not in statement.lower() and "3 recorded" not in statement
    assert "not independent evidence" in statement


def test_home_base_does_not_hide_transit_or_open_stay(client):
    client.post("/settings/save", data={"iom_home_from": "2026-04-01"})
    client.post("/travels/add", data=dict(departure_date="2026-04-10", arrival_date="2026-04-11",
                                          destination_country="UK", is_uk="on"))
    status = client.get("/api/status").json
    assert status["completed"] == dict(uk=5, isle_of_man=4, other=0, unassigned=1)
    assert status["open_stays"] == 1 and status["needs_review"]
    assert status["gaps"][0]["start"] == "2026-04-10"


def test_home_base_includes_years_without_trips(client):
    client.post("/settings/save", data={"iom_home_from": "2024-05-01"})
    for path in ("/heatmap/", "/reports/"):
        html = client.get(path).text
        assert 'value="2024-2025"' in html and 'value="2025-2026"' in html
    status = client.get("/api/status?tax_year=2025-2026").json
    assert status["inferred_iom"] == 365 and not status["needs_review"]
    assert "Missing nights have no assumed location" not in client.get("/").text


def test_one_iom_colour_and_country_even_with_short_names(client):
    client.post("/settings/save", data={"iom_home_from": "2026-04-06"})
    trip(client, "2026-04-06", "2026-04-08", "I.O.M.", False)
    trip(client, "2026-04-08", "2026-04-09", "France", False)
    trip(client, "2026-04-16", "2026-04-18", "Isle of Man", False)
    calendar = client.get("/heatmap/").text
    assert "inferred" not in calendar.lower() and "heatmap-home" not in calendar
    assert calendar.count("heatmap-iom") == 10  # nine completed nights and the key
    assert calendar.count("heatmap-other") == 2  # France and the key
    assert "06 Apr 2026 — Isle of Man" in calendar and "15 Apr 2026 — Isle of Man" in calendar
    assert "16 Apr 2026 — Planned" in calendar
    assert "I.O.M." not in calendar and "I.O.M." in client.get("/travels/").text
    assert "I.O.M." not in client.get("/").text.split("Midnights by Country")[-1].split("</table>")[0]
