"""Owner-configured ESP32 schedules and observed shutter hours."""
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
    return dict(timezone_name=zone, arm_time=arm_time, weekdays=sorted(days), exceptions=exceptions,
                schedule_enabled=schedule, hours_enabled=hours, shutters=sorted(shutters))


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


def active_config(db, shop):
    config = db.get(ShopFeatures, shop.id)
    return config if config and config.owner_id == shop.user_id else None


def mark_schedule_failure(db, shop, attempt):
    alert = Alert(id=attempt.id, shop_id=shop.id, event_type='scheduled-arm-missed', timestamp=now_utc())
    db.add(alert)
    db.flush()
    enqueue_alarm_pushes(db, alert, shop)


def run_schedule_tick(now=None):
    now = now or now_utc()
    with SessionLocal() as db:
        due = db.query(ShopFeatures.shop_id).filter(
            ShopFeatures.schedule_enabled.is_(True), ShopFeatures.next_arm_at <= now,
        ).order_by(ShopFeatures.next_arm_at).limit(100).all()
        pending = db.query(ScheduledArmAttempt.id).filter_by(outcome='pending').order_by(
            ScheduledArmAttempt.due_at,
        ).limit(100).all()
    notified = False
    for (shop_id,) in due:
        with SessionLocal() as db:
            hub = hub_for_shop(db, shop_id, lock=True)
            config = db.query(ShopFeatures).filter_by(shop_id=shop_id).with_for_update().first()
            shop = db.get(Shop, shop_id)
            if not config or not shop or not config.schedule_enabled or not config.next_arm_at or utc(config.next_arm_at) > now:
                continue
            if not shop.user_id or config.owner_id != shop.user_id:
                config.schedule_enabled, config.next_arm_at = False, None
                db.commit()
                continue
            due_at = utc(config.next_arm_at)
            config.next_arm_at = next_occurrence(config, now)
            attempt = ScheduledArmAttempt(id=uuid4().hex, shop_id=shop_id, owner_id=shop.user_id,
                                          due_at=due_at, outcome='skipped')
            db.add(attempt)
            state = (hub.reported_state or {}) if hub else {}
            if now >= due_at + DELIVERY_WINDOW:
                attempt.reason = 'The scheduled window passed while the service was unavailable.'
            elif not hub or not hub.last_seen_at or not 0 <= (now - utc(hub.last_seen_at)).total_seconds() < heartbeat_timeout(hub):
                attempt.reason = 'The hub was offline at the scheduled time.'
            elif state.get('arm_state') == 'armed':
                attempt.outcome, attempt.reason = 'already_armed', 'The hub was already armed.'
            elif state.get('arm_state') != 'disarmed' or state.get('siren_active'):
                attempt.reason = 'The hub was busy or an alarm was active.'
            else:
                expire_commands(db, hub.serial, now)
                busy = db.query(Esp32Command.id).filter(Esp32Command.serial == hub.serial,
                                                       Esp32Command.status.in_(ACTIVE)).first()
                if busy:
                    attempt.reason = 'Another command was awaiting confirmation.'
                else:
                    command = Esp32Command(id=uuid4().hex, serial=hub.serial, name='arm', status='queued',
                                          created_at=now, expires_at=due_at + DELIVERY_WINDOW)
                    db.add(command)
                    db.flush()
                    attempt.command_id, attempt.outcome = command.id, 'pending'
            if attempt.outcome == 'skipped':
                mark_schedule_failure(db, shop, attempt)
                notified = True
            db.commit()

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
            shop = db.get(Shop, attempt.shop_id)
            if attempt.outcome not in ('applied', 'cancelled') and shop and shop.user_id == attempt.owner_id:
                mark_schedule_failure(db, shop, attempt)
                notified = True
            db.commit()
    if notified:
        wake_alarm_pushes()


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
                run_schedule_tick(now)
                if cycle % 720 == 0:
                    with SessionLocal() as db:
                        db.query(ShopHoursSpan).filter(ShopHoursSpan.end < now - HISTORY_RETENTION).delete()
                        db.commit()
            except Exception:
                LOG.exception('Scheduled ARM worker pass failed')
            cycle += 1
            wait.wait(5)

    threading.Thread(target=run, daemon=True, name='esp32-scheduled-arm').start()


def scheduled_dispatch(db, hub, command):
    attempt = db.query(ScheduledArmAttempt).filter_by(command_id=command.id).first()
    if not attempt:
        return True
    shop = db.get(Shop, hub.shop_id)
    if not shop or shop.id != attempt.shop_id or shop.user_id != attempt.owner_id:
        command.status, command.reason, command.completed_at = 'cancelled', 'Site ownership changed.', now_utc()
        return False
    if command.status == 'queued' and ((hub.reported_state or {}).get('arm_state') != 'disarmed'
                                        or (hub.reported_state or {}).get('siren_active')):
        command.status, command.reason, command.completed_at = 'rejected', 'The hub became busy before dispatch.', now_utc()
        return False
    if now_utc() >= utc(attempt.due_at) + DELIVERY_WINDOW:
        return False
    if command.status == 'queued':
        # Allow the normal exit delay/ACK after dispatch, without allowing a late first delivery.
        command.expires_at = utc(attempt.due_at) + timedelta(seconds=120)
    return True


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


def settings_view(db, shop, config):
    last = db.query(ScheduledArmAttempt).filter_by(shop_id=shop.id, owner_id=shop.user_id).order_by(
        ScheduledArmAttempt.due_at.desc()).first()
    return dict(
        revision=config.revision if config else 0, timezone=config.timezone_name if config else 'Asia/Kolkata',
        schedule_enabled=bool(config and config.schedule_enabled), arm_time=config.arm_time if config else '21:00',
        weekdays=config.weekdays if config else [], exceptions=config.exceptions if config else {},
        hours_enabled=bool(config and config.hours_enabled), shutters=config.shutters if config else [1],
        next_arm_at=iso(config.next_arm_at) if config else None,
        last_attempt=dict(due_at=iso(last.due_at), outcome=last.outcome, reason=last.reason) if last else None,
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
                    changes = validate_settings(payload)
                except ValueError as exc:
                    return jsonify(ok=False, error=str(exc)), 400
                if changes['schedule_enabled'] and os.getenv('NETTRA_SCHEDULE_WORKER') != '1':
                    return jsonify(ok=False, error='Scheduled ARM is not available on this server yet.'), 503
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
                    for key in ('schedule_enabled', 'arm_time', 'weekdays', 'exceptions', 'timezone_name'))
                for key, value in changes.items():
                    setattr(raw, key, value)
                raw.owner_id, raw.revision = shop.user_id, payload['revision'] + 1
                if schedule_changed:
                    raw.next_arm_at = next_occurrence(raw, now_utc())
                    attempts = db.query(Esp32Command).join(ScheduledArmAttempt, ScheduledArmAttempt.command_id == Esp32Command.id).filter(
                        ScheduledArmAttempt.shop_id == shop_id, Esp32Command.status == 'queued').all()
                    for command in attempts:
                        command.status, command.reason, command.completed_at = 'cancelled', 'Schedule changed.', now_utc()
                db.commit()
                config = raw
            return jsonify(ok=True, settings=settings_view(db, shop, config))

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

            def midnight(day):
                return datetime.combine(day, time(), zone).astimezone(timezone.utc)

            start, end = midnight(first), midnight(last + timedelta(days=1))
            spans = db.query(ShopHoursSpan).filter_by(shop_id=shop_id, owner_id=shop.user_id).filter(
                ShopHoursSpan.end >= start, ShopHoursSpan.start < end).order_by(ShopHoursSpan.start).all()
            rows = [(utc(row.start), utc(row.end), row.shutter_state, row.armed) for row in spans]
            previous = hub.reported_state or {}
            marker = previous.get(CHECKPOINT)
            if config and config.hours_enabled and marker and marker.get('shop_id') == shop_id and marker.get('since') == iso(config.hours_since):
                rows.append((datetime.fromisoformat(marker['start']), utc(hub.last_seen_at),
                             shutter_state(previous, config.shutters), previous.get('arm_state') == 'armed'))
            db.commit()  # Release the hub before segment calculations.
            days = []
            for offset in range((last - first).days + 1):
                day = first + timedelta(days=offset)
                days.append(dict(date=day.isoformat(), **report_spans(rows, midnight(day), midnight(day + timedelta(days=1)), now)))
            return jsonify(ok=True, timezone=zone.key, enabled=bool(config and config.hours_enabled),
                           from_date=first.isoformat(), to_date=last.isoformat(), days=days)
