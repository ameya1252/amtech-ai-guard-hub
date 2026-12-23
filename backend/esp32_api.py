"""Additive ESP32 API. Alarm policy remains on the hub; RV1106 routes stay compatible."""
import hashlib
import hmac
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from flask import g, jsonify, request
from sqlalchemy.exc import IntegrityError

from database import Alert, Device, Esp32Command, Esp32EventReceipt, Esp32Hub, PushToken, SessionLocal, Shop
from alarm_push import enqueue_alarm_pushes
from ota_api import validate_report, sync_ota
from operations_api import claim_manufactured_hub, location_payload, package_for_hub, record_observation, factory_event_ids, record_factory_events

ONLINE_SECONDS = 45
FAST_ONLINE_SECONDS = 20
COMMAND_SECONDS = 120
ACTIVE = ("queued", "dispatched")
CAPABILITIES = {
    "arm": True, "force_arm": True, "disarm": True, "stop": True,
    "sensor_status": True, "schedule": False, "shop_features": True, "editable_contacts": False,
    "camera_slots": 1, "camera_setup": False, "battery": False, "media": False,
    "remote_panic": False,
}
EVENT_TYPES = {"intrusion", "shutter-1", "shutter-2", "panic", "smoke", "intrusion-2"}
IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def capabilities_for_state(state):
    from esp32_camera_api import supports_cameras
    from esp32_contacts_api import supports_contacts
    return {**CAPABILITIES, "editable_contacts": supports_contacts(state),
            "media": (state or {}).get('snapshot_protocol_version') == 1,
            **({"camera_slots": 2, "camera_setup": True} if supports_cameras(state) else {})}


def secret_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def heartbeat_timeout(hub):
    return FAST_ONLINE_SECONDS if (hub.reported_state or {}).get('status_protocol_version') == 2 else ONLINE_SECONDS


def online(hub):
    return bool(hub.last_seen_at and (datetime.now(timezone.utc) - utc(hub.last_seen_at)).total_seconds() < heartbeat_timeout(hub))


def hub_for_shop(db, shop_id, lock=False):
    query = db.query(Esp32Hub).filter(Esp32Hub.shop_id == shop_id)
    return (query.with_for_update() if lock else query).first()


def expire_commands(db, serial, now=None):
    now = now or datetime.now(timezone.utc)
    commands = db.query(Esp32Command).filter(Esp32Command.serial == serial, Esp32Command.status.in_(ACTIVE)).all()
    for command in commands:
        if utc(command.expires_at) <= now:
            command.status = "expired"
            command.reason = "Hub confirmation timed out. Check the reported state before retrying."
            command.completed_at = now
    db.flush()


def command_dict(command):
    if command is None:
        return None
    return {"id": command.id, "name": command.name, "status": command.status,
            "reason": command.reason, "expires_at": utc(command.expires_at).isoformat(),
            "valid_for_ms": max(0, int((utc(command.expires_at) - datetime.now(timezone.utc)).total_seconds() * 1000))}


def status_dict(db, shop, hub):
    expire_commands(db, hub.serial)
    latest = db.query(Esp32Command).filter(Esp32Command.serial == hub.serial).order_by(Esp32Command.created_at.desc()).first()
    pending = latest if latest and latest.status in ACTIVE else None
    state = hub.reported_state or {}
    if state.get("cameras"):
        from camera_view_api import present_views
        state = {**state, "cameras": present_views(db, hub, state["cameras"])}
    capabilities = capabilities_for_state(state)
    if getattr(g, 'user_id', shop.user_id) != shop.user_id:
        capabilities = {**capabilities, **{key: False for key in ('arm','force_arm','disarm','stop','editable_contacts','media','shop_features')}}
    return {
        "ok": True, "shop_id": shop.id, "device_type": "esp32", "capabilities": capabilities,
        "armed": state.get("arm_state") == "armed", "arm_state": state.get("arm_state", "unknown"),
        "heartbeat_timeout_seconds":heartbeat_timeout(hub), "status_revision":state.get("_status_revision",0), "hub_online": online(hub), "last_seen_at": utc(hub.last_seen_at).isoformat() if hub.last_seen_at else None,
        "battery_level": None, "pending_command": pending.name if pending else None,
        "pending_command_id": pending.id if pending else None,
        "last_command": command_dict(latest), **{k: v for k, v in state.items() if not k.startswith("_") and k != "arm_state"},
    }


def esp32_status(shop):
    with SessionLocal() as db:
        hub = hub_for_shop(db, shop.id, lock=True)
        if hub is None:
            return None
        result = status_dict(db, shop, hub)
        db.commit()
        return result


def esp32_metadata(shop_id):
    with SessionLocal() as db:
        hub = hub_for_shop(db, shop_id)
        if not hub: return {"device_type":"rv1106"}
        capabilities=capabilities_for_state(hub.reported_state)
        shop=db.get(Shop,shop_id)
        if shop and getattr(g,'user_id',shop.user_id)!=shop.user_id:
            capabilities={**capabilities,**{key:False for key in ('arm','force_arm','disarm','stop','editable_contacts','media','shop_features')}}
        return {"device_type":"esp32","capabilities":capabilities}


def queue_command(shop_id, name):
    with SessionLocal() as db:
        hub = hub_for_shop(db, shop_id, lock=True)
        if not hub:
            return jsonify({"ok": False, "error": "This control requires an ESP32 hub"}), 409
        if not online(hub):
            return jsonify({"ok": False, "error": "Hub is offline. Use its existing SMS controls if needed."}), 409
        expire_commands(db, hub.serial)
        active = db.query(Esp32Command).filter(Esp32Command.serial == hub.serial, Esp32Command.status.in_(ACTIVE)).all()
        for command in active:
            if name in ("disarm", "stop") and command.name in ("arm", "arm_force"):
                command.status = "cancelled"
                command.reason = "Superseded by an owner request"
                command.completed_at = datetime.now(timezone.utc)
            else:
                return jsonify({"ok": False, "error": "A command is awaiting hub confirmation"}), 409
        now = datetime.now(timezone.utc)
        db.add(Esp32Command(id=str(uuid4()), serial=hub.serial, name=name, status="queued",
                            created_at=now, expires_at=now + timedelta(seconds=COMMAND_SECONDS)))
        db.flush()
        hub.reported_state={**(hub.reported_state or {}),"_status_revision":(hub.reported_state or {}).get("_status_revision",0)+1}
        shop=db.get(Shop,shop_id)
        result = status_dict(db, shop, hub)
        db.commit()
        from status_stream import publish_status
        publish_status(shop_id, result, shop.user_id)
        return jsonify(result)


def validate_state(state):
    if not isinstance(state, dict) or state.get("arm_state") not in ("disarmed", "arming", "armed"):
        raise ValueError("A valid reported arm_state is required")
    result = {"arm_state": state["arm_state"]}
    if state.get("status_protocol_version") == 2: result["status_protocol_version"]=2
    if type(state.get('snapshot_protocol_version')) is int and state['snapshot_protocol_version'] == 1:
        result['snapshot_protocol_version'] = 1
        for key in ('snapshot_captured_count', 'snapshot_uploaded_count', 'snapshot_failed_count', 'snapshot_dropped_count'):
            value = state.get(key)
            if type(value) is int and 0 <= value <= 0xffffffff:
                result[key] = value
    for key in ("force_armed", "siren_active", "camera_online", "camera_protection_active"):
        if type(state.get(key)) is not bool:
            raise ValueError(f"{key} must be boolean")
        result[key] = state[key]
    choices = {"siren_owner": ("none", "intrusion", "panic", "smoke", "other"),
               "shutter_1": ("unknown", "secure", "open", "wiring_open", "wiring_short"),
               "shutter_2": ("unknown", "secure", "open", "wiring_open", "wiring_short"),
               "smoke": ("unknown", "normal", "alarm")}
    for key, allowed in choices.items():
        if state.get(key) not in allowed:
            raise ValueError(f"Invalid {key}")
        result[key] = state[key]
    reason = state.get("arm_block_reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 512):
        raise ValueError("Invalid arm block reason")
    result["arm_block_reason"] = reason
    if state.get('contact_protocol_version') == 1:
        from esp32_contacts_api import validate_contacts
        contacts = state.get('alert_contacts')
        normalized = validate_contacts(contacts)
        rev = state.get('contact_config_revision')
        if not isinstance(rev, str) or not (rev == 'factory' or re.fullmatch('[0-9a-f]{32}', rev)):
            raise ValueError('Invalid contact revision')
        result.update(contact_protocol_version=1, contact_config_revision=rev,
                      alert_contacts=[dict(slot=c['slot'], phone=c['phone']) for c in normalized])
        error = state.get('contact_config_error')
        if error is not None and (not isinstance(error, str) or len(error) > 256):
            raise ValueError('Invalid contact configuration error')
        if error: result['contact_config_error'] = error
    for key in ('firmware_version', 'boot_id', 'hardware_id', 'reset_reason'):
        value = state.get(key)
        if value is not None:
            if not isinstance(value, str) or not 1 <= len(value) <= 128:
                raise ValueError(f'Invalid {key}')
            if key == 'hardware_id' and not re.fullmatch('[0-9a-f]{12}', value):
                raise ValueError('Invalid hardware_id')
            result[key] = value
    for key in ('uptime_ms', 'free_heap_bytes', 'alert_outbox_count'):
        value = state.get(key)
        if value is not None:
            if type(value) is not int or not 0 <= value <= 2**53 - 1:
                raise ValueError(f'Invalid {key}')
            result[key] = value
            if key == 'alert_outbox_count' and value > 32:
                raise ValueError('Invalid alert_outbox_count')
    if 'arm_session' in state:
        session = state['arm_session']
        if type(session) is not int or not 0 <= session <= 0xFFFFFFFF or not result.get('boot_id'):
            raise ValueError('Invalid arm session')
        result['arm_session'] = session
    if any(key in state for key in ("camera_protocol_version", "camera_capacity", "cameras")):
        if type(state.get("camera_protocol_version")) is not int or state["camera_protocol_version"] != 1 or type(state.get("camera_capacity")) is not int or state["camera_capacity"] != 2:
            raise ValueError("Unsupported camera protocol")
        cameras = state.get("cameras")
        if not isinstance(cameras, list) or len(cameras) != 2:
            raise ValueError("Both camera slots must be reported")
        normalized = []
        for camera in cameras:
            if not isinstance(camera, dict) or type(camera.get("camera_id")) is not int or camera["camera_id"] not in (1, 2):
                raise ValueError("Invalid camera slot")
            item = {"camera_id": camera["camera_id"]}
            for key in ("enabled", "online", "human_active", "ready", "protected"):
                if type(camera.get(key)) is not bool:
                    raise ValueError("Invalid per-camera status")
                item[key] = camera[key]
            if not item['enabled'] and any(item[k] for k in ('online', 'ready', 'human_active', 'protected')):
                raise ValueError("A disabled camera cannot report active protection")
            if item['ready'] and not item['online']:
                raise ValueError("An offline camera cannot be ready")
            if item['enabled'] and 'host' in camera:
                import ipaddress
                try:
                    item['host'] = str(ipaddress.IPv4Address(camera['host']))
                except (ValueError, TypeError):
                    raise ValueError('Invalid camera address') from None
                if type(camera.get('port')) is not int or not 1 <= camera['port'] <= 65535:
                    raise ValueError('Invalid camera port')
                item['port'] = camera['port']
            if 'interference_advisory' in camera:
                if type(camera['interference_advisory']) is not bool: raise ValueError('Invalid camera advisory')
                item['interference_advisory'] = camera['interference_advisory']
            if 'video_blind_hint' in camera:
                hint = camera['video_blind_hint']
                if type(hint) is not int or not 0 <= hint <= 0xFFFFFFFF:
                    raise ValueError('Invalid camera verification hint')
                item['video_blind_hint'] = hint
            normalized.append(item)
        normalized.sort(key=lambda item: item['camera_id'])
        if [c['camera_id'] for c in normalized] != [1, 2] or not normalized[0]['enabled']:
            raise ValueError("Camera 1 must remain enabled and slot IDs must be unique")
        result.update(camera_protocol_version=1, camera_capacity=2, cameras=normalized)
        for key in ('camera_config_revision', 'camera_config_staged_revision'):
            value = state.get(key)
            if not isinstance(value, str) or not (value == 'factory' or re.fullmatch('[0-9a-f]{32}', value)):
                raise ValueError('Invalid camera configuration revision')
            result[key] = value
        value = state.get('camera_config_error')
        if value is not None:
            if not isinstance(value, str) or len(value) > 256:
                raise ValueError('Invalid camera configuration error')
            result['camera_config_error'] = value
    if state.get('camera_config_protocol_version') == 2:
        if not supports_camera_v2_state(state): raise ValueError('Invalid Camera 1 configuration revision')
        result.update({key: state[key] for key in ('camera_config_protocol_version','camera_1_config_revision','camera_1_config_staged_revision')})
    return result


def supports_camera_v2_state(state):
    return all(isinstance(state.get(key),str) and (state[key]=='factory' or re.fullmatch('[0-9a-f]{32}',state[key]))
               for key in ('camera_1_config_revision','camera_1_config_staged_revision'))


def register_esp32_routes(app, auth_required, owned_shop_or_response, wake_alarm_pushes):
    @app.post("/esp32/pair")
    @auth_required
    def pair_esp32():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "JSON object required"}), 400
        required = ("device_serial", "pairing_code", "shop_name", "owner_name", "address")
        if any(not isinstance(payload.get(k), str) or not payload[k].strip() for k in required):
            return jsonify({"ok": False, "error": "Hub serial, pairing code and shop details are required"}), 400
        if any(len(payload[k]) > limit for k, limit in zip(required, (128, 128, 255, 255, 1024))):
            return jsonify({"ok": False, "error": "Pairing details are too long"}), 400
        try:
            location = location_payload(payload)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        with SessionLocal() as db:
            hub = db.query(Esp32Hub).filter(Esp32Hub.serial == payload["device_serial"].strip()).with_for_update().first()
            if hub is None:
                return jsonify({"ok": False, "error": "Hub serial or pairing code is incorrect"}), 403
            if not hmac.compare_digest(hub.pairing_code_hash, secret_hash(payload["pairing_code"].strip())):
                return jsonify({"ok": False, "error": "Hub serial or pairing code is incorrect"}), 403
            if hub.shop_id:
                shop = db.get(Shop, hub.shop_id)
                if shop.user_id == g.user_id:
                    return jsonify({"ok": True, "shop_id": shop.id, "device_type": "esp32", "package": package_for_hub(db, hub.serial)})
                return jsonify({"ok": False, "error": "This hub is already paired"}), 409
            shop = Shop(id=str(uuid4()), user_id=g.user_id, shop_name=payload["shop_name"].strip(),
                        owner_name=payload["owner_name"].strip(), address=payload["address"].strip(),
                        owner_phone=g.user_phone, owner_email=g.user_email,
                        armed=(hub.reported_state or {}).get("arm_state") == "armed")
            db.add(shop)
            db.flush()
            db.add(Device(id=str(uuid4()), shop_id=shop.id, device_serial=hub.serial,
                          status="online" if online(hub) else "offline", last_seen_at=hub.last_seen_at))
            hub.shop_id = shop.id
            try:
                claim_manufactured_hub(db, hub, location)
            except ValueError as exc:
                return jsonify(ok=False, error=str(exc)), 409
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return jsonify({"ok": False, "error": "This hub serial is already registered"}), 409
            return jsonify({"ok": True, "shop_id": shop.id, "device_type": "esp32", "package": package_for_hub(db, hub.serial)}), 201

    for path, name in (("arm-force", "arm_force"), ("stop", "stop")):
        def action(shop_id, operation=name):
            with SessionLocal() as db:
                _, error = owned_shop_or_response(db, shop_id)
                if error:
                    return error
            return queue_command(shop_id, operation)
        app.add_url_rule(f"/shop/<shop_id>/{path}", f"esp32_{name}", auth_required(action), methods=["POST"])

    @app.post("/esp32/device/sync")
    def sync_esp32():
        if request.content_length and request.content_length > 65536:
            return jsonify({"ok": False, "error": "Device sync payload is too large"}), 413
        serial = request.headers.get("X-AMTECH-DEVICE-SERIAL", "")
        token = request.headers.get("X-AMTECH-DEVICE-TOKEN", "")
        if not IDENTIFIER.fullmatch(serial) or not token or len(token) > 256:
            return jsonify({"ok": False, "error": "Device authentication required"}), 401
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "JSON object required"}), 400
        try:
            state = validate_state(payload.get("state"))
            ota_report = validate_report(payload.get("ota"))
            ack = payload.get("ack")
            if ack is not None and (not isinstance(ack, dict) or ack.get("status") not in ("applied", "rejected")
                                    or not isinstance(ack.get("id"), str) or len(ack["id"]) > 128):
                raise ValueError("Invalid command acknowledgement")
            events = payload.get("events", [])
            if not isinstance(events, list) or len(events) > 32:
                raise ValueError("At most 32 events may be sent")
            for event in events:
                if (not isinstance(event, dict) or not isinstance(event.get("id"), str)
                        or not IDENTIFIER.fullmatch(event["id"]) or not isinstance(event.get("event_type"), str)
                        or event["event_type"] not in EVENT_TYPES):
                    raise ValueError("Invalid alert event")
                if event['event_type'] == 'intrusion-2' and not any(c['camera_id'] == 2 and c['enabled'] for c in state.get('cameras', [])):
                    raise ValueError('Camera 2 is not configured on this hub')
                if event.get("timestamp"):
                    if not isinstance(event["timestamp"], str):
                        raise ValueError("Invalid alert timestamp")
                    stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        raise ValueError("Alert timestamp must include a timezone")
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        with SessionLocal() as db:
            hub = db.query(Esp32Hub).filter(Esp32Hub.serial == serial).with_for_update().first()
            if not hub or not hmac.compare_digest(hub.token_hash, secret_hash(token)):
                return jsonify({"ok": False, "error": "Invalid device credentials"}), 401
            previous_seen = hub.last_seen_at
            hub.last_seen_at = datetime.now(timezone.utc)
            previous = hub.reported_state
            state["_status_revision"]=(previous or {}).get("_status_revision",0)+1
            hub.reported_state = state
            record_observation(db, hub, previous)
            ack_received = None
            applied = None
            if ack:
                command = db.get(Esp32Command, ack["id"])
                if command and command.serial == serial:
                    if command.status in ACTIVE:
                        if ack["status"] == "applied" and ((command.name in ("arm", "arm_force") and ack.get("arm_state") != "armed")
                                                             or (command.name == "disarm" and ack.get("arm_state") != "disarmed")):
                            return jsonify({"ok": False, "error": "Acknowledgement contradicts reported arm state"}), 400
                        command.status = ack["status"]
                        if command.status == "applied":
                            applied = command
                        command.reason = str(ack.get("reason") or "")[:512] or None
                        command.completed_at = datetime.now(timezone.utc)
                    ack_received = command.id
            accepted = []
            new_alerts = []
            dispatched = None
            if hub.shop_id:
                shop = db.get(Shop, hub.shop_id)
                from shop_features import collect_hours, retain_scheduled_arm, scheduled_dispatch
                retain_scheduled_arm(db, hub, previous, previous_seen, applied)
                collect_hours(db, hub, shop, previous, previous_seen)
                shop.armed = state["arm_state"] == "armed"
                device = db.query(Device).filter(Device.shop_id == shop.id).first()
                device.last_seen_at, device.status = hub.last_seen_at, "online"
                # A lost reply can leave all 32 retained events being retried.
                # Fetch receipts together so hosted-DB latency cannot multiply
                # per event and prevent the hub ever receiving its acceptance.
                receipt_ids = {f"{serial}:{event['id']}" for event in events}
                known = {row.id for row in db.query(Esp32EventReceipt.id).filter(
                    Esp32EventReceipt.id.in_(receipt_ids)).all()} if receipt_ids else set()
                new_receipts = []
                trigger_times = {}
                factory_ids = factory_event_ids(db, serial, events)
                for event in events:
                    if event['id'] in factory_ids:
                        accepted.append(event['id'])
                        continue
                    receipt_id = f"{serial}:{event['id']}"
                    if receipt_id not in known:
                        trigger_at = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")) if event.get("timestamp") else None
                        timestamp = trigger_at or hub.last_seen_at
                        alert = Alert(id=str(uuid4()), shop_id=shop.id, event_type=event["event_type"], timestamp=timestamp)
                        trigger_times[alert.id] = trigger_at
                        new_alerts.append(alert)
                        new_receipts.append(Esp32EventReceipt(id=receipt_id, alert_id=alert.id))
                        known.add(receipt_id)
                    accepted.append(event["id"])
                if new_alerts:
                    db.add_all(new_alerts)
                    db.flush()
                    db.add_all(new_receipts)
                    db.flush()
                    tokens = db.query(PushToken).filter_by(user_id=shop.user_id).all()
                    for alert in new_alerts:
                        enqueue_alarm_pushes(db, alert, shop, tokens=tokens)
                        from evidence_api import enqueue_evidence
                        enqueue_evidence(db, hub, alert, trigger_times[alert.id])
                expire_commands(db, serial)
                pending = db.query(Esp32Command).filter(Esp32Command.serial == serial, Esp32Command.status.in_(ACTIVE)).first()
                if pending:
                    guard = scheduled_dispatch(db, hub, pending)
                    if guard is not None:
                        if pending.name == 'stop' and pending.status == 'queued':
                            app.logger.info('STOP %s dispatched after %.3fs', pending.id,
                                            (hub.last_seen_at - utc(pending.created_at)).total_seconds())
                        pending.status = "dispatched"
                        dispatched = {**command_dict(pending), **guard}
            else:
                accepted = record_factory_events(db, hub, events)
            result = {"ok": True, "paired": bool(hub.shop_id), "command": dispatched,
                      "ack_received": ack_received, "accepted_event_ids": accepted}
            try:
                offer = sync_ota(db, hub, ota_report)
            except ValueError as exc:
                db.rollback()
                return jsonify(ok=False, error=str(exc)), 400
            if ota_report is not None:
                result['ota'] = offer
            from esp32_contacts_api import sync_contacts
            contacts = sync_contacts(db, hub)
            if contacts is not None: result["contact_config"] = contacts
            from esp32_camera_api import sync_camera_config
            from cryptography.fernet import InvalidToken
            try:
                camera_config = sync_camera_config(db, hub)
            except (ValueError, KeyError, InvalidToken):
                camera_config = None
                app.logger.error('Camera configuration cannot be decrypted for device sync')
            if camera_config is not None:
                result['camera_config'] = camera_config
            from status_stream import has_subscribers
            stream_status = status_dict(db, shop, hub) if hub.shop_id and has_subscribers(hub.shop_id) else None
            db.commit()
        if stream_status:
            from status_stream import publish_status
            publish_status(stream_status["shop_id"], stream_status, shop.user_id)
        if new_alerts:
            wake_alarm_pushes()
        return jsonify(result)
