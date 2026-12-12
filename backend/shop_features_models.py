from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, JSON, String, false
from database import Base


class ShopFeatures(Base):
    __tablename__ = 'esp32_shop_features'

    shop_id = Column(String(128), ForeignKey('shops.id', ondelete='CASCADE'), primary_key=True)
    owner_id = Column(String(128), nullable=False)
    revision = Column(Integer, nullable=False)
    timezone_name = Column(String(64), nullable=False)
    arm_time = Column(String(5), nullable=False)
    weekdays = Column(JSON, nullable=False)
    exceptions = Column(JSON, nullable=False)
    schedule_enabled = Column(Boolean, nullable=False)
    hours_enabled = Column(Boolean, nullable=False)
    shutters = Column(JSON, nullable=False)
    hours_since = Column(DateTime(timezone=True))
    hours_policy = Column(JSON(none_as_null=True))
    hours_policy_since = Column(DateTime(timezone=True))
    next_arm_at = Column(DateTime(timezone=True), index=True)
    disarm_time = Column(String(5))
    disarm_after_rearm = Column(Boolean, nullable=False, default=False, server_default=false())
    next_disarm_at = Column(DateTime(timezone=True), index=True)
    paired_arm_id = Column(String(128))


class ScheduledArmAttempt(Base):
    __tablename__ = 'esp32_scheduled_arm_attempts'

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey('shops.id', ondelete='CASCADE'), index=True, nullable=False)
    owner_id = Column(String(128), nullable=False)
    due_at = Column(DateTime(timezone=True), index=True, nullable=False)
    command_id = Column(String(128), ForeignKey('esp32_commands.id'), unique=True)
    outcome = Column(String(24), nullable=False, index=True)
    reason = Column(String(512))
    action = Column(String(8), nullable=False, default='arm', server_default='arm')
    paired_arm_id = Column(String(128))
    expected_arm_session = Column(BigInteger)
    expected_boot_id = Column(String(128))


class ShopHoursSpan(Base):
    __tablename__ = 'esp32_shop_hours_spans'

    id = Column(String(128), primary_key=True)
    shop_id = Column(String(128), ForeignKey('shops.id', ondelete='CASCADE'), index=True, nullable=False)
    owner_id = Column(String(128), nullable=False)
    start = Column(DateTime(timezone=True), index=True, nullable=False)
    end = Column(DateTime(timezone=True), nullable=False)
    shutter_state = Column(String(8), nullable=False)
    armed = Column(Boolean, nullable=False)
