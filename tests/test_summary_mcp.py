"""Synthetic tests for the optional read-only resource server."""
from datetime import date
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from app import create_app, tax_year
from app.models import db, Travel
from app.summary_mcp import build_server, read_summary


def _april_data(tmp_path, monkeypatch, stays):
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2027, 4, 8))
    source = tmp_path / "invented.db"
    app = create_app({"SQLALCHEMY_DATABASE_URI": "sqlite:///" + str(source),
                      "VAULT_PATH": str(tmp_path / "vault"), "TESTING": True})
    with app.app_context():
        for a, b, destination, uk in stays:
            arrival = date(2027, 4, a)
            db.session.add(Travel(arrival_date=arrival, departure_date=arrival,
                                  return_date=date(2027, 4, b), notes="Private note",
                                  destination_country=destination, is_uk=uk))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()
    return source


@pytest.fixture
def data(tmp_path, monkeypatch):
    return _april_data(tmp_path, monkeypatch, [
        (1, 4, "UK", True), (5, 7, "IOM", False),
        (7, 8, "Private Place", False), (9, 11, "UK", True),
    ])


@pytest.mark.parametrize("stays", [
    pytest.param([(1, 6, "UK", True), (5, 6, "IOM", False), (6, 8, "UK", True)],
                 id="prior-year-overlap"),
    pytest.param([(1, 6, "IOM", True), (6, 8, "UK", True)], id="prior-year-flag"),
    pytest.param([(1, 8, "UK", True), (5, 8, "IOM", False)], id="cross-year-overlap"),
    pytest.param([(1, 8, "IOM", True)], id="cross-year-flag"),
])
def test_rollover_counts_each_conflict_once(tmp_path, monkeypatch, stays):
    result = read_summary(_april_data(tmp_path, monkeypatch, stays))
    assert result["last_7_completed_nights"]["unassigned"] == 0
    assert result["evidence_followups"] == 0
    assert result["conflicts"] == 1
    assert result["needs_review"] is True


def test_conflicts_ending_on_first_morning_are_outside_window(tmp_path, monkeypatch):
    source = _april_data(tmp_path, monkeypatch, [
        (1, 3, "UK", True), (2, 3, "IOM", True), (3, 10, "UK", True),
    ])
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2027, 4, 10))
    assert read_summary(source)["conflicts"] == 0


def test_read_only_across_april(data):
    before = data.read_bytes()
    result = read_summary(data)
    assert data.read_bytes() == before
    assert result["tax_year"] == "2027-2028"
    assert result["completed"] == dict(uk=0, isle_of_man=1, other=1, unassigned=0)
    assert result["last_7_completed_nights"] == dict(uk=3, isle_of_man=2, other=1, unassigned=1)
    assert result["planned_uk"] == 2
    assert result["evidence_followups"] == 1
    assert result["as_of"] == "2027-04-08"
    assert "Private" not in json.dumps(result)
    assert "travel_id" not in json.dumps(result)
    assert "filename" not in json.dumps(result)
    assert "notes" not in json.dumps(result)
    assert result["needs_review"]


def test_missing_file_does_not_create_database(tmp_path):
    missing = tmp_path / "absent.db"
    with pytest.raises(Exception):
        read_summary(missing)
    assert not missing.exists()

@pytest.fixture(scope="module")
def identity():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    from cryptography.hazmat.primitives import serialization
    settings = dict(issuer="https://id.example.org/", resource="https://count.example.org/mcp",
                    owner="owner", client="client", public_key=key.public_key().public_bytes(
                        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

    def headers(**overrides):
        now = int(time.time())
        claims = dict(iss=settings["issuer"], sub=settings["owner"], aud=settings["resource"],
                      iat=now, exp=now+300, scope="countdays:read", client_id=settings["client"])
        claims.update(overrides)
        return {"Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256")}
    return settings, headers


def request(client, headers, method="tools/call", **params):
    return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": method,
                       "id": 1, "params": params or {"name": "countdays_summary", "arguments": {}}})


def connect(identity, source, mode="live"):
    app = build_server(**identity[0], source=source, mode=mode).streamable_http_app()
    return TestClient(app, base_url="https://count.example.org",
                      headers={"Accept": "application/json, text/event-stream"})


def test_auth_and_discovery(identity, data):
    with connect(identity, data) as client:
        response = request(client, {})
        assert response.status_code == 401
        assert "oauth-protected-resource" in response.headers["www-authenticate"]
        metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert metadata["resource"] == identity[0]["resource"]
        assert metadata["scopes_supported"] == ["countdays:read"]
        for invalid in [dict(sub="someone_else"), dict(scope="write"), dict(aud="other"),
                        dict(client_id="another-client"), dict(iss="https://other.example/"),
                        dict(exp=1), dict(exp=int(time.time())+7200)]:
            assert request(client, identity[1](**invalid)).status_code == 401
        assert request(client, {"Authorization": "Bearer invalid"}).status_code == 401
        assert request(client, {**identity[1](), "Origin": "https://other.example"}).status_code == 403


def test_one_read_only_tool(identity, data):
    with connect(identity, data) as client:
        headers = identity[1]()
        tools = request(client, headers, "tools/list", cursor=None).json()["result"]["tools"]
        assert [t["name"] for t in tools] == ["countdays_summary"]
        assert tools[0]["annotations"]["readOnlyHint"]
        assert not tools[0]["inputSchema"]["properties"]
        result = request(client, headers).json()["result"]
        assert result["structuredContent"] == {"mode": "live", **read_summary(data)}
        assert "Private" not in json.dumps(result)
        assert request(client, headers, name="delete_trip").json()["result"]["isError"]


def test_synthetic_and_failed_check(identity, tmp_path):
    source = tmp_path / "sensitive-file-name"
    with connect(identity, None, "demo") as client:
        result = request(client, identity[1]()).json()["result"]["structuredContent"]
        assert result["mode"] == "demo" and result["needs_review"]
    with connect(identity, source) as client:
        result = request(client, identity[1]()).json()["result"]
        assert result["isError"] and "check failed" in str(result)
        assert source.name not in str(result)
        assert not source.exists()

def test_rejects_snapshot_crossing_midnight(identity, data, monkeypatch):
    dates = iter([date(2027, 4, 8), date(2027, 4, 9)])
    monkeypatch.setattr(tax_year, "london_today", lambda: next(dates))
    with connect(identity, data) as client:
        result = request(client, identity[1]()).json()["result"]
        assert result["isError"] and "check failed" in str(result)


def test_first_morning_rollover_does_not_hide_missing_evidence(data, monkeypatch):
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2027, 4, 11))
    # The return on the first morning of the window still needs following up.
    assert read_summary(data)["evidence_followups"] == 3


def test_home_base_splits_week_and_year_without_exposing_settings(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    source = _april_data(tmp_path, monkeypatch, [(2, 4, "UK", True), (6, 7, "IOM", False)])
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("UPDATE config SET data=json_set(data, '$.iom_home_from', '2027-04-01')")
        conn.execute("UPDATE travel SET departure_date='2027-04-05' WHERE arrival_date='2027-04-06'")
        conn.commit()
    before = source.read_bytes()
    result = read_summary(source)
    assert result["completed"] == dict(uk=0, isle_of_man=2, other=0, unassigned=0)
    assert result["last_7_completed_nights"] == dict(uk=2, isle_of_man=4, other=0, unassigned=1)
    assert result["inferred_iom"] == 1 and result["last_7_inferred_iom"] == 3
    assert "2027-04-01" not in json.dumps(result) and "iom_home_from" not in result
    assert source.read_bytes() == before


def test_home_base_excludes_transit_arriving_next_tax_year(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    source = _april_data(tmp_path, monkeypatch, [(1, 4, "IOM", False), (6, 7, "UK", True)])
    monkeypatch.setattr(tax_year, "london_today", lambda: date(2027, 4, 5))
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("UPDATE config SET data=json_set(data, '$.iom_home_from', '2027-04-04', "
                     "'$.first_full_nonresident_tax_year', '2026-2027')")
        # Record every earlier night so only the transit can trigger review.
        conn.execute("UPDATE travel SET departure_date='2026-04-06', arrival_date='2026-04-06' "
                     "WHERE arrival_date='2027-04-01'")
        conn.execute("UPDATE travel SET departure_date='2027-04-04' WHERE arrival_date='2027-04-06'")
        conn.commit()

    result = read_summary(source)
    assert result["gaps"] == [dict(start="2027-04-04", end="2027-04-04", nights=1)]
    assert result["completed"]["unassigned"] == result["last_7_completed_nights"]["unassigned"] == 1
    assert result["inferred_iom"] == result["last_7_inferred_iom"] == 0
    assert result["conflicts"] == result["open_stays"] == result["evidence_followups"] == 0
    assert result["needs_review"] is True
    assert result["planning_status"] == result["including_plans"] == "REVIEW"
