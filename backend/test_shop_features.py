from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from PIL import Image

import test_esp32 as fixture
from database import AlarmPushDelivery, Alert, AlertEvidence, Esp32Command, Esp32Hub, HubAlarmPhoto, SessionLocal
from shop_features_models import ScheduledArmAttempt, ShopFeatures, ShopHoursSpan
from shop_features import disarm_occurrence, expire_scheduled_commands, next_occurrence, report_spans, run_hours_tick, run_schedule_tick
from types import SimpleNamespace


class ShopFeatureTests(unittest.TestCase):
    sync = fixture.Esp32Tests.sync

    def setUp(self):
        fixture.Esp32Tests.setUp(self)
        self.path = f'/shop/{self.shop_id}/esp32/shop-features'
        self.worker = patch.dict(os.environ, {'NETTRA_SCHEDULE_WORKER': '1'})
        self.worker.start()
        self.addCleanup(self.worker.stop)

    def settings(self, **changes):
        initial = self.client.get(self.path, headers=self.auth).json['settings']
        return self.client.put(self.path, headers=self.auth, json={**initial, **changes})

    def due_attempt(self, due=None, last_seen=None, **options):
        now = datetime.now(timezone.utc)
        self.assertEqual(self.settings(schedule_enabled=True, weekdays=list(range(7)), **options).status_code, 200)
        with SessionLocal() as db:
            db.get(ShopFeatures, self.shop_id).next_arm_at = due or now - timedelta(seconds=1)
            if last_seen:
                db.get(Esp32Hub, 'ESP32-TEST').last_seen_at = last_seen
            db.commit()
        run_schedule_tick(now)
        run_schedule_tick(now)
        with SessionLocal() as db:
            return db.query(ScheduledArmAttempt).one()

    def test_normal_arm_is_once_only_and_uses_hub_confirmation(self):
        attempt = self.due_attempt()
        self.assertEqual(attempt.outcome, 'pending')
        command = self.sync().json['command']
        self.assertEqual(command['name'], 'arm')
        self.assertEqual(command['id'], attempt.command_id)
        armed = {**fixture.STATE, 'arm_state': 'armed', 'camera_protection_active': True}
        response = self.sync(armed, ack={'id': command['id'], 'status': 'applied'})
        self.assertEqual(response.status_code, 200)
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.get(ScheduledArmAttempt, attempt.id).outcome, 'applied')
            self.assertEqual(db.query(Esp32Command).count(), 1)
            self.assertEqual(db.query(Alert).count(), 0)

    def confirm_scheduled_arm(self, disarm_after_rearm=False):
        state = dict(fixture.STATE)
        if disarm_after_rearm:
            state.update(boot_id='scheduled-test-boot', arm_session=0)
            self.assertEqual(self.sync(state).status_code, 200)
        attempt = self.due_attempt(disarm_time='07:00', disarm_after_rearm=disarm_after_rearm)
        command = self.sync(state).json['command']
        self.assertEqual(command['id'], attempt.command_id)
        armed = {**state, 'arm_state': 'armed'}
        if disarm_after_rearm:
            armed['arm_session'] = 1
        self.assertEqual(self.sync(armed, ack={'id': command['id'], 'status': 'applied'}).status_code, 200)
        run_schedule_tick()
        return armed

    def make_disarm_due(self, when=None):
        with SessionLocal() as db:
            settings = db.get(ShopFeatures, self.shop_id)
            self.assertIsNotNone(settings.paired_arm_id)
            settings.next_disarm_at = when or datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        run_schedule_tick(max(when, datetime.now(timezone.utc)) if when else None)

    def test_disarm_ends_a_confirmed_scheduled_arm(self):
        armed = self.confirm_scheduled_arm()
        self.make_disarm_due()
        command = self.sync(armed).json['command']
        self.assertEqual(command['name'], 'disarm')
        self.assertIsNone(self.sync().json['command'])  # Effect visible before durable ACK.
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.get(Esp32Command, command['id']).status, 'dispatched')
        self.assertEqual(self.sync(ack={'id': command['id'], 'status': 'applied'}).status_code, 200)
        run_schedule_tick()
        run_schedule_tick()
        with SessionLocal() as db:
            attempt = db.query(ScheduledArmAttempt).filter_by(action='disarm').one()
            self.assertEqual(attempt.outcome, 'applied')
            self.assertEqual(db.query(Esp32Command).count(), 2)
            self.assertEqual(db.query(Alert).count(), 0)

    def test_already_disarmed_before_delivery(self):
        self.confirm_scheduled_arm()
        self.make_disarm_due()
        self.assertIsNone(self.sync().json['command'])
        run_schedule_tick()
        with SessionLocal() as db:
            attempt = db.query(ScheduledArmAttempt).filter_by(action='disarm').one()
            self.assertEqual(attempt.outcome, 'already_disarmed')
            self.assertEqual(db.query(Alert).count(), 0)

    def test_expired_disarm_distinguishes_disarmed_state_from_confirmation(self):
        armed = self.confirm_scheduled_arm()
        self.make_disarm_due()
        command = self.sync(armed).json['command']
        self.assertIsNone(self.sync().json['command'])
        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            db.get(Esp32Command, command['id']).expires_at = now - timedelta(seconds=1)
            db.commit()
        expire_scheduled_commands(now)
        run_schedule_tick(now)
        with SessionLocal() as db:
            self.assertEqual(db.get(Esp32Command, command['id']).status, 'expired')
            attempt = db.query(ScheduledArmAttempt).filter_by(action='disarm').one()
            self.assertEqual(attempt.outcome, 'unconfirmed')
            self.assertEqual(db.query(Alert).count(), 0)

    def test_dispatched_disarm_does_not_end_a_new_manual_session(self):
        armed = self.confirm_scheduled_arm()
        self.make_disarm_due()
        command = self.sync(armed).json['command']
        self.assertIsNone(self.sync().json['command'])
        self.assertIsNone(self.sync(armed).json['command'])
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.get(Esp32Command, command['id']).status, 'rejected')
            self.assertEqual(db.query(Alert).filter_by(event_type='scheduled-disarm-missed').count(), 1)

    def test_disarm_skips_a_manual_rearm(self):
        armed = self.confirm_scheduled_arm()
        self.sync()
        self.sync(armed)
        self.make_disarm_due()
        self.assertIsNone(self.sync(armed).json['command'])
        with SessionLocal() as db:
            self.assertEqual(db.query(Esp32Command).count(), 1)
            self.assertEqual(db.query(Alert).filter_by(event_type='scheduled-disarm-missed').count(), 1)

    def rearm_during_window(self):
        original = self.confirm_scheduled_arm(disarm_after_rearm=True)
        self.sync({**original, 'arm_state': 'disarmed'})
        state = {**original, 'arm_session': 2}
        self.assertEqual(self.sync(state).status_code, 200)
        return state

    def test_opt_in_disarms_a_confirmed_normal_rearm_with_a_hub_session_guard(self):
        armed = self.rearm_during_window()
        self.make_disarm_due(datetime.now(timezone.utc) + timedelta(seconds=2))
        command = self.sync(armed).json['command']
        self.assertEqual(command['name'], 'disarm')
        self.assertEqual(command['expected_boot_id'], armed['boot_id'])
        self.assertEqual(command['expected_arm_session'], 2)
        disarmed = {**armed, 'arm_state': 'disarmed'}
        self.assertIsNone(self.sync(disarmed).json['command'])
        self.assertEqual(self.sync(disarmed, ack={'id': command['id'], 'status': 'applied'}).status_code, 200)
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).filter_by(action='disarm').one().outcome, 'applied')
            self.assertEqual(db.query(Alert).count(), 0)

    def test_guarded_dispatch_rejects_new_arm_session_alarm_or_reboot(self):
        for changed in ({'arm_session': 3}, {'siren_active': True}, {'boot_id': 'new-session'}):
            with self.subTest(changed=changed):
                fixture.Esp32Tests.setUp(self)
                self.path = f'/shop/{self.shop_id}/esp32/shop-features'
                armed = self.rearm_during_window()
                self.make_disarm_due(datetime.now(timezone.utc) + timedelta(seconds=2))
                self.assertIsNone(self.sync({**armed, **changed}).json['command'])
                run_schedule_tick()
                with SessionLocal() as db:
                    self.assertEqual(db.query(ScheduledArmAttempt).filter_by(action='disarm').one().outcome, 'rejected')

    def test_manual_rearm_reported_after_disarm_time_is_ineligible(self):
        armed = self.rearm_during_window()
        self.make_disarm_due(datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertIsNone(self.sync(armed).json['command'])
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).filter_by(action='disarm').one().outcome, 'skipped')

    def test_disarm_rearm_opt_in_requires_capable_hub_and_survives_older_app_save(self):
        self.assertEqual(self.settings(disarm_time='07:00', disarm_after_rearm=True).status_code, 409)
        self.sync({**fixture.STATE, 'boot_id': 'capable', 'arm_session': 0})
        settings = self.settings(disarm_time='07:00', disarm_after_rearm=True).json['settings']
        self.assertTrue(settings.pop('disarm_after_rearm'))
        older = self.client.put(self.path, headers=self.auth, json=settings)
        self.assertEqual(older.status_code, 200)
        self.assertTrue(older.json['settings']['disarm_after_rearm'])

    def test_disarm_dispatch_respects_an_active_siren(self):
        armed = self.confirm_scheduled_arm()
        self.make_disarm_due()
        self.assertIsNone(self.sync({**armed, 'siren_active': True, 'siren_owner': 'smoke'}).json['command'])
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).filter_by(action='disarm').one().outcome, 'rejected')
            self.assertEqual(db.query(Alert).filter_by(event_type='scheduled-disarm-missed').count(), 1)

    def test_old_client_preserves_disarm_time(self):
        self.assertEqual(self.settings(disarm_time='21:00').status_code, 400)
        initial = self.settings(disarm_time='07:00').json['settings']
        initial.pop('disarm_time')
        response = self.client.put(self.path, headers=self.auth, json={**initial, 'hours_enabled': True})
        self.assertEqual(response.json['settings']['disarm_time'], '07:00')

    def test_offline_attempt_skips_does_not_catch_up_and_alerts_once(self):
        now = datetime.now(timezone.utc)
        attempt = self.due_attempt(due=now-timedelta(seconds=31), last_seen=now-timedelta(minutes=3))
        self.assertEqual(attempt.outcome, 'skipped')
        self.assertIn('offline', attempt.reason)
        self.assertIsNone(self.sync().json['command'])
        with SessionLocal() as db:
            self.assertEqual(db.query(Esp32Command).count(), 0)
            self.assertEqual(db.query(Alert).filter_by(event_type='scheduled-arm-missed').count(), 1)

    def test_heartbeat_written_after_scheduler_scan_is_fresh(self):
        self.assertEqual(self.settings(schedule_enabled=True, weekdays=list(range(7))).status_code, 200)
        scan = datetime.now(timezone.utc)
        locked = scan + timedelta(seconds=1)
        with SessionLocal() as db:
            db.get(ShopFeatures, self.shop_id).next_arm_at = scan - timedelta(seconds=1)
            db.get(Esp32Hub, 'ESP32-TEST').last_seen_at = scan + timedelta(milliseconds=200)
            db.commit()
        with patch('shop_features.now_utc', side_effect=[scan, locked, locked]):
            run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).one().outcome, 'pending')
            self.assertEqual(db.query(Esp32Command).one().name, 'arm')
            self.assertEqual(db.query(Alert).count(), 0)

    def test_reconnect_inside_window_queues_one_normal_arm(self):
        self.assertEqual(self.settings(schedule_enabled=True, weekdays=list(range(7))).status_code, 200)
        due = datetime.now(timezone.utc)
        with SessionLocal() as db:
            db.get(ShopFeatures, self.shop_id).next_arm_at = due
            db.get(Esp32Hub, 'ESP32-TEST').last_seen_at = due - timedelta(minutes=1)
            db.commit()
        run_schedule_tick(due)
        connected = due + timedelta(seconds=10)
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).count(), 0)
            self.assertEqual(db.query(Alert).count(), 0)
            db.get(Esp32Hub, 'ESP32-TEST').last_seen_at = connected
            db.commit()
        run_schedule_tick(connected)
        run_schedule_tick(connected)
        with SessionLocal() as db:
            self.assertEqual(db.query(ScheduledArmAttempt).one().outcome, 'pending')
            self.assertEqual(db.query(Esp32Command).one().name, 'arm')

    def test_late_worker_skips_a_missed_window(self):
        attempt = self.due_attempt(due=datetime.now(timezone.utc)-timedelta(minutes=3))
        self.assertEqual(attempt.outcome, 'skipped')
        self.assertIn('window passed', attempt.reason)
        self.assertIsNone(self.sync().json['command'])

    def test_queued_command_expires_if_no_dispatch_and_notifies_once(self):
        attempt = self.due_attempt()
        future = datetime.now(timezone.utc) + timedelta(minutes=2)
        expire_scheduled_commands(future)
        run_schedule_tick(future)
        run_schedule_tick(future)
        self.assertIsNone(self.sync().json['command'])
        with SessionLocal() as db:
            self.assertEqual(db.get(ScheduledArmAttempt, attempt.id).outcome, 'expired')
            self.assertEqual(db.query(Alert).count(), 1)

    def test_hub_rejection_preserves_reason(self):
        attempt = self.due_attempt()
        self.sync()
        self.sync(ack={'id': attempt.command_id, 'status': 'rejected', 'reason': 'Shutter 1 is open'})
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.get(ScheduledArmAttempt, attempt.id).reason, 'Shutter 1 is open')
            self.assertEqual(db.query(Alert).count(), 1)

    def test_manual_disarm_preempts_a_pending_schedule(self):
        attempt = self.due_attempt()
        response = self.client.post(f'/shop/{self.shop_id}/disarm', headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sync().json['command']['name'], 'disarm')
        run_schedule_tick()
        with SessionLocal() as db:
            self.assertEqual(db.get(ScheduledArmAttempt, attempt.id).outcome, 'cancelled')
            self.assertEqual(db.query(Alert).count(), 0)

    def test_owner_validation_and_concurrent_edit_revision(self):
        self.assertEqual(self.settings(timezone='invalid').status_code, 400)
        self.assertEqual(self.settings(schedule_enabled=True).status_code, 400)
        self.assertEqual(self.settings(hours_enabled=True, shutters=[]).status_code, 400)
        self.assertEqual(self.settings(hours_enabled=True).status_code, 200)
        self.assertEqual(self.settings(revision=0).status_code, 409)
        response = self.client.post('/auth/signup', json=dict(email='outsider@example.com',
                                    password='good-fixture-password', phone_number='+918550991123'))
        self.assertEqual(self.client.get(self.path, headers={'Authorization': f"Bearer {response.json['token']}"}).status_code, 403)

    def test_hours_notices_are_owner_scoped_and_deduplicated(self):
        day = datetime(2026, 12, 1, tzinfo=timezone.utc)
        now = day + timedelta(hours=18, minutes=10)
        policy = {'notify': True, 'grace_minutes': 5, 'weekdays': {'1': {'open': '09:00', 'close': '18:00'}}, 'dates': {}}
        self.assertEqual(self.settings(hours_enabled=False, hours_policy=policy).status_code, 400)
        self.assertEqual(self.settings(hours_enabled=True, timezone='UTC', hours_policy=policy).status_code, 200)
        with SessionLocal() as db:
            config = db.get(ShopFeatures, self.shop_id)
            config.hours_policy_since = day
            hub = db.get(Esp32Hub, 'ESP32-TEST')
            hub.last_seen_at = now - timedelta(seconds=1)
            hub.reported_state = {**fixture.STATE, 'shutter_1': 'open'}
            for start, end, state in [(0, 510, 'closed'), (510, 1090, 'open')]:
                db.add(ShopHoursSpan(id=uuid4().hex, shop_id=self.shop_id, owner_id=config.owner_id,
                                    start=day+timedelta(minutes=start), end=min(day+timedelta(minutes=end), hub.last_seen_at),
                                    shutter_state=state, armed=False))
            db.commit()
        run_hours_tick(now)
        run_hours_tick(now)
        with SessionLocal() as db:
            self.assertEqual({x.event_type for x in db.query(Alert).all()}, {'shop-opened-early','shop-still-open'})
            self.assertEqual(db.query(Alert).count(), 2)

    def test_unknown_coverage_and_holiday_override(self):
        day = datetime(2026, 12, 1, tzinfo=timezone.utc)
        now = day + timedelta(hours=19)
        policy = {'notify': False, 'grace_minutes': 5, 'weekdays': {'1': {'open': '09:00', 'close': '18:00'}}, 'dates': {}}
        self.assertEqual(self.settings(hours_enabled=True, timezone='UTC', hours_policy=policy).status_code, 200)
        path = f'/shop/{self.shop_id}/esp32/shop-hours?period=custom&from=2026-12-01&to=2026-12-01'
        with patch('shop_features.now_utc', return_value=now):
            result = self.client.get(path, headers=self.auth).json['days'][0]
            self.assertEqual(result['closing_status'], 'unverified')
            self.assertEqual(result['timeline'][0]['state'], 'unknown')
            policy['dates'] = {'2026-12-01': None}
            self.assertEqual(self.settings(hours_policy=policy).status_code, 200)
            result = self.client.get(path, headers=self.auth).json['days'][0]
            self.assertIsNone(result['expected_close'])
            self.assertIsNone(result['closing_status'])

    def test_shutter_reporting_collects_disarmed_transitions_and_excludes_gap(self):
        self.assertEqual(self.settings(hours_enabled=True, shutters=[1, 2], timezone='UTC').status_code, 200)
        end = datetime.now(timezone.utc) - timedelta(seconds=1)

        class Clock(datetime):
            stamp = end

            @classmethod
            def now(cls, tz=None):
                return cls.stamp

        states = [
            (80, {}), (75, {'shutter_1':'open'}), (70, {'shutter_2':'open'}),
            (65, {'shutter_2':'open'}), (60, {}), (13, {}),
            (8, {'shutter_1':'open'}), (3, {}),
        ]
        with patch('esp32_api.datetime', Clock):
            for age, edit in states:
                Clock.stamp = end-timedelta(seconds=age)
                state = {**fixture.STATE, **edit, 'status_protocol_version':2}
                self.assertEqual(self.sync(state).status_code, 200)
        report = self.client.get(f'/shop/{self.shop_id}/esp32/shop-hours?period=week', headers=self.auth)
        self.assertEqual(report.status_code, 200)
        result = report.json['days'][-1]
        self.assertIsNotNone(result['first_open'])
        self.assertIsNotNone(result['final_close'])
        self.assertAlmostEqual(result['open_minutes'], .3, places=1)
        self.assertGreater(result['unknown_minutes'], 0)
        self.assertFalse(result['armed_after_close'])


class TimeRulesTests(unittest.TestCase):
    def test_dst_missing_hour_skip_and_repeat_runs_once(self):
        config = SimpleNamespace(schedule_enabled=True, timezone_name='America/Los_Angeles',
                                 weekdays=list(range(7)), arm_time='02:30', exceptions={})
        spring = next_occurrence(config, datetime(2026, 3, 8, 8, tzinfo=timezone.utc))
        self.assertEqual(spring, datetime(2026, 3, 9, 9, 30, tzinfo=timezone.utc))
        config.arm_time = '01:30'
        fall = next_occurrence(config, datetime(2026, 11, 1, 7, tzinfo=timezone.utc))
        self.assertEqual(fall, datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc))
        self.assertEqual(next_occurrence(config, fall).day, 2)
        config.exceptions = {'2026-11-02': None, '2026-11-03': '23:59'}
        self.assertEqual(next_occurrence(config, fall), datetime(2026, 11, 4, 7, 59, tzinfo=timezone.utc))

    def test_friday_arm_can_end_saturday_even_with_friday_only(self):
        config = SimpleNamespace(schedule_enabled=True, timezone_name='UTC', weekdays=[4],
                                 arm_time='21:00', disarm_time='07:00', exceptions={})
        friday = datetime(2026, 12, 4, tzinfo=timezone.utc)
        arm = next_occurrence(config, friday)
        self.assertEqual(disarm_occurrence(config, arm), friday + timedelta(days=1, hours=7))

    def test_overnight_open_time_and_gap_are_not_fake_transitions(self):
        day = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = [(day-timedelta(hours=2), day+timedelta(hours=1), 'open', False),
                (day+timedelta(hours=2), day+timedelta(hours=3), 'closed', False)]
        result = report_spans(rows, day, day+timedelta(days=1), day+timedelta(hours=4))
        self.assertEqual(result['open_minutes'], 60)
        self.assertEqual(result['unknown_minutes'], 120)
        self.assertIsNone(result['first_open'])
        self.assertIsNone(result['final_close'])


class WeaponAdvisoryTests(unittest.TestCase):
    sync = fixture.Esp32Tests.sync

    def setUp(self):
        fixture.Esp32Tests.setUp(self)
        from test_evidence import ENV
        self.token = self.client.put(f'/shop/{self.shop_id}/evidence-recorder', headers=self.auth,
                                     json={'enabled': False, 'camera_ids':[1]}).json['token']
        from database import EvidenceRecorder
        with SessionLocal() as db:
            db.get(EvidenceRecorder, 'ESP32-TEST').enabled = True
            db.commit()
        digest = 'a'*64
        env = patch.dict(os.environ, {**ENV, 'NETTRA_WEAPON_PILOT': f'ESP32-TEST:1:{digest}'})
        env.start()
        self.addCleanup(env.stop)
        self.headers = {'X-NETTRA-RECORDER-SERIAL':'ESP32-TEST', 'X-NETTRA-RECORDER-TOKEN':self.token,
                        'X-NETTRA-CAMERA-ID':'1', 'X-NETTRA-CAMERA-REVISION':'factory',
                        'X-NETTRA-MODEL-SHA256':digest, 'X-NETTRA-DETECTION-ID':str(uuid4())}
        image = BytesIO()
        Image.new('RGB', (320, 180), 'grey').save(image, format='JPEG')
        self.image = image.getvalue()

    def upload(self, **changes):
        return self.client.post('/evidence/recorder/weapon-advisories',
                                headers={**self.headers, **changes}, data=self.image, content_type='image/jpeg')

    def test_scoped_disarmed_advisory_is_idempotent_and_has_private_snapshot(self):
        storage = MagicMock()
        registered = self.client.post('/me/push-token', headers=self.auth,
                                      json={'expo_push_token': 'ExponentPushToken[fixture-advisory]', 'platform': 'ios'})
        self.assertEqual(registered.status_code, 200)
        with patch('weapon_api.storage', return_value=storage):
            self.assertEqual(self.upload(**{'X-NETTRA-RECORDER-TOKEN':'wrong'}).status_code, 401)
            self.assertEqual(self.upload(**{'X-NETTRA-CAMERA-REVISION':'stale'}).status_code, 403)
            self.assertEqual(self.upload(**{'X-NETTRA-MODEL-SHA256':'b'*64}).status_code, 403)
            self.assertEqual(self.upload().json['status'], 'accepted')
            self.assertEqual(self.upload().json['status'], 'already_accepted')
            self.assertEqual(self.upload(**{'X-NETTRA-DETECTION-ID':str(uuid4())}).json['status'], 'cooldown')
        self.assertEqual(storage.put_object.call_count, 2)
        with SessionLocal() as db:
            self.assertEqual(db.query(Esp32Command).count(), 0)
            alert = db.query(Alert).one()
            self.assertEqual(alert.event_type, 'possible-handgun-1')
            self.assertEqual(db.query(HubAlarmPhoto).one().status, 'ready')
            self.assertEqual(db.query(AlarmPushDelivery).one().alert_id, alert.id)
            job = db.query(AlertEvidence).one()
            self.assertEqual((job.alert_id, job.camera_id, job.status), (alert.id, 1, 'pending'))
            self.assertFalse(db.get(Esp32Hub, 'ESP32-TEST').reported_state['siren_active'])
        from alarm_push import deliver_pending_alarm_pushes
        push = MagicMock(return_value={'data': [{'status': 'ok', 'id': 'fixture-ticket'}]})
        deliver_pending_alarm_pushes(push)
        push.assert_called_once()
        message = push.call_args.args[0][0]
        self.assertEqual(message['data']['alert_id'], alert.id)
        self.assertEqual(message['channelId'], 'security-advisories')
        self.assertIsNone(message['sound'])

    def test_recorded_clip_keeps_the_detection_frame_as_the_visible_photo(self):
        storage = MagicMock()
        storage.generate_presigned_url.side_effect = (
            lambda _operation, Params, **_options: 'https://private.invalid/' + Params['Key'])
        with patch('evidence_api.storage', return_value=storage), patch('weapon_api.storage', return_value=storage):
            detected_at = round(1000 * (datetime.now(timezone.utc) - timedelta(seconds=2)).timestamp())
            self.assertEqual(self.upload(**{'X-NETTRA-DETECTED-AT-MS': '0'}).status_code, 400)
            self.assertEqual(self.upload(**{'X-NETTRA-DETECTED-AT-MS': str(detected_at)}).json['status'], 'accepted')
            poll = self.client.post('/evidence/recorder/poll', headers=self.headers,
                                    json={'cameras': [{'camera_id': 1, 'online': True}],
                                          'camera_config_protocol_version': 2, 'cloud_ingest_protocol_version': 1})
            job = poll.json['jobs'][0]
            self.assertEqual((job['camera_id'], job['pre_seconds'], job['post_seconds']), (1, 5, 10))
            self.assertEqual(round(datetime.fromisoformat(job['event_at']).timestamp() * 1000), detected_at)
            with SessionLocal() as db:
                alert_id = db.query(Alert).one().id
            url = f'/alerts/{self.shop_id}/{alert_id}/evidence'
            pending = self.client.get(url, headers=self.auth).json['evidence'][0]
            self.assertEqual((pending['status'], pending['video_status']), ('ready', 'capturing'))
            self.assertEqual(pending['photo_offset_seconds'], 0)
            self.assertIn('/weapon/', pending['photo']['url'])
            with SessionLocal() as db:
                row = db.get(AlertEvidence, job['id'])
                row.status = 'ready'
                row.manifest = dict(pre_seconds=5, post_seconds=10, photo_offset_seconds=-2,
                                    objects={'photo': {'key': 'buffered.jpg', 'size': 10},
                                             'thumbnail': {'key': 'buffered-thumb.jpg', 'size': 5},
                                             'video': {'key': 'incident.mp4', 'size': 100}})
                db.commit()
            ready = self.client.get(url, headers=self.auth).json['evidence'][0]
            self.assertEqual(ready['photo']['url'], pending['photo']['url'])
            self.assertEqual((ready['video_status'], ready['pre_seconds'], ready['post_seconds']), ('ready', 5, 10))
            self.assertEqual(ready['video']['url'], 'https://private.invalid/incident.mp4')

    def test_continuous_incident_stays_open_until_matching_clear_then_rearms(self):
        url = '/evidence/recorder/weapon-incident'
        first = self.headers['X-NETTRA-DETECTION-ID']
        second = str(uuid4())
        protocol = {'X-NETTRA-INCIDENT-POLICY': 'continuous-v1'}
        after_clear = {**protocol, 'X-NETTRA-DETECTION-ID': second}
        started = datetime.now(timezone.utc)
        with patch('weapon_api.storage'), patch('weapon_api.now', return_value=started) as clock:
            bad = self.client.get(url, headers={**self.headers, 'X-NETTRA-RECORDER-TOKEN': 'x' * 20})
            self.assertEqual(bad.status_code, 401)
            self.assertIsNone(self.client.get(url, headers=self.headers).json['incident_id'])
            self.assertEqual(self.upload(**protocol).json['incident_id'], first)
            self.assertEqual(self.upload(**protocol).json['status'], 'already_accepted')
            clock.return_value = started + timedelta(seconds=33)
            self.assertEqual(self.upload(**after_clear).json['status'], 'incident_active')
            self.assertEqual(self.client.get(url, headers=self.headers).json['incident_id'], first)
            wrong = self.client.delete(url, headers={**self.headers, 'X-NETTRA-DETECTION-ID': second})
            self.assertEqual(wrong.json['incident_id'], first)
            self.assertIsNone(self.client.delete(url, headers=self.headers).json['incident_id'])
            self.assertEqual(self.upload(**protocol).json['status'], 'already_accepted')
            self.assertEqual(self.upload(**after_clear).json['incident_id'], second)
            self.assertEqual(self.client.delete(url, headers=self.headers).json['incident_id'], second)
        with SessionLocal() as db:
            self.assertEqual(db.query(Alert).count(), 2)
            self.assertEqual(db.query(HubAlarmPhoto).count(), 2)
            self.assertEqual(db.query(AlertEvidence).count(), 2)
            self.assertEqual(db.query(Esp32Command).count(), 0)

    def enable_two_cameras(self):
        from database import EvidenceRecorder
        with SessionLocal() as db:
            db.get(EvidenceRecorder, 'ESP32-TEST').camera_ids = [1, 2]
            hub = db.get(Esp32Hub, 'ESP32-TEST')
            hub.reported_state = {**hub.reported_state, 'camera_config_revision': 'c' * 32,
                                  'cameras': [{'camera_id': 1, 'enabled': True},
                                              {'camera_id': 2, 'enabled': True}]}
            db.commit()
        return {'X-NETTRA-CAMERA-ID': '2', 'X-NETTRA-CAMERA-REVISION': 'c' * 32}

    def test_camera_enrollment_shadow_and_incidents_are_isolated(self):
        protocol = {'X-NETTRA-INCIDENT-POLICY': 'continuous-v1'}
        second = self.enable_two_cameras()
        incident_path = '/evidence/recorder/weapon-incident'
        first_id = self.headers['X-NETTRA-DETECTION-ID']
        second_id = str(uuid4())
        with patch('weapon_api.storage'):
            self.assertEqual(self.upload(**protocol).json['incident_id'], first_id)
            self.assertEqual(self.upload(**second, **protocol).status_code, 403)
            with patch.dict(os.environ, {'NETTRA_WEAPON_USE_ENROLLED_CAMERAS': '1', 'NETTRA_WEAPON_SHADOW_CAMERAS': '2'}):
                self.assertEqual(self.upload(**second, **protocol).status_code, 403)
                self.assertEqual(self.client.get(incident_path, headers=self.headers).json['incident_id'], first_id)
            with patch.dict(os.environ, {'NETTRA_WEAPON_USE_ENROLLED_CAMERAS': '1'}):
                self.assertEqual(self.upload(**{**second, 'X-NETTRA-CAMERA-REVISION': 'factory'}, **protocol).status_code, 403)
                self.assertEqual(self.upload(**second, **protocol, **{'X-NETTRA-DETECTION-ID': second_id}).json['incident_id'], second_id)
                wrong = self.client.delete(incident_path, headers={**self.headers, **second})
                self.assertEqual(wrong.json['incident_id'], second_id)
                clear = self.client.delete(incident_path, headers={**self.headers, **second, 'X-NETTRA-DETECTION-ID': second_id})
                self.assertIsNone(clear.json['incident_id'])
                self.assertEqual(self.client.get(incident_path, headers=self.headers).json['incident_id'], first_id)
        with SessionLocal() as db:
            alerts = {a.id: a.event_type for a in db.query(Alert)}
            self.assertEqual(set(alerts.values()), {'possible-handgun-1', 'possible-handgun-2'})
            for kind in (HubAlarmPhoto, AlertEvidence):
                self.assertEqual({(alerts[r.alert_id], r.camera_id) for r in db.query(kind)},
                                 {('possible-handgun-1', 1), ('possible-handgun-2', 2)})

    def test_rechecks_camera_revision_after_snapshot_upload(self):
        second = self.enable_two_cameras()

        def replace_camera(*_args):
            with SessionLocal() as db:
                hub = db.get(Esp32Hub, 'ESP32-TEST')
                hub.reported_state = {**hub.reported_state, 'camera_config_revision': 'd' * 32}
                db.commit()
            return {}

        with (patch.dict(os.environ, {'NETTRA_WEAPON_USE_ENROLLED_CAMERAS': '1'}),
              patch('weapon_api.store_snapshot', side_effect=replace_camera)):
            result = self.upload(**second, **{'X-NETTRA-INCIDENT-POLICY': 'continuous-v1'})
        self.assertEqual(result.status_code, 403)
        with SessionLocal() as db:
            self.assertEqual(db.query(Alert).count(), 0)
            self.assertEqual(db.query(AlarmPushDelivery).count(), 0)
