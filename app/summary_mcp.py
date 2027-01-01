"""Single-user MCP resource server. Separate process, no Flask routes or vault access."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from app import tax_year
from app.ledger import year_ledger, coverage, planning_status
from app.profiles import get_profile_for_tax_year

SCOPE = "countdays:read"


def read_summary(source):
    """Read only the columns needed to calculate totals in one SQLite snapshot."""
    today = tax_year.london_today()
    year = tax_year.tax_year_label(today)
    start, end = tax_year.tax_year_range(year)
    week = today - timedelta(days=7)
    since = min(start, week)
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        config = json.loads(conn.execute("SELECT data FROM config WHERE id=1").fetchone()[0])
        rows = conn.execute(
            """SELECT id, departure_date, arrival_date, return_date, destination_country, is_uk,
                      NOT EXISTS (SELECT 1 FROM evidence_file WHERE travel_id = travel.id)
               FROM travel WHERE (arrival_date <= ? OR departure_date <= ?)
                 AND (return_date IS NULL OR return_date >= ?)
               ORDER BY arrival_date, id""", (end.isoformat(), end.isoformat(), since.isoformat())
        )
        trips = [SimpleNamespace(id=i, departure_date=date.fromisoformat(depart),
                                 arrival_date=date.fromisoformat(a),
                                 return_date=date.fromisoformat(b) if b else None,
                                 destination_country=c, is_uk=bool(u), missing=m)
                 for i, depart, a, b, c, u, m in rows]
    profile = get_profile_for_tax_year(year, config)
    current = year_ledger(year, trips, config=config, today=today)
    conflicts = len(current["conflicts"]) + len(current["overlaps"])
    historical = {}
    if week < start:
        previous = year_ledger(tax_year.tax_year_label(week), trips, config=config, today=today)
        historical.update(previous["past"])
        # Ends are exclusive. Anything continuing past 6 April is already counted above.
        conflicts += sum(1 for t in previous["conflicts"]
                         if t.return_date and max(week, t.arrival_date) < t.return_date <= start)
        conflicts += sum(week < w["overlap_end"] <= start for w in previous["overlaps"])
    historical.update(current["past"])
    recent = {d: e for d, e in historical.items() if week <= d < today}
    last_week, _ = coverage(recent)
    # Date-only return records: allow two full calendar days after the return day.
    missing = [t for t in trips if t.missing and t.return_date and t.return_date <= today]
    due = sum(t.return_date < today - timedelta(days=2) for t in missing)
    target = profile.target_midnights if profile else None
    if target is not None and type(target) is not int:
        raise ValueError("Invalid planning target")
    return {
        "tax_year": year, "as_of": today.isoformat(), "timezone": "Europe/London",
        "completed": current["completed"], "planned_uk": current["planned_uk"],
        "last_7_completed_nights": last_week,
        "inferred_iom": current["inferred_iom"],
        "last_7_inferred_iom": sum(bool(e.get("inferred")) for e in recent.values()),
        "target": target, "planning_status": planning_status(current, profile),
        "including_plans": planning_status(current, profile, include_plans=True),
        "gaps": [{"start": g["start"].isoformat(), "end": g["end"].isoformat(),
                  "nights": g["nights"]} for g in current["gaps"]],
        "open_stays": len(current["open_stays"]),
        "conflicts": conflicts,
        "trips_without_evidence": len(missing), "evidence_followups": due,
        "needs_review": bool(current["review"] or conflicts or last_week["unassigned"] or due),
    }


class OwnerVerifier:
    """Trust a pinned OAuth issuer key, a specific client and one owner only."""
    def __init__(self, issuer, resource, owner, client, public_key):
        self.issuer, self.resource = issuer, resource
        self.owner, self.client = owner, client
        self.key = serialization.load_pem_public_key(public_key)
        if not isinstance(self.key, RSAPublicKey) or self.key.key_size < 2048:
            raise ValueError("Expected issuer RSA public key")

    async def verify_token(self, token):
        try:
            claims = jwt.decode(token, self.key, algorithms=["RS256"], issuer=self.issuer,
                                audience=self.resource, options={"require": ["exp", "iat", "sub"]})
            if (claims["sub"] != self.owner or claims.get("client_id", claims.get("azp")) != self.client
                    or not isinstance(claims.get("scope"), str)
                    or SCOPE not in claims["scope"].split()
                    or type(claims["exp"]) is not int or type(claims["iat"]) is not int
                    or not 0 < claims["exp"] - claims["iat"] <= 3600):
                return None
            return AccessToken(token=token, client_id=self.client, subject=self.owner,
                               resource=self.resource, scopes=[SCOPE], expires_at=claims["exp"])
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            return None


def build_server(*, source, issuer, resource, owner, client, public_key, mode):
    endpoint = urlsplit(resource)
    if (mode not in {"demo", "live"} or not owner.strip() or not client.strip()
            or endpoint.scheme != "https" or not endpoint.hostname or endpoint.username
            or endpoint.path != "/mcp" or endpoint.query or endpoint.fragment
            or not issuer.startswith("https://") or not urlsplit(issuer).hostname):
        raise ValueError("Incomplete MCP configuration")
    verifier = OwnerVerifier(issuer, resource, owner, client, public_key)
    server = FastMCP(
        "Countdays", host="127.0.0.1", port=8186, stateless_http=True,
        json_response=True, max_request_body_size=32768, token_verifier=verifier,
        auth=AuthSettings(issuer_url=issuer, resource_server_url=resource,
                          required_scopes=[SCOPE], validate_token_resource=True),
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=[endpoint.netloc],
            allowed_origins=["https://" + endpoint.netloc]),
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                              idempotentHint=True, openWorldHint=False))
    def countdays_summary() -> dict[str, object]:
        """Current UK tax year and last seven completed nights, London time. Planning only.
        Inferred IoM counts are subsets of Isle of Man totals, not independent evidence.
        Check mode and as_of before reporting. For demo, stale or failed reads, never report
        live status. Evidence follow-ups allow two clear days after return, not proof of travel.
        """
        if mode == "demo":
            return {"mode": "demo", "as_of": tax_year.london_today().isoformat(),
                    "completed": {"uk": 2, "isle_of_man": 3, "other": 1, "unassigned": 1},
                    "planned_uk": 3, "needs_review": True, "evidence_followups": 1}
        try:
            result = read_summary(source)
            if result["as_of"] == tax_year.london_today().isoformat():
                return {"mode": "live", **result}
        except Exception:
            pass  # Do not send exceptions, filesystem paths or partial results to clients.
        raise ValueError("Countdays check failed; no current summary available.")

    return server


if __name__ == "__main__":
    mode = os.environ["COUNTDAYS_MODE"]
    build_server(
        mode=mode, source=Path(os.environ["COUNTDAYS_DB"]) if mode == "live" else None,
        issuer=os.environ["COUNTDAYS_ISSUER"], resource=os.environ["COUNTDAYS_RESOURCE"],
        owner=os.environ["COUNTDAYS_OWNER"], client=os.environ["COUNTDAYS_CLIENT"],
        public_key=Path(os.environ["COUNTDAYS_PUBLIC_KEY"]).read_bytes(),
    ).run(transport="streamable-http")
