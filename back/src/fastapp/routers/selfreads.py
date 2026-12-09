"""fastapp self-scoped reads — /users/me + /zones (strangler group F5-reads).

Byte-parity port of two django-ninja routers:

  * ``apps/users/router_admin.py``      — GET/PATCH ``/users/me``
  * ``apps/irrigation/router_reads.py`` — GET ``/zones`` + GET
    ``/zones/{zone_id}/active-graph``

Read-only + owner-scoped (the PATCH is a self-write of the caller's own
language). Data access is SQLAlchemy via agri-core's session (no Django ORM):
the user row, zones, and ActiveGraph come from ``agri.db``.

Parity contract (matched against the Django originals):

  * GET /users/me          → ``{"username", "preferred_language", "notify_every"}``
  * PATCH /users/me        → same shape; invalid language →
    ``{"preferred_language": "Must be 'fr' or 'ar'."}`` @ 400 (a bare field
    map, NOT the ``{"detail": ...}`` envelope).
  * GET /zones             → ``[{"id", "name"}, ...]``
  * GET /zones/{id}/active-graph → ``model_to_dict(ActiveGraph)`` minus ``id``
    (keys ``user``/``zone`` carry the FK ids, then every ``*_status`` boolean
    in the Django model's field-declaration order), 404
    ``{"detail": "ActiveGraph not found."}`` on miss/foreign zone.

Technician (scoped read-only) callers are resolved through the same
``resolve_read_scope`` logic as the Django side — ported here so a cutover
keeps parity for them too. The technician grant tables are unmanaged in Django
(``analytics_techniciangrant`` / ``analytics_technicianzonegrant``) and have no
agri.db ORM model, so they're read with parameterised raw SQL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from agri.core.database import session_scope
from agri.db.analytics import AnalyticsActivegraph, AnalyticsZone
from agri.db.users import CustomUserCustomuser
from fastapp.auth import AuthedUser, get_current_user
from fastapp.json import DjangoStyleJSONResponse
from fastapp.passwords import make_password, validate_password, verify_password
from fastapp.schema_compat import device_coordinates_available

router = APIRouter(tags=["self"])

# CustomUser.LANGUAGE_CHOICES keys, verbatim (apps/users/models.py).
_LANGUAGE_CHOICES = {"fr", "ar"}

# Basic e-mail shape check. Kept as a plain-python reproduction (never imports
# Django at runtime, mirroring fastapp.passwords) so the sidecar stays
# Django-free; the rejection message string matches Django's EmailField
# ("Enter a valid email address.") for cross-surface parity.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# CustomUser.phone_number is a CharField(max_length=15); enforce a basic
# length window so obviously-bad values are rejected before the DB write.
_PHONE_MIN_LEN = 6
_PHONE_MAX_LEN = 15


def _serialize_me(row: CustomUserCustomuser) -> dict[str, object]:
    """The /users/me profile shape. ``first_name``/``last_name`` are the wire
    names for the model's ``firstname``/``lastname`` columns."""
    return {
        "username": row.username,
        "preferred_language": row.preferred_language,
        "notify_every": row.notify_every,
        "email": row.email,
        "phone_number": row.phone_number,
        "first_name": row.firstname,
        "last_name": row.lastname,
        # RBAC tier (#444) — the frontend uses it to show/hide edit/delete
        # affordances. Falls back to the safest floor if the column is null.
        "access_level": getattr(row, "access_level", None) or "monitor",
        # The admin console's staff guard reads these; without them every
        # staff login was bounced to /admin/login?reason=no-access.
        "is_staff": bool(row.is_staff),
        "is_superuser": bool(row.is_superuser),
    }


# ActiveGraph status fields in the Django model's field-declaration order — the
# order ``model_to_dict`` emits them (``apps/irrigation/models.py``). Byte
# parity depends on this exact sequence; SQLAlchemy's column order differs.
_ACTIVE_GRAPH_STATUS_KEYS = (
    "soil_irrigation_status",
    "soil_ph_status",
    "soil_conductivity_status",
    "soil_moisture_status",
    "soil_temperature_status",
    "et0_status",
    "wind_speed_status",
    "wind_direction_status",
    "solar_radiation_status",
    "temperature_humidity_weather_status",
    "precipitation_humidity_rate_status",
    "pluviometry_status",
    "data_table_status",
    "wind_radar_status",
    "cumulative_precipitation_status",
    "precipitation_rate_status",
    "weather_temperature_humidity_status",
    "water_flow_status",
    "water_pressure_status",
    "water_ph_status",
    "water_ec_status",
    "water_level_status",
    "forage_level_status",
    "leaf_sensor_status",
    "fruit_size_status",
    "large_fruit_diameter_status",
    "npk_status",
    "electricity_consumption_status",
)


# ---------------------------------------------------------------------------
# Read-scope resolution (port of agriapi.api.scope.resolve_read_scope)
# ---------------------------------------------------------------------------


@dataclass
class _ReadScope:
    owner_id: int
    # None  -> all of the owner's zones (regular user)
    # set() -> a specific subset (technician); empty set = nothing visible
    zone_ids: set[int] | None
    allowed_graphs_by_zone: dict[int, set[str]] = field(default_factory=dict)
    is_read_only: bool = False

    def zone_allowed(self, zone_id: int | None) -> bool:
        if self.zone_ids is None:
            return True
        if zone_id is None:
            return False
        return zone_id in self.zone_ids

    def graph_allowed(self, zone_id: int | None, status_key: str) -> bool:
        if self.zone_ids is None:
            return True
        if zone_id is None:
            return False
        allowed = self.allowed_graphs_by_zone.get(zone_id)
        return bool(allowed) and status_key in allowed


def _resolve_read_scope(session: Session, user: CustomUserCustomuser) -> _ReadScope:
    """Resolve the caller's data scope. Mirrors ``resolve_read_scope``: regular
    users get an unrestricted scope over their own id; technicians get the
    owner's rows narrowed to the granted zones + per-zone graph whitelist."""
    if not user.is_technician:
        return _ReadScope(owner_id=user.id, zone_ids=None, is_read_only=False)

    # Technician: latest active grant (order by -id), then its per-zone scope.
    grant = session.execute(
        text(
            "SELECT id, owner_id FROM analytics_techniciangrant "
            "WHERE technician_id = :tid AND is_active = true "
            "ORDER BY id DESC LIMIT 1"
        ),
        {"tid": user.id},
    ).first()
    if grant is None:
        return _ReadScope(owner_id=user.id, zone_ids=set(), is_read_only=True)

    zone_ids: set[int] = set()
    allowed: dict[int, set[str]] = {}
    rows = session.execute(
        text(
            "SELECT zone_id, allowed_graphs FROM analytics_technicianzonegrant "
            "WHERE grant_id = :gid"
        ),
        {"gid": grant.id},
    )
    for zg in rows:
        zone_ids.add(zg.zone_id)
        allowed[zg.zone_id] = set(zg.allowed_graphs or [])

    return _ReadScope(
        owner_id=grant.owner_id,
        zone_ids=zone_ids,
        allowed_graphs_by_zone=allowed,
        is_read_only=True,
    )


def read_scope_for(session: Session, user_id: int) -> _ReadScope:
    """``_resolve_read_scope`` from a JWT user id (loads the user row)."""
    row = session.get(CustomUserCustomuser, user_id)
    if row is None:  # pragma: no cover - a JWT for a deleted user
        return _ReadScope(owner_id=user_id, zone_ids=None)
    return _resolve_read_scope(session, row)


# ---------------------------------------------------------------------------
# /users/me
# ---------------------------------------------------------------------------


class MePreferencesIn(BaseModel):
    preferred_language: str | None = None
    email: str | None = None
    phone_number: str | None = None
    first_name: str | None = None
    last_name: str | None = None


class MeChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


@router.get("/users/me", summary="Caller's profile (identity)")
def get_me(user: AuthedUser = Depends(get_current_user)):
    with session_scope() as session:
        row = session.get(CustomUserCustomuser, user.id)
        return _serialize_me(row)


@router.patch("/users/me", summary="Caller updates their own profile")
def patch_me(
    payload: MePreferencesIn,
    user: AuthedUser = Depends(get_current_user),
):
    lang = payload.preferred_language
    # Validate everything BEFORE touching the DB — a rejection returns a bare
    # field map (NOT the {"detail": ...} envelope), matching ninja's
    # Response({"<field>": ...}, status=400).
    if lang is not None and lang not in _LANGUAGE_CHOICES:
        return DjangoStyleJSONResponse(
            {"preferred_language": "Must be 'fr' or 'ar'."}, status_code=400
        )
    if payload.email is not None and not _EMAIL_RE.match(payload.email):
        return DjangoStyleJSONResponse(
            {"email": "Enter a valid email address."}, status_code=400
        )
    if payload.phone_number is not None:
        phone = payload.phone_number.strip()
        if not (_PHONE_MIN_LEN <= len(phone) <= _PHONE_MAX_LEN):
            return DjangoStyleJSONResponse(
                {"phone_number": "Enter a valid phone number."}, status_code=400
            )
    with session_scope(commit=True) as session:
        row = session.get(CustomUserCustomuser, user.id)
        # Uniqueness is enforced against committed rows (another user already
        # owning the address), mirroring the model's unique=True on email.
        if payload.email is not None and payload.email != row.email:
            clash = session.execute(
                select(CustomUserCustomuser.id).where(
                    func.lower(CustomUserCustomuser.email) == payload.email.lower(),
                    CustomUserCustomuser.id != row.id,
                )
            ).first()
            if clash is not None:
                return DjangoStyleJSONResponse(
                    {"email": "This email is already in use."}, status_code=400
                )
        if lang is not None:
            row.preferred_language = lang
        if payload.email is not None:
            row.email = payload.email
        if payload.phone_number is not None:
            row.phone_number = payload.phone_number
        if payload.first_name is not None:
            row.firstname = payload.first_name
        if payload.last_name is not None:
            row.lastname = payload.last_name
        session.flush()
        return _serialize_me(row)


@router.post("/users/me/change-password", summary="Caller changes their password")
def change_password_me(
    payload: MeChangePasswordIn,
    user: AuthedUser = Depends(get_current_user),
):
    with session_scope(commit=True) as session:
        row = session.get(CustomUserCustomuser, user.id)
        # Verify the current password against the stored Django pbkdf2 hash
        # (fastapp.passwords.verify_password == Django check_password).
        if not verify_password(payload.current_password, row.password):
            return DjangoStyleJSONResponse(
                {"current_password": "Current password is incorrect."}, status_code=400
            )
        # Reuse the Django-compatible validators (min length 8 + common +
        # numeric), returning the same message list the admin reset does.
        pw_errors = validate_password(payload.new_password)
        if pw_errors:
            return DjangoStyleJSONResponse({"new_password": pw_errors}, status_code=400)
        row.password = make_password(payload.new_password)
        session.flush()
        return {"detail": "Password updated."}


# ---------------------------------------------------------------------------
# /zones
# ---------------------------------------------------------------------------


@router.get("/zones", summary="Caller's zones (id + name)")
def list_my_zones(user: AuthedUser = Depends(get_current_user)):
    with session_scope() as session:
        row = session.get(CustomUserCustomuser, user.id)
        scope = _resolve_read_scope(session, row)
        stmt = select(AnalyticsZone).where(AnalyticsZone.user_id == scope.owner_id)
        if scope.zone_ids is not None:
            stmt = stmt.where(AnalyticsZone.id.in_(scope.zone_ids))
        zones = session.execute(stmt).scalars().all()
        return [
            {
                "id": z.id,
                "name": z.name,
                "sector_id": z.sector_id,
                "sector_name": z.sector.name if z.sector else None,
                # Basin geometry (nullable; only set for level-sensor zones).
                "basin_max_depth_m": getattr(z, "basin_max_depth_m", None),
                "basin_area_m2": getattr(z, "basin_area_m2", None),
                "sensor_mount_offset_m": getattr(z, "sensor_mount_offset_m", None),
                "basin_length_m": getattr(z, "basin_length_m", None),
                "basin_width_m": getattr(z, "basin_width_m", None),
                "basin_height_m": getattr(z, "basin_height_m", None),
                # Borehole (forage) cylinder geometry + thresholds.
                "forage_diameter_m": getattr(z, "forage_diameter_m", None),
                "forage_total_depth_m": getattr(z, "forage_total_depth_m", None),
                "forage_high_m": getattr(z, "forage_high_m", None),
                "forage_low_m": getattr(z, "forage_low_m", None),
            }
            for z in zones
        ]


@router.get(
    "/my-devices",
    summary="Caller's own active devices (id, name, GPS position)",
)
def list_my_devices(user: AuthedUser = Depends(get_current_user)):
    """The caller's registered devices with their GPS coordinates, so the farmer
    map can plot each sensor at its real location. Read-only + owner-scoped (a
    technician sees only devices in the zones granted to them). Raw SQL for the
    ``latitude``/``longitude`` columns (added in agri-db 0.16.0)."""
    with session_scope() as session:
        row = session.get(CustomUserCustomuser, user.id)
        scope = _resolve_read_scope(session, row)
        if scope.zone_ids is not None and not scope.zone_ids:
            return []
        # COMPAT SHIM (#436) — the agri-db migration adding the coordinate
        # columns is held, so naming them unconditionally kills the whole map
        # endpoint with UndefinedColumn. Select them only when they exist; the
        # response keeps its shape either way (null = no pin, today's truth).
        # Delete with fastapp.schema_compat once the migration is applied.
        has_coordinates = device_coordinates_available(session)
        coordinate_columns = ", latitude, longitude" if has_coordinates else ""
        rows = session.execute(
            text(
                f"SELECT id, device_type, serial, name, zone_id{coordinate_columns} "
                "FROM analytics_device "
                "WHERE user_id = :owner AND is_active = true ORDER BY id"
            ),
            {"owner": scope.owner_id},
        ).all()
        return [
            {
                "id": r.id,
                "device_type": r.device_type,
                "serial": r.serial,
                "name": r.name,
                "zone": r.zone_id,
                "latitude": getattr(r, "latitude", None),
                "longitude": getattr(r, "longitude", None),
            }
            for r in rows
            # Technicians only see devices in their granted zones.
            if scope.zone_ids is None or r.zone_id in scope.zone_ids
        ]


@router.get(
    "/zones/{zone_id}/active-graph",
    summary="Caller's ActiveGraph config for one zone",
)
def get_my_active_graph(zone_id: int, user: AuthedUser = Depends(get_current_user)):
    with session_scope() as session:
        row = session.get(CustomUserCustomuser, user.id)
        scope = _resolve_read_scope(session, row)
        if not scope.zone_allowed(zone_id):
            return DjangoStyleJSONResponse(
                {"detail": "ActiveGraph not found."}, status_code=404
            )
        ag = (
            session.execute(
                select(AnalyticsActivegraph)
                .where(
                    AnalyticsActivegraph.user_id == scope.owner_id,
                    AnalyticsActivegraph.zone_id == zone_id,
                )
                .order_by(AnalyticsActivegraph.id)
                .limit(1)
            )
            .scalars()
            .first()
        )
        if ag is None:
            return DjangoStyleJSONResponse(
                {"detail": "ActiveGraph not found."}, status_code=404
            )
        # model_to_dict(ag) minus id: the FK fields keep their name (value =
        # the related pk), then the status booleans in declaration order.
        d: dict[str, object] = {"user": ag.user_id, "zone": ag.zone_id}
        for key in _ACTIVE_GRAPH_STATUS_KEYS:
            d[key] = getattr(ag, key)
        if scope.is_read_only:
            # Mask any graph the technician isn't granted for this zone.
            for key in list(d.keys()):
                if key.endswith("_status") and not scope.graph_allowed(zone_id, key):
                    d[key] = False
        return d
