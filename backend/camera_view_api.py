"""Durable app-only view incidents from the authorized cloud recorder."""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import re
from uuid import uuid4

from flask import jsonify, request

from alarm_push import enqueue_alarm_pushes, wake_alarm_pushes
from database import Alert, CameraViewState, Esp32Hub, EvidenceRecorder, SessionLocal, Shop
from esp32_camera_api import revisions

STATES = {'healthy', 'blocked', 'checking', 'unavailable'}


def enabled_cameras(serial):
    setting = re.fullmatch(r'([A-Za-z0-9_-]{1,128}):([12](?:,[12])?)', os.getenv('NETTRA_CAMERA_VIEW_PILOT', ''))
    return {int(slot) for slot in setting[2].split(',')} if setting and setting[1] == serial else set()


def poll_policy(hub, recorder):
    state = hub.reported_state or {}
    return {str(camera['camera_id']): {
        'enabled': True,
        'armed': state.get('arm_state') != 'disarmed',
        'hint': camera.get('video_blind_hint') or bool(camera.get('interference_advisory')),
    } for camera in state.get('cameras', []) if camera.get('enabled') and
            camera['camera_id'] in recorder.camera_ids and camera['camera_id'] in enabled_cameras(hub.serial)}


def current_view(db, hub, camera_id):
    if camera_id not in enabled_cameras(hub.serial):
        return None
    row = db.get(CameraViewState, (hub.serial, camera_id))
    return row if row and row.shop_id == hub.shop_id and row.revision == revisions(hub.reported_state or {}, camera_id)[0] else None


def legacy_replaced(db, hub, camera_id):
    view = current_view(db, hub, camera_id)
    return bool(view and view.started)


def present_views(db, hub, cameras):
    now = datetime.now(timezone.utc)
    if not enabled_cameras(hub.serial):
        return cameras
    result = []
    for camera in cameras:
        view = current_view(db, hub, camera['camera_id']) if camera.get('enabled') else None
        if not view or not view.started:
            result.append(camera)
            continue
        seen = view.observed_at
        if not seen.tzinfo:
            seen = seen.replace(tzinfo=timezone.utc)
        expired = now - seen > timedelta(seconds=75)
        result.append({**camera, 'interference_advisory': bool(view.open_alert_id),
                       'view_state': 'unavailable' if expired else view.state,
                       'view_blockage_open': bool(view.open_alert_id)})
    return result


def register_camera_view_routes(app):
    @app.post('/evidence/recorder/camera-view')
    def camera_view():
        serial = request.headers.get('X-NETTRA-RECORDER-SERIAL', '')
        token = request.headers.get('X-NETTRA-RECORDER-TOKEN', '')
        allowed = enabled_cameras(serial)
        if not allowed:
            return jsonify(ok=False, error='Camera view verification is disabled'), 404
        if not 20 <= len(token) <= 128:
            return jsonify(ok=False, error='Recorder authentication required'), 401
        if request.content_length and request.content_length > 1024:
            return jsonify(ok=False, error='View observation is too large'), 413
        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or type(data.get('camera_id')) is not int or data['camera_id'] not in allowed
                or not isinstance(data.get('state'), str) or data['state'] not in STATES
                or not isinstance(data.get('revision'), str)
                or type(data.get('observed_at_ms')) is not int):
            return jsonify(ok=False, error='Invalid view observation'), 400
        camera_id, state, stamp = data['camera_id'], data['state'], data['observed_at_ms']
        now = datetime.now(timezone.utc)
        if not int(now.timestamp() * 1000) - 12000 <= stamp <= int(now.timestamp() * 1000) + 2000:
            return jsonify(ok=False, error='View observation is stale'), 409
        observed = datetime.fromtimestamp(stamp / 1000, timezone.utc)
        alert = None
        with SessionLocal() as db:
            hub = db.query(Esp32Hub).filter_by(serial=serial).with_for_update().first()
            recorder = db.query(EvidenceRecorder).filter_by(serial=serial).with_for_update().first()
            if not (hub and recorder and recorder.enabled and hub.shop_id and hub.shop_id == recorder.shop_id
                    and hmac.compare_digest(recorder.token_hash, hashlib.sha256(token.encode()).hexdigest())):
                return jsonify(ok=False, error='Recorder authentication required'), 401
            reported = hub.reported_state or {}
            revision = revisions(reported, camera_id)[0]
            if data['revision'] != revision or str(camera_id) not in poll_policy(hub, recorder):
                return jsonify(ok=False, error='Camera enrollment changed'), 409
            shop = db.get(Shop, hub.shop_id)
            if not shop:
                return jsonify(ok=False, error='Camera site is unavailable'), 409

            row = db.get(CameraViewState, (serial, camera_id))
            if not row:
                row = CameraViewState(serial=serial, camera_id=camera_id, started=False)
                db.add(row)
            if row.shop_id != shop.id or row.revision != revision:
                row.shop_id, row.revision, row.started, row.open_alert_id, row.observed_at = shop.id, revision, False, None, None
            if row.observed_at:
                previous = row.observed_at
                if not previous.tzinfo:
                    previous = previous.replace(tzinfo=timezone.utc)
                if observed <= previous:
                    return jsonify(ok=True, status='already_observed')
            if state in ('healthy', 'blocked'):
                row.started = True
            if state == 'blocked' and not row.open_alert_id:
                alert = Alert(id=str(uuid4()), shop_id=shop.id, event_type=f'camera-view-blocked-{camera_id}', timestamp=observed)
                row.open_alert_id = alert.id
            elif state == 'healthy' and row.open_alert_id:
                alert = Alert(id=str(uuid4()), shop_id=shop.id, event_type=f'camera-view-restored-{camera_id}', timestamp=observed)
                row.open_alert_id = None
            changed = row.observed_at is None or row.state != state or alert is not None
            row.observed_at = observed
            row.state = state
            if changed:
                hub.reported_state = {**reported, '_status_revision': reported.get('_status_revision', 0) + 1}
            if alert:
                db.add(alert)
                db.flush()
                if state == 'blocked':
                    from evidence_api import enqueue_camera_recording
                    enqueue_camera_recording(db, hub, alert, camera_id, observed)
                enqueue_alarm_pushes(db, alert, shop)
            status = None
            from status_stream import has_subscribers, publish_status
            if changed and has_subscribers(shop.id):
                from esp32_api import status_dict
                db.flush()
                status = status_dict(db, shop, hub)
                owner, site = shop.user_id, shop.id
            db.commit()
        if status:
            publish_status(site, status, owner)
        if alert:
            wake_alarm_pushes()
        return jsonify(ok=True)
