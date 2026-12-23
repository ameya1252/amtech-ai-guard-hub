import os
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint, create_engine, inspect, text
from sqlalchemy.orm import declarative_base, relationship, sessionmaker


Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(String(128), primary_key=True)
    email = Column(String(255), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=False)
    phone_number = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    shops = relationship("Shop", back_populates="user")
    push_tokens = relationship("PushToken", back_populates="user")


class Shop(Base):
    __tablename__ = "shops"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128), ForeignKey("users.id"), nullable=True, index=True)
    shop_name = Column(String(255), nullable=False)
    owner_name = Column(String(255), nullable=True)
    address = Column(String(1024), nullable=True)
    owner_phone = Column(String(64), nullable=True)
    owner_email = Column(String(255), nullable=True)
    auth_id = Column(String(255), nullable=True, index=True)
    armed = Column(Boolean, nullable=False, default=False, server_default="false")
    pending_command = Column(String(16), nullable=True)
    pending_command_id = Column(String(128), nullable=True)
    pending_command_created_at = Column(DateTime(timezone=True), nullable=True)
    pending_command_acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="shops")
    devices = relationship("Device", back_populates="shop")
    cameras = relationship("Camera", back_populates="shop")
    alerts = relationship("Alert", back_populates="shop")
    device_schedule = relationship("ShopDeviceSchedule", back_populates="shop", uselist=False)
    emergency_contacts = relationship("ShopEmergencyContact", back_populates="shop")


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (
        UniqueConstraint("shop_id", name="uq_devices_shop_id"),
    )

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id"), nullable=False, index=True)
    device_serial = Column(String(255), nullable=False, unique=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(32), nullable=False, default="offline")

    shop = relationship("Shop", back_populates="devices")


class CameraInventory(Base):
    __tablename__ = "camera_inventory"

    camera_serial = Column(String(255), primary_key=True)
    camera_ip = Column(String(255), nullable=False)
    camera_mac = Column(String(64), nullable=True)
    camera_username = Column(String(255), nullable=False)
    camera_password = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class Camera(Base):
    __tablename__ = "cameras"
    __table_args__ = (
        UniqueConstraint("shop_id", "slot_number", name="uq_cameras_shop_slot"),
        UniqueConstraint("camera_serial", name="uq_cameras_camera_serial"),
    )

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id"), nullable=False, index=True)
    camera_serial = Column(String(255), ForeignKey("camera_inventory.camera_serial"), nullable=False)
    slot_number = Column(Integer, nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    shop = relationship("Shop", back_populates="cameras")
    inventory = relationship("CameraInventory")


class Alert(Base):
    __tablename__ = "alerts"

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id"), nullable=False, index=True)
    event_type = Column(String(32), nullable=False)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    media_url = Column(String(2048), nullable=True)
    # Legacy compatibility column for existing Neon tables. WhatsApp sending has
    # been removed; new API responses do not expose this field.
    whatsapp_sent = Column(Boolean, nullable=False, default=False)

    shop = relationship("Shop", back_populates="alerts")


class PushToken(Base):
    __tablename__ = "push_tokens"
    __table_args__ = (
        UniqueConstraint("expo_push_token", name="uq_push_tokens_expo_push_token"),
    )

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128), ForeignKey("users.id"), nullable=False, index=True)
    expo_push_token = Column(String(255), nullable=False)
    platform = Column(String(32), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    user = relationship("User", back_populates="push_tokens")


class PasswordResetOtp(Base):
    __tablename__ = "password_reset_otps"

    id = Column(String(128), primary_key=True)
    user_id = Column(String(128), ForeignKey("users.id"), nullable=False, index=True)
    phone_number = Column(String(64), nullable=False, index=True)
    otp_hash = Column(String(128), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class ShopDeviceSchedule(Base):
    __tablename__ = "shop_device_schedules"

    shop_id = Column(String(128), ForeignKey("shops.id"), primary_key=True)
    arm_hour = Column(Integer, nullable=False, default=23, server_default="23")
    arm_minute = Column(Integer, nullable=False, default=0, server_default="0")
    disarm_hour = Column(Integer, nullable=False, default=6, server_default="6")
    disarm_minute = Column(Integer, nullable=False, default=0, server_default="0")
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    shop = relationship("Shop", back_populates="device_schedule")


class ShopEmergencyContact(Base):
    __tablename__ = "shop_emergency_contacts"
    __table_args__ = (
        UniqueConstraint("shop_id", "slot_number", name="uq_shop_emergency_contacts_shop_slot"),
    )

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id"), nullable=False, index=True)
    slot_number = Column(Integer, nullable=False)
    name = Column(String(255), nullable=True)
    phone = Column(String(64), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))

    shop = relationship("Shop", back_populates="emergency_contacts")


class Esp32Hub(Base):
    __tablename__ = "esp32_hubs"

    serial = Column(String(128), primary_key=True)
    token_hash = Column(String(64), nullable=False)
    pairing_code_hash = Column(String(64), nullable=False)
    shop_id = Column(String(128), ForeignKey("shops.id"), unique=True, nullable=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    reported_state = Column(JSON, nullable=True)


class CameraViewState(Base):
    __tablename__ = "camera_view_states"

    serial = Column(String(128), ForeignKey("esp32_hubs.serial", ondelete="CASCADE"), primary_key=True)
    camera_id = Column(Integer, primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id", ondelete="CASCADE"), nullable=False)
    revision = Column(String(32), nullable=False)
    state = Column(String(16), nullable=False)
    observed_at = Column(DateTime(timezone=True), nullable=False)
    started = Column(Boolean, nullable=False, default=False)
    open_alert_id = Column(String(128), nullable=True)


class Esp32CameraConfig(Base):
    __tablename__ = "esp32_camera_configs"

    serial = Column(String(128), ForeignKey("esp32_hubs.serial"), primary_key=True)
    revision = Column(String(32), nullable=False)
    encrypted_config = Column(String(8192), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class Esp32Command(Base):
    __tablename__ = "esp32_commands"

    id = Column(String(128), primary_key=True)
    serial = Column(String(128), ForeignKey("esp32_hubs.serial"), nullable=False, index=True)
    name = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="queued")
    reason = Column(String(512), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class Esp32EventReceipt(Base):
    __tablename__ = "esp32_event_receipts"

    id = Column(String(255), primary_key=True)
    alert_id = Column(String(128), ForeignKey("alerts.id"), nullable=False)


class AlarmPushDelivery(Base):
    """Durable, per-phone delivery; independent of the hub's event receipt."""
    __tablename__ = "alarm_push_deliveries"
    __table_args__ = (UniqueConstraint("alert_id", "token_id", name="uq_alarm_push_alert_token"),)

    id = Column(String(128), primary_key=True)
    alert_id = Column(String(128), ForeignKey("alerts.id"), nullable=False)
    token_id = Column(String(128), nullable=False)
    user_id = Column(String(128), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    lease_id = Column(String(128), nullable=True)
    ticket_id = Column(String(255), nullable=True)


class Esp32CameraAdvisoryReceipt(Base):
    __tablename__ = "esp32_camera_advisory_receipts"

    id = Column(String(255), primary_key=True)
    serial = Column(String(128), ForeignKey("esp32_hubs.serial"), nullable=False, index=True)
    camera_id = Column(Integer, nullable=False)
    alert_id = Column(String(128), ForeignKey("alerts.id"), nullable=True)
    status = Column(String(24), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    attempted_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    ticket_ids = Column(JSON, nullable=True)
    cooldown_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class EvidenceRecorder(Base):
    __tablename__ = "evidence_recorders"

    serial = Column(String(128), ForeignKey("esp32_hubs.serial"), primary_key=True)
    shop_id = Column(String(128), ForeignKey("shops.id"), nullable=False)
    token_hash = Column(String(64), nullable=False)
    enabled = Column(Boolean, nullable=False, default=False)
    camera_ids = Column(JSON, nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=True)
    cameras = Column(JSON, nullable=True)


class ActiveWeaponIncident(Base):
    __tablename__ = "active_weapon_incidents"

    serial = Column(String(128), ForeignKey("evidence_recorders.serial", ondelete="CASCADE"), primary_key=True)
    shop_id = Column(String(128), nullable=False)
    camera_id = Column(Integer, nullable=False)
    camera_revision = Column(String(128), nullable=False)
    model_sha256 = Column(String(64), nullable=False)
    detection_id = Column(String(36), nullable=False)


class ActiveCameraWeaponIncident(Base):
    __tablename__ = "active_camera_weapon_incidents"

    serial = Column(String(128), ForeignKey("evidence_recorders.serial", ondelete="CASCADE"), primary_key=True)
    camera_id = Column(Integer, primary_key=True)
    shop_id = Column(String(128), nullable=False)
    camera_revision = Column(String(128), nullable=False)
    model_sha256 = Column(String(64), nullable=False)
    detection_id = Column(String(36), nullable=False)


class HubAlarmPhoto(Base):
    """Independent of recorder leases, so an absent video recorder cannot block photos."""
    __tablename__ = 'hub_alarm_photos'
    __table_args__ = (UniqueConstraint('alert_id', 'camera_id', name='uq_hub_photo_alert_camera'),)

    id = Column(String(128), primary_key=True)
    alert_id = Column(String(128), ForeignKey('alerts.id'), nullable=False, index=True)
    serial = Column(String(128), ForeignKey('esp32_hubs.serial'), nullable=False, index=True)
    camera_id = Column(Integer, nullable=False)
    event_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    captured_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(24), nullable=False, default='pending')
    reason = Column(String(64), nullable=True)
    source_sha256 = Column(String(64), nullable=True)
    manifest = Column(JSON, nullable=True)


class AlertEvidence(Base):
    __tablename__ = "alert_evidence"
    __table_args__ = (UniqueConstraint("alert_id", "camera_id", name="uq_alert_evidence_camera"),)

    id = Column(String(128), primary_key=True)
    alert_id = Column(String(128), ForeignKey("alerts.id"), nullable=False, index=True)
    serial = Column(String(128), ForeignKey("esp32_hubs.serial"), nullable=False, index=True)
    camera_id = Column(Integer, nullable=False)
    status = Column(String(24), nullable=False, default="pending")
    event_at = Column(DateTime(timezone=True), nullable=False)
    trigger_time_known = Column(Boolean, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    lease_id = Column(String(128), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    manifest = Column(JSON, nullable=True)
    reason = Column(String(64), nullable=True)


def database_url():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is required")
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    return url


def engine_kwargs(url):
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite:"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return kwargs


_database_url = database_url()
engine = create_engine(_database_url, **engine_kwargs(_database_url))
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def init_db():
    Base.metadata.create_all(bind=engine)
    run_migrations()
    seed_camera_inventory()


def camera_inventory_seed_rows():
    raw_seed = os.getenv("AMTECH_CAMERA_INVENTORY", "").strip()
    if raw_seed:
        rows = []
        for entry in raw_seed.split(";"):
            parts = [part.strip() for part in entry.split(",")]
            if len(parts) not in (4, 5) or not all(parts[:4]):
                print(f"Skipping invalid AMTECH_CAMERA_INVENTORY entry: {entry}", flush=True)
                continue
            rows.append({
                "camera_serial": parts[0].upper(),
                "camera_ip": parts[1],
                "camera_username": parts[2],
                "camera_password": parts[3],
                "camera_mac": parts[4].lower() if len(parts) == 5 and parts[4] else None,
            })
        return rows

    return [
        {
            "camera_serial": os.getenv("AMTECH_CAMERA_1_SERIAL", "CAM-0001").upper(),
            "camera_ip": os.getenv("AMTECH_CAMERA_1_IP", "192.168.0.4"),
            "camera_username": os.getenv("AMTECH_CAMERA_1_USERNAME", "Amtech"),
            "camera_password": os.getenv("AMTECH_CAMERA_1_PASSWORD", "Amtech123"),
            "camera_mac": os.getenv("AMTECH_CAMERA_1_MAC") or None,
        },
        {
            "camera_serial": os.getenv("AMTECH_CAMERA_2_SERIAL", "CAM-0002").upper(),
            "camera_ip": os.getenv("AMTECH_CAMERA_2_IP", "192.168.0.7"),
            "camera_username": os.getenv("AMTECH_CAMERA_2_USERNAME", "Amtech1"),
            "camera_password": os.getenv("AMTECH_CAMERA_2_PASSWORD", "Amtech1234"),
            "camera_mac": os.getenv("AMTECH_CAMERA_2_MAC") or None,
        },
    ]


def seed_camera_inventory():
    rows = camera_inventory_seed_rows()
    if not rows:
        return

    with engine.begin() as connection:
        for row in rows:
            existing = connection.execute(
                text("SELECT camera_serial, camera_mac FROM camera_inventory WHERE camera_serial = :camera_serial"),
                {"camera_serial": row["camera_serial"]},
            ).first()
            if existing is not None:
                if row.get("camera_mac") and not existing.camera_mac:
                    connection.execute(
                        text(
                            "UPDATE camera_inventory "
                            "SET camera_mac = :camera_mac "
                            "WHERE camera_serial = :camera_serial"
                        ),
                        {
                            "camera_serial": row["camera_serial"],
                            "camera_mac": row["camera_mac"],
                        },
                    )
                continue

            connection.execute(
                text(
                    "INSERT INTO camera_inventory "
                    "(camera_serial, camera_ip, camera_mac, camera_username, camera_password, created_at) "
                    "VALUES (:camera_serial, :camera_ip, :camera_mac, :camera_username, :camera_password, :created_at)"
                ),
                {
                    **row,
                    "created_at": datetime.now(timezone.utc),
                },
            )


def run_migrations():
    inspector = inspect(engine)
    shop_columns = {column["name"] for column in inspector.get_columns("shops")}
    alert_columns = {column["name"] for column in inspector.get_columns("alerts")}
    camera_inventory_columns = {column["name"] for column in inspector.get_columns("camera_inventory")}
    table_additions = {
        'esp32_shop_features': {
            'disarm_time': 'VARCHAR(5)', 'next_disarm_at': 'TIMESTAMP WITH TIME ZONE', 'paired_arm_id': 'VARCHAR(128)',
            'hours_policy': 'JSON', 'hours_policy_since': 'TIMESTAMP WITH TIME ZONE',
            'disarm_after_rearm': 'BOOLEAN NOT NULL DEFAULT FALSE',
        },
        'esp32_scheduled_arm_attempts': {
            'action': "VARCHAR(8) NOT NULL DEFAULT 'arm'", 'paired_arm_id': 'VARCHAR(128)',
            'expected_arm_session': 'BIGINT', 'expected_boot_id': 'VARCHAR(128)',
        },
        'alert_evidence': {'trigger_time_known': 'BOOLEAN'},
    }
    with engine.begin() as connection:
        for table, additions in table_additions.items():
            if not inspector.has_table(table):
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for column, sql_type in additions.items():
                if column not in existing:
                    if engine.dialect.name == 'postgresql':
                        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}"))
                    else:
                        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
        if inspector.has_table('esp32_shop_features'):
            connection.execute(text("CREATE INDEX IF NOT EXISTS ix_esp32_shop_features_next_disarm_at "
                                    "ON esp32_shop_features (next_disarm_at)"))
        connection.execute(text("CREATE INDEX IF NOT EXISTS ix_alerts_shop_timestamp_id "
                                "ON alerts (shop_id, timestamp DESC, id DESC)"))
        connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_devices_shop_id ON devices (shop_id)"))
        connection.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_cameras_camera_serial ON cameras (camera_serial)"))

        if "armed" not in shop_columns:
            default_value = "0" if _database_url.startswith("sqlite:") else "false"
            connection.execute(text(f"ALTER TABLE shops ADD COLUMN armed BOOLEAN NOT NULL DEFAULT {default_value}"))

        if "user_id" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN user_id VARCHAR(128)"))

        if "owner_name" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN owner_name VARCHAR(255)"))

        if "address" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN address VARCHAR(1024)"))

        if "pending_command" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN pending_command VARCHAR(16)"))

        if "pending_command_id" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN pending_command_id VARCHAR(128)"))

        if "pending_command_created_at" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN pending_command_created_at TIMESTAMP"))

        if "pending_command_acknowledged_at" not in shop_columns:
            connection.execute(text("ALTER TABLE shops ADD COLUMN pending_command_acknowledged_at TIMESTAMP"))

        if "media_url" not in alert_columns:
            connection.execute(text("ALTER TABLE alerts ADD COLUMN media_url VARCHAR(2048)"))

        if "camera_mac" not in camera_inventory_columns:
            connection.execute(text("ALTER TABLE camera_inventory ADD COLUMN camera_mac VARCHAR(64)"))


def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class Esp32ContactConfig(Base):
    __tablename__ = 'esp32_contact_configs'
    serial = Column(String(128), ForeignKey('esp32_hubs.serial'), primary_key=True)
    revision = Column(String(32), nullable=False)
    contacts = Column(JSON, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class TechnicianSiteAccess(Base):
    __tablename__ = 'technician_site_access'
    shop_id = Column(String(128), ForeignKey('shops.id'), primary_key=True)
    user_id = Column(String(128), ForeignKey('users.id'), primary_key=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    granted_by = Column(String(255), nullable=False)


class Esp32PrimaryCameraConfig(Base):
    __tablename__ = 'esp32_primary_camera_configs'
    serial = Column(String(128), ForeignKey('esp32_hubs.serial'), primary_key=True)
    revision = Column(String(32), nullable=False)
    encrypted_config = Column(String(8192), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
