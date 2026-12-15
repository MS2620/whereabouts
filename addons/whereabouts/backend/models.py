"""SQLAlchemy ORM models for the Whereabouts SQLite database (plan p8 schema)."""
from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class Device(Base):
    __tablename__ = "devices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False, unique=True)
    ha_person_entity = Column(String(128), nullable=True)
    avatar_url = Column(Text, nullable=True)
    token_hash = Column(String(128), nullable=False)

    last_lat = Column(Float, nullable=True)
    last_lon = Column(Float, nullable=True)
    last_snapped_lat = Column(Float, nullable=True)
    last_snapped_lon = Column(Float, nullable=True)
    last_bearing = Column(Float, nullable=True)
    last_road_name = Column(String(255), nullable=True)
    last_speed_mph = Column(Float, nullable=True)
    last_place_name = Column(String(255), nullable=True)
    place_entered_at = Column(Integer, nullable=True)
    battery_pct = Column(Float, nullable=True)
    is_charging = Column(Boolean, nullable=True)
    last_seen_ts = Column(Integer, nullable=True)
    state = Column(String(16), nullable=False, default="PARKED")

    # Extensions required by the live UI / state machine.
    speed_limit_mph = Column(Float, nullable=True)
    trail_json = Column(JSON, nullable=True)
    active_trip_id = Column(Integer, nullable=True)
    park_anchors_json = Column(JSON, nullable=True)
    # Last road-aligned trail time (UTC seconds) used for throttled live matching.
    last_live_match_ts = Column(Integer, nullable=True)


class RawPoint(Base):
    __tablename__ = "raw_points"

    id = Column(Integer, primary_key=True, autoincrement=True)
    device_id = Column(Integer, ForeignKey("devices.id"), nullable=False)
    ts_utc = Column(Integer, nullable=False)
    lat = Column(Float, nullable=False)
    lon = Column(Float, nullable=False)
    accuracy_m = Column(Float, nullable=True)
    speed_mps = Column(Float, nullable=True)
    bearing_deg = Column(Float, nullable=True)
    altitude_m = Column(Float, nullable=True)
    activity = Column(String(32), nullable=True)
    battery_pct = Column(Float, nullable=True)
    is_valid = Column(Boolean, nullable=False, default=True)
    reject_reason = Column(String(32), nullable=True)
    trip_id = Column(Integer, ForeignKey("trips.id"), nullable=True)
    speed_limit_mph = Column(Float, nullable=True)

    __table_args__ = (
        Index("uq_raw_points_device_ts", "device_id", "ts_utc", unique=True),
        Index("ix_raw_points_trip_ts", "trip_id", "ts_utc"),
    )


class Trip(Base):
    __tablename__ = "trips"

    id = Column(Integer, primary_key=True, autoincrement=True)
    device_id = Column(Integer, ForeignKey("devices.id"), nullable=False)
    status = Column(String(16), nullable=False, default="active")  # active|finalising|completed|match_failed
    travel_mode = Column(String(16), nullable=False, default="auto")  # auto|bicycle|pedestrian
    started_at = Column(Integer, nullable=True)
    ended_at = Column(Integer, nullable=True)
    start_place = Column(String(255), nullable=True)
    end_place = Column(String(255), nullable=True)
    start_lat = Column(Float, nullable=True)
    start_lon = Column(Float, nullable=True)
    end_lat = Column(Float, nullable=True)
    end_lon = Column(Float, nullable=True)
    road_distance_m = Column(Float, nullable=True)
    raw_distance_m = Column(Float, nullable=True)
    total_duration_s = Column(Integer, nullable=True)
    moving_duration_s = Column(Integer, nullable=True)
    stopped_duration_s = Column(Integer, nullable=True)
    avg_moving_mph = Column(Float, nullable=True)
    max_speed_mph = Column(Float, nullable=True)
    speeding_event_count = Column(Integer, nullable=True, default=0)
    harsh_brake_count = Column(Integer, nullable=True, default=0)
    rapid_accel_count = Column(Integer, nullable=True, default=0)
    matched_polyline6 = Column(Text, nullable=True)
    lead_in_geojson = Column(JSON, nullable=True)
    lead_out_geojson = Column(JSON, nullable=True)
    road_summary_json = Column(JSON, nullable=True)
    match_confidence = Column(Float, nullable=True)

    __table_args__ = (
        Index("ix_trips_device_started", "device_id", "started_at"),
    )


class TripEdge(Base):
    __tablename__ = "trip_edges"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trip_id = Column(Integer, ForeignKey("trips.id"), nullable=False)
    seq = Column(Integer, nullable=False, default=0)
    way_id = Column(String(64), nullable=True)
    road_name = Column(String(255), nullable=True)
    road_class = Column(String(64), nullable=True)
    length_m = Column(Float, nullable=True)
    speed_limit_mph = Column(Float, nullable=True)
    speed_limit_source = Column(String(16), nullable=True)  # posted|inferred
    avg_observed_mph = Column(Float, nullable=True)
    max_observed_mph = Column(Float, nullable=True)
    begin_shape_idx = Column(Integer, nullable=True)
    end_shape_idx = Column(Integer, nullable=True)

    __table_args__ = (Index("ix_trip_edges_trip_seq", "trip_id", "seq"),)


class DrivingEvent(Base):
    __tablename__ = "driving_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    trip_id = Column(Integer, ForeignKey("trips.id"), nullable=False)
    ts_utc = Column(Integer, nullable=True)
    event_type = Column(String(16), nullable=False)  # speeding|harsh_brake|rapid_accel
    lat = Column(Float, nullable=True)
    lon = Column(Float, nullable=True)
    road_name = Column(String(255), nullable=True)
    observed_mph = Column(Float, nullable=True)
    limit_mph = Column(Float, nullable=True)
    accel_mps2 = Column(Float, nullable=True)
    duration_s = Column(Float, nullable=True)
    severity = Column(String(16), nullable=True)

    __table_args__ = (Index("ix_driving_events_trip_ts", "trip_id", "ts_utc"),)


class Place(Base):
    __tablename__ = "places"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String(16), nullable=False, default="ha_zone")  # ha_zone|custom
    ha_entity_id = Column(String(128), nullable=True)
    name = Column(String(255), nullable=False)
    lat = Column(Float, nullable=False)
    lon = Column(Float, nullable=False)
    radius_m = Column(Float, nullable=True)
    icon = Column(String(128), nullable=True)

    __table_args__ = (Index("ix_places_ha_entity", "ha_entity_id"),)
