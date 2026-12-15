"""Initial Whereabouts schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-14
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "devices",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=64), nullable=False, unique=True),
        sa.Column("ha_person_entity", sa.String(length=128), nullable=True),
        sa.Column("avatar_url", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column("last_lat", sa.Float(), nullable=True),
        sa.Column("last_lon", sa.Float(), nullable=True),
        sa.Column("last_snapped_lat", sa.Float(), nullable=True),
        sa.Column("last_snapped_lon", sa.Float(), nullable=True),
        sa.Column("last_bearing", sa.Float(), nullable=True),
        sa.Column("last_road_name", sa.String(length=255), nullable=True),
        sa.Column("last_speed_mph", sa.Float(), nullable=True),
        sa.Column("last_place_name", sa.String(length=255), nullable=True),
        sa.Column("place_entered_at", sa.Integer(), nullable=True),
        sa.Column("battery_pct", sa.Float(), nullable=True),
        sa.Column("is_charging", sa.Boolean(), nullable=True),
        sa.Column("last_seen_ts", sa.Integer(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="PARKED"),
        sa.Column("speed_limit_mph", sa.Float(), nullable=True),
        sa.Column("trail_json", sa.JSON(), nullable=True),
        sa.Column("active_trip_id", sa.Integer(), nullable=True),
        sa.Column("park_anchors_json", sa.JSON(), nullable=True),
        sa.Column("last_live_match_ts", sa.Integer(), nullable=True),
    )
    op.create_table(
        "trips",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("device_id", sa.Integer(), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
        sa.Column("travel_mode", sa.String(length=16), nullable=False, server_default="auto"),
        sa.Column("started_at", sa.Integer(), nullable=True),
        sa.Column("ended_at", sa.Integer(), nullable=True),
        sa.Column("start_place", sa.String(length=255), nullable=True),
        sa.Column("end_place", sa.String(length=255), nullable=True),
        sa.Column("start_lat", sa.Float(), nullable=True),
        sa.Column("start_lon", sa.Float(), nullable=True),
        sa.Column("end_lat", sa.Float(), nullable=True),
        sa.Column("end_lon", sa.Float(), nullable=True),
        sa.Column("road_distance_m", sa.Float(), nullable=True),
        sa.Column("raw_distance_m", sa.Float(), nullable=True),
        sa.Column("total_duration_s", sa.Integer(), nullable=True),
        sa.Column("moving_duration_s", sa.Integer(), nullable=True),
        sa.Column("stopped_duration_s", sa.Integer(), nullable=True),
        sa.Column("avg_moving_mph", sa.Float(), nullable=True),
        sa.Column("max_speed_mph", sa.Float(), nullable=True),
        sa.Column("speeding_event_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("harsh_brake_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("rapid_accel_count", sa.Integer(), nullable=True, server_default="0"),
        sa.Column("matched_polyline6", sa.Text(), nullable=True),
        sa.Column("lead_in_geojson", sa.JSON(), nullable=True),
        sa.Column("lead_out_geojson", sa.JSON(), nullable=True),
        sa.Column("road_summary_json", sa.JSON(), nullable=True),
        sa.Column("match_confidence", sa.Float(), nullable=True),
    )
    op.create_index("ix_trips_device_started", "trips", ["device_id", "started_at"])
    op.create_table(
        "raw_points",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("device_id", sa.Integer(), sa.ForeignKey("devices.id"), nullable=False),
        sa.Column("ts_utc", sa.Integer(), nullable=False),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lon", sa.Float(), nullable=False),
        sa.Column("accuracy_m", sa.Float(), nullable=True),
        sa.Column("speed_mps", sa.Float(), nullable=True),
        sa.Column("bearing_deg", sa.Float(), nullable=True),
        sa.Column("altitude_m", sa.Float(), nullable=True),
        sa.Column("activity", sa.String(length=32), nullable=True),
        sa.Column("battery_pct", sa.Float(), nullable=True),
        sa.Column("is_valid", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("reject_reason", sa.String(length=32), nullable=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id"), nullable=True),
        sa.Column("speed_limit_mph", sa.Float(), nullable=True),
    )
    op.create_index("uq_raw_points_device_ts", "raw_points", ["device_id", "ts_utc"], unique=True)
    op.create_index("ix_raw_points_trip_ts", "raw_points", ["trip_id", "ts_utc"])
    op.create_table(
        "trip_edges",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("way_id", sa.String(length=64), nullable=True),
        sa.Column("road_name", sa.String(length=255), nullable=True),
        sa.Column("road_class", sa.String(length=64), nullable=True),
        sa.Column("length_m", sa.Float(), nullable=True),
        sa.Column("speed_limit_mph", sa.Float(), nullable=True),
        sa.Column("speed_limit_source", sa.String(length=16), nullable=True),
        sa.Column("avg_observed_mph", sa.Float(), nullable=True),
        sa.Column("max_observed_mph", sa.Float(), nullable=True),
        sa.Column("begin_shape_idx", sa.Integer(), nullable=True),
        sa.Column("end_shape_idx", sa.Integer(), nullable=True),
    )
    op.create_index("ix_trip_edges_trip_seq", "trip_edges", ["trip_id", "seq"])
    op.create_table(
        "driving_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id"), nullable=False),
        sa.Column("ts_utc", sa.Integer(), nullable=True),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("lat", sa.Float(), nullable=True),
        sa.Column("lon", sa.Float(), nullable=True),
        sa.Column("road_name", sa.String(length=255), nullable=True),
        sa.Column("observed_mph", sa.Float(), nullable=True),
        sa.Column("limit_mph", sa.Float(), nullable=True),
        sa.Column("accel_mps2", sa.Float(), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("severity", sa.String(length=16), nullable=True),
    )
    op.create_index("ix_driving_events_trip_ts", "driving_events", ["trip_id", "ts_utc"])
    op.create_table(
        "places",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="ha_zone"),
        sa.Column("ha_entity_id", sa.String(length=128), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lon", sa.Float(), nullable=False),
        sa.Column("radius_m", sa.Float(), nullable=True),
        sa.Column("icon", sa.String(length=128), nullable=True),
    )
    op.create_index("ix_places_ha_entity", "places", ["ha_entity_id"])


def downgrade() -> None:
    op.drop_table("places")
    op.drop_table("driving_events")
    op.drop_table("trip_edges")
    op.drop_table("raw_points")
    op.drop_table("trips")
    op.drop_table("devices")
