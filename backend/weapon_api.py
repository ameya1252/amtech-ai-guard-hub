"""Accept scoped cloud camera advisories. No hub commands are issued here."""
import base64
import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone
from functools import wraps
from uuid import UUID, uuid4

from flask import jsonify, request

from alarm_photo_api import MAX_PHOTO_BYTES, bounded_photo_processing, optimize_photo
from alarm_push import enqueue_alarm_pushes, wake_alarm_pushes
from database import ActiveWeaponIncident, Alert, Esp32Hub, EvidenceRecorder, HubAlarmPhoto, SessionLocal, Shop
from evidence_api import DETECTION_SNAPSHOT_SOURCE, RETENTION, enqueue_camera_recording, now, storage, storage_ready
from esp32_camera_api import revisions

COOLDOWN = timedelta(seconds=60)


def scoped_recorder(handler):
    @wraps(handler)
    def authenticated():
        pilot = os.getenv('NETTRA_WEAPON_PILOT', '')
        scope = re.fullmatch(r'([\w-]{1,128}):([12]):([a-f0-9]{64})', pilot)
        if not scope:
            return jsonify(ok=False, error='Weapon pilot is not enabled'), 404
        serial = request.headers.get('X-NETTRA-RECORDER-SERIAL', '')
        token = request.headers.get('X-NETTRA-RECORDER-TOKEN', '')
        if serial != scope[1] or not 20 <= len(token) <= 128:
            return jsonify(ok=False, error='Recorder authentication required'), 401
        try:
            camera = int(request.headers.get('X-NETTRA-CAMERA-ID', ''))
        except ValueError:
            return jsonify(ok=False, error='Invalid detection metadata'), 400
        model = request.headers.get('X-NETTRA-MODEL-SHA256', '')
        revision = request.headers.get('X-NETTRA-CAMERA-REVISION', '')
        if camera != int(scope[2]) or model != scope[3]:
            return jsonify(ok=False, error='Camera or model is outside the pilot'), 403
        with SessionLocal() as db:
            # Serialize incident changes with recorder ownership and token rotation.
            recorder = db.query(EvidenceRecorder).filter_by(serial=serial).with_for_update().first()
            hub = db.get(Esp32Hub, serial) if recorder else None
            if not (recorder and recorder.enabled and hub and hub.shop_id and recorder.shop_id == hub.shop_id and
                    hmac.compare_digest(recorder.token_hash, hashlib.sha256(token.encode()).hexdigest())):
                return jsonify(ok=False, error='Recorder authentication required'), 401
            shop = db.get(Shop, hub.shop_id)
            state = hub.reported_state or {}
            enabled = {c['camera_id'] for c in state.get('cameras', []) if c.get('enabled')}
            if not state.get('cameras'):
                enabled = {1}
            if not shop or camera not in recorder.camera_ids or camera not in enabled or revision != revisions(state, camera)[0]:
                return jsonify(ok=False, error='Camera is no longer enrolled'), 403
            incident = db.get(ActiveWeaponIncident, serial)
            if incident and (incident.shop_id, incident.camera_id, incident.camera_revision, incident.model_sha256) != (
                    shop.id, camera, revision, model):
                incident = None
            return handler(db, hub, shop, camera, model, revision, incident)
    return authenticated


def register_weapon_routes(app):
    @app.route('/evidence/recorder/weapon-incident', methods=['GET', 'DELETE'])
    @scoped_recorder
    def weapon_incident(db, hub, shop, camera, model, revision, incident):
        if request.method == 'DELETE':
            try:
                expected = str(UUID(request.headers.get('X-NETTRA-DETECTION-ID', '')))
            except ValueError:
                return jsonify(ok=False, error='Invalid incident identifier'), 400
            if incident and incident.detection_id == expected:
                db.delete(incident)
                db.commit()
                incident = None
        response = jsonify(ok=True, incident_id=incident.detection_id if incident else None)
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.post('/evidence/recorder/weapon-advisories')
    @bounded_photo_processing
    @scoped_recorder
    def advisory(db, hub, shop, camera, model, revision, incident):
        try:
            request_id = str(UUID(request.headers.get('X-NETTRA-DETECTION-ID', '')))
        except ValueError:
            return jsonify(ok=False, error='Invalid detection metadata'), 400
        if request.mimetype != 'image/jpeg' or not request.content_length or not 4 <= request.content_length <= MAX_PHOTO_BYTES:
            return jsonify(ok=False, error='Supply a JPEG of at most one MiB'), 413

        event_type = f'possible-handgun-{camera}'
        continuous = request.headers.get('X-NETTRA-INCIDENT-POLICY') == 'continuous-v1'
        serial = hub.serial
        alert_id = hashlib.sha256(f'weapon:{shop.id}:{serial}:{camera}:{model}:{request_id}'.encode()).hexdigest()
        if db.get(Alert, alert_id):
            if continuous:
                return jsonify(ok=True, status='already_accepted',
                               incident_id=incident.detection_id if incident else None)
            return jsonify(ok=True, status='already_accepted')
        if continuous and incident:
            return jsonify(ok=True, status='incident_active', incident_id=incident.detection_id)
        stamp = now()
        detected_at = request.headers.get('X-NETTRA-DETECTED-AT-MS')
        event_at = stamp
        if detected_at is not None:
            try:
                event_at = datetime.fromtimestamp(int(detected_at) / 1000, timezone.utc)
            except (ValueError, OverflowError, OSError):
                return jsonify(ok=False, error='Invalid detection time'), 400
            if not stamp - timedelta(seconds=30) <= event_at <= stamp + timedelta(seconds=2):
                return jsonify(ok=False, error='Detection time is outside the live window'), 400
        if not continuous:
            recent = db.query(Alert.id).filter_by(shop_id=shop.id, event_type=event_type).filter(
                Alert.timestamp > event_at - COOLDOWN).first()
            if recent:
                return jsonify(ok=True, status='cooldown')
        raw = request.stream.read(MAX_PHOTO_BYTES + 1)
        if len(raw) != request.content_length:
            return jsonify(ok=False, error='Incomplete JPEG'), 400
        try:
            media = optimize_photo(raw)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        digest = hashlib.sha256(raw).hexdigest()
        photo_id = uuid4().hex
        objects = {}
        if storage_ready():
            try:
                store = storage()
                for kind, body in media.items():
                    sha = hashlib.sha256(body).hexdigest()
                    key = f'evidence/v1/{serial}/weapon/{alert_id}/{kind}-{sha}.jpg'
                    store.put_object(Bucket=os.environ['NETTRA_MEDIA_BUCKET'], Key=key, Body=body,
                                     ContentType='image/jpeg', CacheControl='private, no-store',
                                     ContentMD5=base64.b64encode(hashlib.md5(body).digest()).decode(),
                                     Metadata={'sha256': sha})
                    objects[kind] = {'key': key, 'size': len(body), 'sha256': sha}
            except Exception:
                app.logger.warning('Private weapon advisory snapshot storage unavailable')
                objects = {}
        alert = Alert(id=alert_id, shop_id=shop.id, event_type=event_type, timestamp=event_at)
        db.add(alert)
        db.flush()
        db.add(HubAlarmPhoto(id=photo_id, alert_id=alert.id, serial=serial, camera_id=camera,
                             event_at=event_at, expires_at=event_at + RETENTION, captured_at=event_at,
                             status='ready' if objects else 'unavailable',
                             reason=None if objects else 'storage_unavailable',
                             source_sha256=digest, manifest={'objects': objects, 'source': DETECTION_SNAPSHOT_SOURCE}))
        enqueue_camera_recording(db, hub, alert, camera)
        enqueue_alarm_pushes(db, alert, shop)
        if continuous:
            db.merge(ActiveWeaponIncident(serial=serial, shop_id=shop.id, camera_id=camera,
                                          camera_revision=revision, model_sha256=model, detection_id=request_id))
        db.commit()
        wake_alarm_pushes()
        if continuous:
            return jsonify(ok=True, status='accepted', incident_id=request_id)
        return jsonify(ok=True, status='accepted')
