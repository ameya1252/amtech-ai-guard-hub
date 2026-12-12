"""Owner-configured ESP32 schedules and observed shutter hours."""
import hashlib
import logging
import os
import re
import threading
from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import jsonify, request

from alarm_push import enqueue_alarm_pushes, wake_alarm_pushes
from database import Alert, Esp32Command, Esp32Hub, SessionLocal, Shop
from esp32_api import ACTIVE, expire_commands, heartbeat_timeout, hub_for_shop, utc
from shop_features_models import ScheduledArmAttempt, ShopFeatures, ShopHoursSpan

LOG = logging.getLogger(__name__)
DELIVERY_WINDOW = timedelta(seconds=30)
HISTORY_CHUNK = timedelta(minutes=5)
HISTORY_RETENTION = timedelta(days=400)
CHECKPOINT = '_hours_checkpoint'
SCHEDULED_ARM = '_schedule_arm_command'
NORMAL_ARM_STARTED = '_normal_arm_started_at'
ALREADY_DISARMED = 'The hub was already disarmed.'


def now_utc():
    return datetime.now(timezone.utc)


def iso(value):
    return utc(value).isoformat() if value else None


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Use dates in YYYY-MM-DD format.')
    return date.fromisoformat(value)


def parse_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value):
        raise ValueError('Use 24-hour time in HH:MM format.')
    return time.fromisoformat(value)


def validate_settings(payload):
    if not isinstance(payload, dict):
        raise ValueError('Provide shop settings.')
    zone = payload.get('timezone')
    if not isinstance(zone, str) or not 1 <= len(zone) <= 64 or zone.startswith(('right/', 'posix/')):
        raise ValueError('Choose a valid site timezone, such as Asia/Kolkata.')
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError('Choose a valid site timezone, such as Asia/Kolkata.') from exc
    schedule = payload.get('schedule_enabled')
    hours = payload.get('hours_enabled')
    revision = payload.get('revision')
    if type(schedule) is not bool or type(hours) is not bool or type(revision) is not int:
        raise ValueError('Invalid settings or revision.')
    arm_time = parse_time(payload.get('arm_time')).strftime('%H:%M')
    days = payload.get('weekdays')
    if not isinstance(days, list) or len(days) > 7 or any(type(d) is not int or not 0 <= d <= 6 for d in days):
        raise ValueError('Choose valid days of the week.')
    if len(set(days)) != len(days) or (schedule and not days):
        raise ValueError('Choose at least one scheduled day and avoid duplicates.')
    shutters = payload.get('shutters')
    if not isinstance(shutters, list) or len(shutters) > 2 or any(type(s) is not int or s not in (1, 2) for s in shutters):
        raise ValueError('Choose Shutter 1 or Shutter 2.')
    if len(set(shutters)) != len(shutters) or (hours and not shutters):
        raise ValueError('Choose at least one shop shutter and avoid duplicates.')
    exceptions = payload.get('exceptions')
    if not isinstance(exceptions, dict) or len(exceptions) > 32:
        raise ValueError('Use up to 32 date exceptions.')
    for day, override in exceptions.items():
        parse_date(day)
        if override is not None:
            parse_time(override)
    disarm_time = payload.get('disarm_time')
    after_rearm = payload.get('disarm_after_rearm', False)
    if type(after_rearm) is not bool:
        raise ValueError('Invalid scheduled disarm policy.')
    if disarm_time is not None:
        disarm_time = parse_time(disarm_time).strftime('%H:%M')
        if disarm_time == arm_time or disarm_time in exceptions.values():
            raise ValueError('Arm and disarm times must differ.')
    hours_policy = validate_hours_policy(payload.get('hours_policy'))
    if hours_policy and hours_policy['notify'] and not hours:
        raise ValueError('Enable shutter tracking before enabling shop-hours notices.')
    return dict(timezone_name=zone, arm_time=arm_time, disarm_time=disarm_time, weekdays=sorted(days), exceptions=exceptions,
                hours_policy=hours_policy, disarm_after_rearm=bool(disarm_time and after_rearm),
                schedule_enabled=schedule, hours_enabled=hours, shutters=sorted(shutters))


def validate_hours_policy(policy):
    if policy is None:
        return None
    if not isinstance(policy, dict) or type(policy.get('notify')) is not bool:
        raise ValueError('Choose whether to send shop-hours notices.')
    grace = policy.get('grace_minutes')
    if type(grace) is not int or not 0 <= grace <= 120:
        raise ValueError('Use a grace period between 0 and 120 minutes.')
    weekly, dates = policy.get('weekdays'), policy.get('dates')
    if (not isinstance(weekly, dict) or any(key not in '0123456' or len(key) != 1 for key in weekly)
            or not isinstance(dates, dict) or len(dates) > 32):
        raise ValueError('Choose weekdays and up to 32 holiday overrides.')

    def window(value):
        if not isinstance(value, dict):
            raise ValueError('Provide an opening and closing time.')
        opens = parse_time(value.get('open'))
        closes = parse_time(value.get('close'))
        if opens >= closes:
            raise ValueError('Choose a closing time later on the same day.')
        return {'open': opens.strftime('%H:%M'), 'close': closes.strftime('%H:%M')}

    normalized_dates = {}
    for key, value in dates.items():
        parse_date(key)
        normalized_dates[key] = window(value) if value is not None else None
    if policy['notify'] and not weekly and not any(normalized_dates.values()):
        raise ValueError('Set expected opening and closing hours before enabling notices.')
    return dict(notify=policy['notify'], grace_minutes=grace,
                weekdays={key: window(value) for key, value in weekly.items()}, dates=normalized_dates)


def next_occurrence(config, after):
    if not config.schedule_enabled:
        return None
    zone = ZoneInfo(config.timezone_name)
    today = after.astimezone(zone).date()
    # At most 32 exceptions can suppress otherwise recurring dates.
    for offset in range(7 * 34):
        day = today + timedelta(days=offset)
        value = config.exceptions.get(day.isoformat(), config.arm_time if day.weekday() in config.weekdays else None)
        if value is None:
            continue
        wall = datetime.combine(day, parse_time(value))
        occurrence = wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
        # Skip nonexistent DST times; on a repeated hour use its first occurrence.
        if occurrence > after and occurrence.astimezone(zone).replace(tzinfo=None) == wall:
            return occurrence
    return None


def disarm_occurrence(config, effective_arm):
    zone = ZoneInfo(config.timezone_name)
    local_arm = effective_arm.astimezone(zone)
    end = parse_time(config.disarm_time)
    day = local_arm.date()
    if end <= local_arm.time():
        day += timedelta(days=1)
    wall = datetime.combine(day, end)
    occurrence = wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
    # Leave the hub armed if the local disarm time does not occur.
    return occurrence if occurrence.astimezone(zone).replace(tzinfo=None) == wall else None


def retain_scheduled_arm(db, hub, previous, previous_seen, applied):
    state = hub.reported_state
    if state.get('arm_state') != 'armed' or state.get('force_armed'):
        return
    same_boot = bool(previous and state.get('boot_id') and previous.get('boot_id') == state['boot_id'])
    if state.get('arm_session', 0) > 0 and same_boot and previous_seen:
        if previous.get('arm_session') == state['arm_session'] and previous.get(NORMAL_ARM_STARTED):
            state[NORMAL_ARM_STARTED] = previous[NORMAL_ARM_STARTED]
        elif (type(previous.get('arm_session')) is int and previous['arm_session'] < state['arm_session']
              and utc(hub.last_seen_at) - utc(previous_seen) < timedelta(seconds=heartbeat_timeout(hub))):
            state[NORMAL_ARM_STARTED] = iso(hub.last_seen_at)
    if applied and applied.name in ('arm', 'arm_force', 'disarm'):
        if applied.name == 'arm':
            attempt = db.query(ScheduledArmAttempt).filter_by(command_id=applied.id, action='arm').first()
            if attempt and attempt.shop_id == hub.shop_id:
                state[SCHEDULED_ARM] = applied.id
                if state.get('arm_session', 0) > 0 and state.get('boot_id'):
                    attempt.expected_arm_session = state['arm_session']
                    attempt.expected_boot_id = state['boot_id']
        return
    if (previous and previous_seen and previous.get(SCHEDULED_ARM)
            and previous.get('boot_id') == state.get('boot_id')
            and previous.get('arm_session') == state.get('arm_session')
            and utc(hub.last_seen_at) - utc(previous_seen) < timedelta(seconds=heartbeat_timeout(hub))):
        state[SCHEDULED_ARM] = previous[SCHEDULED_ARM]


def confirm_disarm_session(db, hub, config, attempt):
    state = hub.reported_state or {}
    if state.get('force_armed') or not attempt.paired_arm_id:
        return False
    if state.get(SCHEDULED_ARM) == attempt.paired_arm_id:
        if state.get('arm_session', 0) > 0 and state.get('boot_id'):
            attempt.expected_arm_session, attempt.expected_boot_id = state['arm_session'], state['boot_id']
        return True
    if not config.disarm_after_rearm or not state.get(NORMAL_ARM_STARTED):
        return False
    original = db.query(ScheduledArmAttempt).filter_by(
        command_id=attempt.paired_arm_id, shop_id=attempt.shop_id, owner_id=attempt.owner_id, action='arm',
    ).first()
    command = db.get(Esp32Command, attempt.paired_arm_id)
    if (not original or not command or command.status != 'applied' or command.serial != hub.serial
            or not command.completed_at or not original.expected_arm_session
            or not original.expected_boot_id or state.get('boot_id') != original.expected_boot_id
            or state.get('arm_session', 0) <= original.expected_arm_session):
        return False
    started = datetime.fromisoformat(state[NORMAL_ARM_STARTED])
    if not utc(command.completed_at) <= started < utc(attempt.due_at):
        return False
    attempt.expected_arm_session, attempt.expected_boot_id = state['arm_session'], state['boot_id']
    return True


def active_config(db, shop):
    config = db.get(ShopFeatures, shop.id)
    return config if config and config.owner_id == shop.user_id else None


def mark_schedule_failure(db, shop, attempt):
    alert = Alert(id=attempt.id, shop_id=shop.id, event_type=f'scheduled-{attempt.action}-missed', timestamp=now_utc())
    db.add(alert)
    db.flush()
    enqueue_alarm_pushes(db, alert, shop)


def run_schedule_tick(now=None):
    clock = now_utc if now is None else lambda: now
    scan_at = clock()
    notified = False
    for action, column in (('disarm', ShopFeatures.next_disarm_at), ('arm', ShopFeatures.next_arm_at)):
        with SessionLocal() as db:
            due = db.query(ShopFeatures.shop_id).filter(
                ShopFeatures.schedule_enabled.is_(True), column <= scan_at,
            ).order_by(column).limit(100).all()
        for (shop_id,) in due:
            notified |= run_schedule_attempt(shop_id, action, column.key, clock)

    now = clock()
    with SessionLocal() as db:
        pending = db.query(ScheduledArmAttempt.id).filter_by(outcome='pending').order_by(
            ScheduledArmAttempt.due_at,
        ).limit(100).all()
    for (attempt_id,) in pending:
        with SessionLocal() as db:
            attempt = db.query(ScheduledArmAttempt).filter_by(id=attempt_id).with_for_update().first()
            if not attempt or attempt.outcome != 'pending':
                continue
            command = db.get(Esp32Command, attempt.command_id)
            if command and command.status in ACTIVE and utc(command.expires_at) > now:
                continue
            if command and command.status in ACTIVE:
                # Let existing command expiry/late acknowledgements settle under the hub lock.
                continue
            attempt.outcome = command.status if command else 'expired'
            attempt.reason = command.reason if command else 'No confirmation from hub.'
            if attempt.action == 'disarm' and attempt.outcome == 'cancelled' and attempt.reason == ALREADY_DISARMED:
                attempt.outcome = 'already_disarmed'
            if attempt.action == 'disarm' and command and command.status == 'expired':
                hub = db.get(Esp32Hub, command.serial)
                seen = utc(hub.last_seen_at) if hub and hub.shop_id == attempt.shop_id else None
                if (seen and seen >= utc(command.created_at)
                        and 0 <= (now - seen).total_seconds() < heartbeat_timeout(hub)
                        and (hub.reported_state or {}).get('arm_state') == 'disarmed'):
                    attempt.outcome = 'unconfirmed'
                    attempt.reason = 'The hub reports Disarmed. Scheduled command confirmation is missing.'
                    command.reason = attempt.reason
            if attempt.action == 'arm' and attempt.outcome != 'applied':
                db.query(ShopFeatures).filter_by(shop_id=attempt.shop_id, paired_arm_id=attempt.command_id).update(
                    {ShopFeatures.next_disarm_at: None, ShopFeatures.paired_arm_id: None},
                )
            shop = db.get(Shop, attempt.shop_id)
            if attempt.outcome not in ('applied', 'cancelled', 'already_disarmed', 'unconfirmed') and shop and shop.user_id == attempt.owner_id:
                mark_schedule_failure(db, shop, attempt)
                notified = True
            db.commit()
    if notified:
        wake_alarm_pushes()


def run_schedule_attempt(shop_id, action, due_field, clock):
    with SessionLocal() as db:
        hub = hub_for_shop(db, shop_id, lock=True)
        config = db.query(ShopFeatures).filter_by(shop_id=shop_id).with_for_update().first()
        shop = db.get(Shop, shop_id)
        # A heartbeat can commit while this worker is waiting for the hub lock.
        now = clock()
        due_at = getattr(config, due_field) if config and config.schedule_enabled else None
        if not shop or not due_at or utc(due_at) > now:
            return False
        if not shop.user_id or config.owner_id != shop.user_id:
            config.schedule_enabled = False
            config.next_arm_at = config.next_disarm_at = config.paired_arm_id = None
            db.commit()
            return False

        due_at = utc(due_at)
        window_closed = now >= due_at + DELIVERY_WINDOW
        hub_online = bool(hub and hub.last_seen_at and
                          0 <= (now - utc(hub.last_seen_at)).total_seconds() < heartbeat_timeout(hub))
        if not hub_online and not window_closed:
            # Keep the occurrence due for the next tick, without queuing a late command or sending a premature notice.
            return False
        attempt = ScheduledArmAttempt(id=uuid4().hex, shop_id=shop_id, owner_id=shop.user_id,
                                      due_at=due_at, outcome='skipped', action=action)
        if action == 'disarm':
            attempt.paired_arm_id = config.paired_arm_id
            config.next_disarm_at = config.paired_arm_id = None
        else:
            config.next_arm_at = next_occurrence(config, now)
        db.add(attempt)
        state = (hub.reported_state or {}) if hub else {}
        if window_closed:
            attempt.reason = ('The scheduled window passed before the command could be sent.' if hub_online
                              else 'The scheduled window passed and the hub was offline when checked.')
        elif action == 'arm' and state.get('arm_state') == 'armed':
            attempt.outcome, attempt.reason = 'already_armed', 'The hub was already armed.'
        elif action == 'disarm' and state.get('arm_state') == 'disarmed':
            attempt.outcome, attempt.reason = 'already_disarmed', ALREADY_DISARMED
        elif state.get('siren_active') or state.get('arm_state') != ('armed' if action == 'disarm' else 'disarmed'):
            attempt.reason = 'The hub was busy or an alarm was active.'
        elif action == 'disarm' and not confirm_disarm_session(db, hub, config, attempt):
            attempt.reason = 'The hub could not confirm this was the scheduled arming session.'
        else:
            expire_commands(db, hub.serial, now)
            busy = db.query(Esp32Command.id).filter(Esp32Command.serial == hub.serial,
                                                   Esp32Command.status.in_(ACTIVE)).first()
            if busy:
                attempt.reason = 'Another command was awaiting confirmation.'
            else:
                command = Esp32Command(id=uuid4().hex, serial=hub.serial, name=action, status='queued',
                                      created_at=now, expires_at=due_at + DELIVERY_WINDOW)
                db.add(command)
                db.flush()
                attempt.command_id, attempt.outcome = command.id, 'pending'
                if action == 'arm' and config.disarm_time:
                    config.next_disarm_at = disarm_occurrence(config, due_at)
                    config.paired_arm_id = command.id if config.next_disarm_at else None
        failed = attempt.outcome == 'skipped'
        if failed:
            mark_schedule_failure(db, shop, attempt)
        db.commit()
        return failed


def expire_scheduled_commands(now):
    # Offline hubs do not receive another sync to expire their pending commands.
    with SessionLocal() as db:
        serials = db.query(Esp32Command.serial).join(
            ScheduledArmAttempt, ScheduledArmAttempt.command_id == Esp32Command.id,
        ).filter(ScheduledArmAttempt.outcome == 'pending', Esp32Command.status.in_(ACTIVE),
                 Esp32Command.expires_at <= now).distinct().limit(100).all()
    for (serial,) in serials:
        with SessionLocal() as db:
            hub = db.query(Esp32Hub).filter_by(serial=serial).with_for_update().first()
            if hub:
                expire_commands(db, hub.serial, now)
                db.commit()


def start_scheduler():
    if os.getenv('NETTRA_SCHEDULE_WORKER') != '1':
        return

    def run():
        cycle = 0
        wait = threading.Event()
        while True:
            try:
                now = now_utc()
                expire_scheduled_commands(now)
                run_schedule_tick()
                if cycle % 720 == 0:
                    with SessionLocal() as db:
                        db.query(ShopHoursSpan).filter(ShopHoursSpan.end < now - HISTORY_RETENTION).delete()
                        db.commit()
            except Exception:
                LOG.exception('Scheduled ARM worker pass failed')
            cycle += 1
            wait.wait(5)

    threading.Thread(target=run, daemon=True, name='esp32-scheduled-arm').start()

    def monitor_hours():
        wait = threading.Event()
        while True:
            try:
                run_hours_tick()
            except Exception:
                LOG.exception('Shop hours monitor pass failed')
            wait.wait(60)

    threading.Thread(target=monitor_hours, daemon=True, name='esp32-shop-hours').start()


def scheduled_dispatch(db, hub, command):
    attempt = db.query(ScheduledArmAttempt).filter_by(command_id=command.id).first()
    if not attempt:
        return {}
    shop = db.get(Shop, hub.shop_id)
    if not shop or shop.id != attempt.shop_id or shop.user_id != attempt.owner_id:
        command.status, command.reason, command.completed_at = 'cancelled', 'Site ownership changed.', now_utc()
        return None
    state = hub.reported_state or {}
    if attempt.action == 'disarm' and state.get('arm_state') == 'disarmed':
        # The hub can report the new state before it has durably recorded the ACK.
        # Wait for that exact ACK without sending another DISARM.
        if command.status == 'queued':
            command.status, command.reason, command.completed_at = 'cancelled', ALREADY_DISARMED, now_utc()
        return None
    valid_session = state.get(SCHEDULED_ARM) == attempt.paired_arm_id and bool(attempt.paired_arm_id)
    if attempt.action == 'disarm' and attempt.expected_arm_session is not None:
        config = active_config(db, shop)
        valid_session = (config and config.schedule_enabled and (valid_session or config.disarm_after_rearm)
                         and state.get('boot_id') == attempt.expected_boot_id
                         and state.get('arm_session') == attempt.expected_arm_session)
    if attempt.action == 'disarm' and (
            state.get('arm_state') != 'armed' or state.get('siren_active') or state.get('force_armed')
            or not valid_session):
        command.status, command.reason, command.completed_at = 'rejected', 'Scheduled disarm was no longer safe to dispatch.', now_utc()
        return None
    if attempt.action == 'arm' and command.status == 'queued' and (
            state.get('arm_state') != 'disarmed' or state.get('siren_active')):
        command.status, command.reason, command.completed_at = 'rejected', 'The hub became busy before dispatch.', now_utc()
        return None
    if now_utc() >= utc(attempt.due_at) + DELIVERY_WINDOW:
        return None
    if command.status == 'queued':
        # Allow the normal exit delay/ACK after dispatch, without allowing a late first delivery.
        command.expires_at = utc(attempt.due_at) + timedelta(seconds=120)
    if attempt.action == 'disarm' and attempt.expected_arm_session is not None:
        return dict(expected_arm_session=attempt.expected_arm_session, expected_boot_id=attempt.expected_boot_id)
    return {}


def shutter_state(state, shutters):
    values = [state.get(f'shutter_{number}') for number in shutters]
    if 'open' in values:
        return 'open'
    if values and all(value == 'secure' for value in values):
        return 'closed'
    return 'unknown'


def append_span(db, config, start, end, state):
    if start >= end:
        return
    db.add(ShopHoursSpan(id=uuid4().hex, shop_id=config.shop_id, owner_id=config.owner_id,
                         start=start, end=end, shutter_state=shutter_state(state, config.shutters),
                         armed=state.get('arm_state') == 'armed'))


def collect_hours(db, hub, shop, previous, previous_seen):
    config = active_config(db, shop)
    if not config or not config.hours_enabled:
        return
    stamp = utc(hub.last_seen_at)
    current = hub.reported_state
    marker = previous.get(CHECKPOINT) if previous else None
    start = stamp
    if marker and marker.get('shop_id') == shop.id and marker.get('since') == iso(config.hours_since):
        start = datetime.fromisoformat(marker['start'])
        previous_seen = utc(previous_seen)
        same_boot = previous.get('boot_id') == current.get('boot_id')
        if not previous_seen or not same_boot or not 0 < (stamp - previous_seen).total_seconds() <= heartbeat_timeout(hub):
            if previous_seen:
                append_span(db, config, start, previous_seen, previous)
            start = stamp
        elif (stamp - start >= HISTORY_CHUNK or
              shutter_state(previous, config.shutters) != shutter_state(current, config.shutters) or
              previous.get('arm_state') != current.get('arm_state')):
            append_span(db, config, start, stamp, previous)
            start = stamp
    hub.reported_state = {**current, CHECKPOINT: {'shop_id': shop.id, 'since': iso(config.hours_since), 'start': iso(start)}}


def report_spans(rows, day_start, day_end, now):
    end_of_coverage = min(day_end, now)
    if end_of_coverage <= day_start:
        return dict(first_open=None, final_close=None, open_minutes=0, unknown_minutes=0, armed_after_close=None)
    first_open = final_close = armed_after = None
    open_seconds = known_seconds = 0
    prior = None
    for start, end, state, armed in rows:
        if start >= end_of_coverage:
            break
        if end < day_start:
            continue
        prior_state = prior[2] if prior and prior[1] == start else None
        if day_start <= start and state == 'open' and prior_state == 'closed':
            first_open = first_open or start
        if day_start <= start and state == 'closed' and prior_state == 'open':
            final_close, armed_after = start, armed
        elif final_close is not None and state == 'closed' and prior_state == 'closed' and armed:
            armed_after = True
        if state == 'open' and final_close is not None:
            final_close = armed_after = None
        measured = max(0, (min(end, end_of_coverage) - max(start, day_start)).total_seconds())
        if state != 'unknown':
            known_seconds += measured
        if state == 'open':
            open_seconds += measured
        prior = (start, end, state, armed)
    missing_seconds = max(0, (end_of_coverage - day_start).total_seconds() - known_seconds)
    return dict(first_open=iso(first_open), final_close=iso(final_close), open_minutes=round(open_seconds / 60, 1),
                unknown_minutes=round(missing_seconds / 60, 1), armed_after_close=armed_after)


def midnight(day, zone):
    return datetime.combine(day, time(), zone).astimezone(timezone.utc)


def expected_hours(policy, day, zone):
    if not policy:
        return None, None
    window = policy['dates'].get(day.isoformat(), policy['weekdays'].get(str(day.weekday())))
    if not window:
        return None, None
    times = []
    for key in ('open', 'close'):
        wall = datetime.combine(day, parse_time(window[key]))
        stamp = wall.replace(tzinfo=zone).astimezone(timezone.utc)
        if stamp.astimezone(zone).replace(tzinfo=None) != wall:
            return None, None
        times.append(stamp)
    return tuple(times)


def collect_report_rows(db, shop, config, hub, start, end):
    spans = db.query(ShopHoursSpan).filter_by(shop_id=shop.id, owner_id=shop.user_id).filter(
        ShopHoursSpan.end >= start, ShopHoursSpan.start < end).order_by(ShopHoursSpan.start).all()
    rows = [(utc(row.start), utc(row.end), row.shutter_state, row.armed) for row in spans]
    state = (hub.reported_state or {}) if hub else {}
    marker = state.get(CHECKPOINT)
    if (config and config.hours_enabled and marker and hub.last_seen_at
            and marker.get('shop_id') == shop.id and marker.get('since') == iso(config.hours_since)):
        rows.append((datetime.fromisoformat(marker['start']), utc(hub.last_seen_at),
                     shutter_state(state, config.shutters), state.get('arm_state') == 'armed'))
    return rows


def hours_exception_status(rows, day, zone, policy, now, observations):
    opens, closes = expected_hours(policy, day, zone)
    if opens is None:
        return dict(expected_open=None, expected_close=None, early_open=False, closing_status=None)
    grace = timedelta(minutes=policy['grace_minutes'])
    first = observations['first_open']
    early = bool(first and datetime.fromisoformat(first) < opens - grace)
    deadline = closes + grace
    status = 'pending'
    if now >= deadline:
        # A later closure alone cannot prove what the shutters were doing at the deadline.
        at_deadline = next((state for start, end, state, _ in rows if start <= deadline < end), None)
        if at_deadline == 'open':
            status = 'late'
        elif at_deadline == 'closed':
            status = 'on_time'
        else:
            status = 'unverified'
    return dict(expected_open=iso(opens), expected_close=iso(closes), early_open=early, closing_status=status)


def shop_day_timeline(rows, start, end, now):
    cursor, intervals = start, []

    def add(left, right, state):
        if right <= left:
            return
        if intervals and intervals[-1]['state'] == state:
            intervals[-1]['end'] = iso(right)
        else:
            intervals.append(dict(start=iso(left), end=iso(right), state=state))

    end = min(end, now)
    for left, right, state, _ in rows:
        if left >= end:
            break
        if right <= cursor:
            continue
        add(cursor, min(left, end), 'unknown')
        cursor = max(cursor, left)
        add(cursor, min(right, end), state)
        cursor = min(right, end)
    add(cursor, end, 'unknown')
    return intervals


def run_hours_tick(now=None):
    now = now or now_utc()
    with SessionLocal() as db:
        shops = db.query(ShopFeatures.shop_id, ShopFeatures.hours_policy).filter(
            ShopFeatures.hours_enabled.is_(True), ShopFeatures.hours_policy.is_not(None),
        ).all()
    notified = False
    for shop_id, policy in shops:
        if not policy or not policy.get('notify'):
            continue
        with SessionLocal() as db:
            hub = hub_for_shop(db, shop_id, lock=True)
            shop = db.get(Shop, shop_id)
            config = active_config(db, shop) if shop else None
            if not (hub and config and config.hours_policy and config.hours_enabled
                    and config.hours_policy.get('notify') and config.hours_policy_since):
                continue
            zone = ZoneInfo(config.timezone_name)
            today = now.astimezone(zone).date()
            policy = config.hours_policy
            yesterday = today - timedelta(days=1)
            _, yesterday_close = expected_hours(policy, yesterday, zone)
            grace = timedelta(minutes=policy['grace_minutes'])
            day_start = midnight(today, zone)
            days = [today]
            if yesterday_close and yesterday_close + grace >= day_start:
                days.insert(0, yesterday)
            for day in days:
                opens, closes = expected_hours(policy, day, zone)
                if opens is None:
                    continue
                start, end = midnight(day, zone), midnight(day + timedelta(days=1), zone)
                rows = collect_report_rows(db, shop, config, hub, start, max(end, closes + grace + timedelta(seconds=1)))
                observations = report_spans(rows, start, end, now)
                result = hours_exception_status(rows, day, zone, policy, now, observations)
                since = utc(config.hours_policy_since)
                events = []
                if day == today and result['early_open']:
                    events.append(('shop-opened-early', datetime.fromisoformat(observations['first_open'])))
                last_seen = utc(hub.last_seen_at)
                age = (now - last_seen).total_seconds() if last_seen else None
                deadline = closes + grace
                if (result['closing_status'] == 'late' and age is not None and 0 <= age < heartbeat_timeout(hub)
                        and shutter_state(hub.reported_state, config.shutters) == 'open'
                        and all(span['state'] == 'open' for span in shop_day_timeline(rows, deadline, last_seen, now))):
                    events.append(('shop-still-open', deadline))
                for event_type, event_at in events:
                    if event_at < since:
                        continue
                    key = hashlib.sha256(f'{event_type}:{shop.id}:{shop.user_id}:{day.isoformat()}'.encode()).hexdigest()
                    if db.get(Alert, key):
                        continue
                    alert = Alert(id=key, shop_id=shop.id, event_type=event_type, timestamp=event_at)
                    db.add(alert)
                    db.flush()
                    enqueue_alarm_pushes(db, alert, shop)
                    notified = True
            db.commit()
    if notified:
        wake_alarm_pushes()


def settings_view(db, shop, config, hub):
    last = db.query(ScheduledArmAttempt).filter_by(shop_id=shop.id, owner_id=shop.user_id).order_by(
        ScheduledArmAttempt.due_at.desc()).first()
    next_disarm = config.next_disarm_at if config else None
    if config and config.schedule_enabled and config.disarm_time and not next_disarm and config.next_arm_at:
        next_disarm = disarm_occurrence(config, utc(config.next_arm_at))
    return dict(
        revision=config.revision if config else 0, timezone=config.timezone_name if config else 'Asia/Kolkata',
        schedule_enabled=bool(config and config.schedule_enabled), arm_time=config.arm_time if config else '21:00',
        weekdays=config.weekdays if config else [], exceptions=config.exceptions if config else {},
        hours_enabled=bool(config and config.hours_enabled), shutters=config.shutters if config else [1],
        next_arm_at=iso(config.next_arm_at) if config else None,
        disarm_time=config.disarm_time if config else None,
        disarm_after_rearm=bool(config and config.disarm_after_rearm),
        guarded_disarm_supported=type((hub.reported_state or {}).get('arm_session')) is int,
        next_disarm_at=iso(next_disarm),
        last_attempt=dict(due_at=iso(last.due_at), outcome=last.outcome, reason=last.reason, action=last.action) if last else None,
        hours_policy=config.hours_policy if config else None,
        scheduler_ready=os.getenv('NETTRA_SCHEDULE_WORKER') == '1',
    )


def register_shop_features(app, auth_required, owned_shop_or_response):
    @app.route('/shop/<shop_id>/esp32/shop-features', methods=['GET', 'PUT'])
    @auth_required
    def config_route(shop_id):
        with SessionLocal() as db:
            shop, error = owned_shop_or_response(db, shop_id)
            if error:
                return error
            hub = hub_for_shop(db, shop_id, lock=request.method == 'PUT')
            if not hub:
                return jsonify(ok=False, error='An ESP32 hub is required.'), 409
            config = active_config(db, shop)
            if request.method == 'PUT':
                if request.content_length is None or request.content_length > 8192:
                    return jsonify(ok=False, error='Settings payload too large.'), 413
                payload = request.get_json(silent=True)
                try:
                    # Older app builds omit the optional disarm field when saving.
                    if config and isinstance(payload, dict):
                        payload.setdefault('disarm_time', config.disarm_time)
                        payload.setdefault('disarm_after_rearm', config.disarm_after_rearm)
                        if 'hours_policy' not in payload and config.hours_policy:
                            payload['hours_policy'] = {**config.hours_policy,
                                                       'notify': config.hours_policy['notify'] and payload.get('hours_enabled') is True}
                    changes = validate_settings(payload)
                except ValueError as exc:
                    return jsonify(ok=False, error=str(exc)), 400
                if changes['schedule_enabled'] and os.getenv('NETTRA_SCHEDULE_WORKER') != '1':
                    return jsonify(ok=False, error='Scheduled ARM is not available on this server yet.'), 503
                if (changes['disarm_after_rearm'] and not (config and config.disarm_after_rearm)
                        and type((hub.reported_state or {}).get('arm_session')) is not int):
                    return jsonify(ok=False, error='Update the hub before scheduling disarm after a manual re-arm.'), 409
                if payload['revision'] != (config.revision if config else 0):
                    return jsonify(ok=False, error='Settings changed. Reload before saving.'), 409
                raw = db.get(ShopFeatures, shop_id)
                if not raw:
                    raw = ShopFeatures(shop_id=shop_id)
                    db.add(raw)
                if not config or changes['hours_enabled'] != config.hours_enabled or changes['shutters'] != config.shutters:
                    # Close the old observation before changing shutters. History belongs to its original owner.
                    marker = (hub.reported_state or {}).get(CHECKPOINT)
                    if config and marker and marker.get('shop_id') == shop_id and marker.get('since') == iso(config.hours_since):
                        append_span(db, config, datetime.fromisoformat(marker['start']), utc(hub.last_seen_at), hub.reported_state)
                    raw.hours_since = now_utc() if changes['hours_enabled'] else None
                schedule_changed = not config or any(getattr(config, key) != changes[key]
                    for key in ('schedule_enabled', 'arm_time', 'disarm_time', 'disarm_after_rearm', 'weekdays', 'exceptions', 'timezone_name'))
                if not config or any(getattr(config, key) != changes[key]
                                     for key in ('hours_policy', 'hours_enabled', 'timezone_name', 'shutters')):
                    raw.hours_policy_since = now_utc() if changes['hours_policy'] else None
                for key, value in changes.items():
                    setattr(raw, key, value)
                raw.owner_id, raw.revision = shop.user_id, payload['revision'] + 1
                if schedule_changed:
                    raw.next_arm_at = next_occurrence(raw, now_utc())
                    raw.next_disarm_at = raw.paired_arm_id = None
                    attempts = db.query(Esp32Command).join(ScheduledArmAttempt, ScheduledArmAttempt.command_id == Esp32Command.id).filter(
                        ScheduledArmAttempt.shop_id == shop_id, Esp32Command.status == 'queued').all()
                    for command in attempts:
                        command.status, command.reason, command.completed_at = 'cancelled', 'Schedule changed.', now_utc()
                db.commit()
                config = raw
            return jsonify(ok=True, settings=settings_view(db, shop, config, hub))

    @app.get('/shop/<shop_id>/esp32/shop-hours')
    @auth_required
    def report_route(shop_id):
        with SessionLocal() as db:
            shop, error = owned_shop_or_response(db, shop_id)
            if error:
                return error
            hub = hub_for_shop(db, shop_id, lock=True)
            if not hub:
                return jsonify(ok=False, error='An ESP32 hub is required.'), 409
            config = active_config(db, shop)
            zone = ZoneInfo(config.timezone_name if config else 'Asia/Kolkata')
            now = now_utc()
            today = now.astimezone(zone).date()
            period = request.args.get('period', 'week')
            try:
                if period == 'week':
                    first, last = today - timedelta(days=6), today
                elif period == 'month':
                    first, last = today.replace(day=1), today
                elif period == 'custom':
                    first, last = parse_date(request.args.get('from')), parse_date(request.args.get('to'))
                else:
                    raise ValueError('Choose Week, Month or Custom dates.')
                if not 0 <= (last - first).days <= 92 or last > today or first < today - HISTORY_RETENTION:
                    raise ValueError('Choose up to 93 days within the last 400 days.')
            except (ValueError, OverflowError) as exc:
                return jsonify(ok=False, error=str(exc)), 400

            start, end = midnight(first, zone), midnight(last + timedelta(days=1), zone)
            rows = collect_report_rows(db, shop, config, hub, start, end + timedelta(hours=2))
            policy = config.hours_policy if config else None
            missed = db.query(ScheduledArmAttempt.due_at).filter_by(
                shop_id=shop.id, owner_id=shop.user_id, action='arm',
            ).filter(ScheduledArmAttempt.due_at >= start, ScheduledArmAttempt.due_at < end,
                     ScheduledArmAttempt.outcome.in_(('skipped', 'rejected', 'expired'))).all()
            missed_days = {utc(stamp).astimezone(zone).date() for (stamp,) in missed}
            db.commit()
            days = []
            for offset in range((last - first).days + 1):
                day = first + timedelta(days=offset)
                start = midnight(day, zone)
                end = midnight(day + timedelta(days=1), zone)
                observations = report_spans(rows, start, end, now)
                item = dict(date=day.isoformat(), day_start=iso(start), day_end=iso(end), missed_arm=day in missed_days, **observations,
                            **hours_exception_status(rows, day, zone, policy, now, observations))
                if first == last or period == 'week':
                    item['timeline'] = shop_day_timeline(rows, start, end, now)
                days.append(item)
            return jsonify(ok=True, timezone=zone.key, enabled=bool(config and config.hours_enabled),
                           from_date=first.isoformat(), to_date=last.isoformat(), days=days)
