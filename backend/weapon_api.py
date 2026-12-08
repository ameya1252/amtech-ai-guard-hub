"""Accept scoped cloud camera advisories. No hub commands are issued here."""
import base64
from dataclasses import dataclass
import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from flask import jsonify, request

from alarm_photo_api import MAX_PHOTO_BYTES, bounded_photo_processing, optimize_photo
from alarm_push import enqueue_alarm_pushes, wake_alarm_pushes
from database import ActiveCameraWeaponIncident, ActiveWeaponIncident, Alert, Esp32Hub, EvidenceRecorder, HubAlarmPhoto, SessionLocal, Shop
from evidence_api import DETECTION_SNAPSHOT_SOURCE, RETENTION, enqueue_camera_recording, now, storage, storage_ready
from esp32_camera_api import revisions

COOLDOWN = timedelta(seconds=60)


@dataclass(frozen=True)
class CameraScope:
    serial: str
    camera_id: int
    revision: str
    model_digest: str
    legacy_slot: int

    def incident_key(self):
        # The original slot keeps its durable row through rolling upgrades and rollback.
        if self.camera_id == self.legacy_slot:
            return ActiveWeaponIncident, self.serial
        return ActiveCameraWeaponIncident, (self.serial, self.camera_id)


def request_scope():
    pilot = re.fullmatch(r'([A-Za-z0-9_-]{1,128}):([12]):([a-f0-9]{64})', os.getenv('NETTRA_WEAPON_PILOT', ''))
    if not pilot:
        return None, (jsonify(ok=False, error='Weapon pilot is not enabled'), 404)
    serial = request.headers.get('X-NETTRA-RECORDER-SERIAL', '')
    token = request.headers.get('X-NETTRA-RECORDER-TOKEN', '')
    if serial != pilot[1] or not 20 <= len(token) <= 128:
        return None, (jsonify(ok=False, error='Recorder authentication required'), 401)
    camera = request.headers.get('X-NETTRA-CAMERA-ID', '')
    if camera not in ('1', '2'):
        return None, (jsonify(ok=False, error='Invalid detection metadata'), 400)
    model = request.headers.get('X-NETTRA-MODEL-SHA256', '')
    expanded = os.getenv('NETTRA_WEAPON_USE_ENROLLED_CAMERAS') == '1'
    shadow = set(os.getenv('NETTRA_WEAPON_SHADOW_CAMERAS', '').split(',')) - {''}
    if ((camera != pilot[2] and not expanded) or model != pilot[3]
            or camera in shadow or not shadow <= {'1', '2'}):
        return None, (jsonify(ok=False, error='Camera or model is outside the active pilot'), 403)
    revision = request.headers.get('X-NETTRA-CAMERA-REVISION', '')
    return CameraScope(serial, int(camera), revision, model, int(pilot[2])), None


def authorize_camera(db, scope, *, lock):
    # Keep the final check and commit ordered with hub state changes, pairing and recorder rotation.
    hub_query = db.query(Esp32Hub).filter_by(serial=scope.serial)
    recorder_query = db.query(EvidenceRecorder).filter_by(serial=scope.serial)
    if lock:
        # Allow foreign-key checks from the old worker during a rolling upgrade.
        hub_query, recorder_query = hub_query.with_for_update(key_share=True), recorder_query.with_for_update()
    hub, recorder = hub_query.first(), recorder_query.first()
    token = request.headers['X-NETTRA-RECORDER-TOKEN']
    if not (recorder and recorder.enabled and hub and hub.shop_id and recorder.shop_id == hub.shop_id and
            hmac.compare_digest(recorder.token_hash, hashlib.sha256(token.encode()).hexdigest())):
        return None, None, (jsonify(ok=False, error='Recorder authentication required'), 401)
    shop = db.get(Shop, hub.shop_id)
    state = hub.reported_state or {}
    cameras = state.get('cameras')
    enabled = {c['camera_id'] for c in cameras or [] if c.get('enabled')} if cameras else {1}
    if not shop or scope.camera_id not in recorder.camera_ids or scope.camera_id not in enabled or scope.revision != revisions(state, scope.camera_id)[0]:
        return None, None, (jsonify(ok=False, error='Camera is no longer enrolled'), 403)
    return hub, shop, None


def active_incident(db, scope, shop_id):
    incident = db.get(*scope.incident_key())
    if incident and (incident.shop_id, incident.camera_id, incident.camera_revision, incident.model_sha256) == (
            shop_id, scope.camera_id, scope.revision, scope.model_digest):
        return incident
    return None


def existing_advisory(db, scope, shop_id, alert_id, event_type, event_at, continuous):
    incident = active_incident(db, scope, shop_id) if continuous else None
    if db.get(Alert, alert_id):
        if continuous:
            return jsonify(ok=True, status='already_accepted', incident_id=incident.detection_id if incident else None)
        return jsonify(ok=True, status='already_accepted')
    if incident:
        return jsonify(ok=True, status='incident_active', incident_id=incident.detection_id)
    if not continuous and event_at is not None:
        recent = db.query(Alert.id).filter_by(shop_id=shop_id, event_type=event_type).filter(
            Alert.timestamp > event_at - COOLDOWN).first()
        if recent:
            return jsonify(ok=True, status='cooldown')
    return None


def store_snapshot(serial, alert_id, media, logger):
    if not storage_ready():
        return {}
    objects = {}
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
        logger.warning('Private weapon advisory snapshot storage unavailable')
        return {}
    return objects


def register_weapon_routes(app):
    @app.route('/evidence/recorder/weapon-incident', methods=['GET', 'DELETE'])
    def weapon_incident():
        scope, error = request_scope()
        if error:
            return error
        clearing = request.method == 'DELETE'
        if clearing:
            try:
                expected = str(UUID(request.headers.get('X-NETTRA-DETECTION-ID', '')))
            except ValueError:
                return jsonify(ok=False, error='Invalid incident identifier'), 400
        with SessionLocal() as db:
            _, shop, error = authorize_camera(db, scope, lock=clearing)
            if error:
                return error
            incident = active_incident(db, scope, shop.id)
            if clearing and incident and incident.detection_id == expected:
                db.delete(incident)
                db.commit()
                incident = None
            response = jsonify(ok=True, incident_id=incident.detection_id if incident else None)
            response.headers['Cache-Control'] = 'private, no-store'
            return response

    @app.post('/evidence/recorder/weapon-advisories')
    @bounded_photo_processing
    def advisory():
        scope, error = request_scope()
        if error:
            return error
        try:
            request_id = str(UUID(request.headers.get('X-NETTRA-DETECTION-ID', '')))
        except ValueError:
            return jsonify(ok=False, error='Invalid detection metadata'), 400
        if request.mimetype != 'image/jpeg' or not request.content_length or not 4 <= request.content_length <= MAX_PHOTO_BYTES:
            return jsonify(ok=False, error='Supply a JPEG of at most one MiB'), 413

        event_type = f'possible-handgun-{scope.camera_id}'
        continuous = request.headers.get('X-NETTRA-INCIDENT-POLICY') == 'continuous-v1'
        with SessionLocal() as db:
            _, shop, error = authorize_camera(db, scope, lock=False)
            if error:
                return error
            shop_id = shop.id
            alert_id = hashlib.sha256(f'weapon:{shop_id}:{scope.serial}:{scope.camera_id}:{scope.model_digest}:{request_id}'.encode()).hexdigest()
            existing = existing_advisory(db, scope, shop_id, alert_id, event_type, None, continuous)
            if existing is not None:
                return existing
            stamp = now()
            detected = request.headers.get('X-NETTRA-DETECTED-AT-MS')
            event_at = stamp
            if detected is not None:
                try:
                    event_at = datetime.fromtimestamp(int(detected) / 1000, timezone.utc)
                except (ValueError, OverflowError, OSError):
                    return jsonify(ok=False, error='Invalid detection time'), 400
                if not stamp - timedelta(seconds=30) <= event_at <= stamp + timedelta(seconds=2):
                    return jsonify(ok=False, error='Detection time is outside the live window'), 400
            if not continuous:
                existing = existing_advisory(db, scope, shop_id, alert_id, event_type, event_at, continuous)
                if existing is not None:
                    return existing

        # Photo processing and storage can overlap across cameras. Recheck identity and deduplication before committing.
        raw = request.stream.read(MAX_PHOTO_BYTES + 1)
        if len(raw) != request.content_length:
            return jsonify(ok=False, error='Incomplete JPEG'), 400
        try:
            media = optimize_photo(raw)
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        objects = store_snapshot(scope.serial, alert_id, media, app.logger)
        with SessionLocal() as db:
            hub, shop, error = authorize_camera(db, scope, lock=True)
            if error:
                return error
            if shop.id != shop_id:
                return jsonify(ok=False, error='Recorder site changed'), 403
            existing = existing_advisory(db, scope, shop_id, alert_id, event_type, event_at, continuous)
            if existing is not None:
                return existing
            alert = Alert(id=alert_id, shop_id=shop_id, event_type=event_type, timestamp=event_at)
            db.add(alert)
            db.flush()
            db.add(HubAlarmPhoto(id=uuid4().hex, alert_id=alert.id, serial=scope.serial, camera_id=scope.camera_id,
                                 event_at=event_at, expires_at=event_at + RETENTION, captured_at=event_at,
                                 status='ready' if objects else 'unavailable',
                                 reason=None if objects else 'storage_unavailable',
                                 source_sha256=hashlib.sha256(raw).hexdigest(),
                                 manifest={'objects': objects, 'source': DETECTION_SNAPSHOT_SOURCE}))
            enqueue_camera_recording(db, hub, alert, scope.camera_id, event_at if detected is not None else None)
            enqueue_alarm_pushes(db, alert, shop)
            if continuous:
                incident_model, _ = scope.incident_key()
                db.merge(incident_model(serial=scope.serial, shop_id=shop_id, camera_id=scope.camera_id,
                                        camera_revision=scope.revision, model_sha256=scope.model_digest, detection_id=request_id))
            db.commit()
        wake_alarm_pushes()
        if continuous:
            return jsonify(ok=True, status='accepted', incident_id=request_id)
        return jsonify(ok=True, status='accepted')
