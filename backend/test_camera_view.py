"""Verify durable two-camera incidents with no real notifications or hub commands."""
from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch

import test_esp32 as fixture
from test_esp32_cameras import multicamera_state
from test_evidence import ENV as STORAGE_ENV
from alarm_push import deliver_pending_alarm_pushes
from database import Alert, AlertEvidence, AlarmPushDelivery, Esp32Command, PushToken, SessionLocal, Shop


class CameraViewTests(unittest.TestCase):
    sync = fixture.Esp32Tests.sync
    status = fixture.Esp32Tests.status

    def setUp(self):
        fixture.Esp32Tests.setUp(self)
        self.env = patch.dict(os.environ, {**STORAGE_ENV, 'NETTRA_CAMERA_VIEW_PILOT': 'ESP32-TEST:1,2'})
        self.env.start()
        self.addCleanup(self.env.stop)
        state = multicamera_state(enabled=True)
        state['cameras'][0]['video_blind_hint'] = 13
        self.assertEqual(self.sync(state).status_code, 200)
        reply = self.client.put(f'/shop/{self.shop_id}/evidence-recorder', headers=self.auth,
                                json={'enabled': True, 'camera_ids': [1, 2]})
        self.assertEqual(reply.status_code, 200)
        self.recorder = {'X-NETTRA-RECORDER-SERIAL': 'ESP32-TEST', 'X-NETTRA-RECORDER-TOKEN': reply.json['token']}
        self.stamp = int(datetime.now(timezone.utc).timestamp() * 1000) - 3000
        with SessionLocal() as db:
            owner = db.get(Shop, self.shop_id).user_id
            db.add(PushToken(id='fixture-token', user_id=owner, expo_push_token='ExpoPushToken[fixture]'))
            db.commit()

    def report(self, state, camera=1, delta=0, revision='factory', headers=None):
        return self.client.post('/evidence/recorder/camera-view', headers=headers or self.recorder,
                                json={'camera_id': camera, 'state': state, 'revision': revision,
                                      'observed_at_ms': self.stamp + delta})

    def test_blockage_dropout_and_restoration_are_independent_and_durable(self):
        poll = self.client.post('/evidence/recorder/poll', headers=self.recorder, json={'cameras': []})
        self.assertEqual(poll.json['camera_view']['1']['hint'], 13)
        self.assertEqual(self.report('blocked').status_code, 200)
        self.assertEqual(self.report('blocked').json['status'], 'already_observed')
        self.assertEqual(self.report('blocked', camera=2, delta=100).status_code, 200)
        self.assertEqual(self.report('unavailable', delta=200).status_code, 200)
        states = self.status()['cameras']
        self.assertEqual(states[0]['view_state'], 'unavailable')
        self.assertTrue(states[0]['view_blockage_open'])
        self.assertEqual(states[1]['view_state'], 'blocked')
        self.assertEqual(self.report('healthy', delta=150).json['status'], 'already_observed')
        self.assertEqual(self.report('healthy', delta=300).status_code, 200)
        self.assertEqual(self.report('healthy', delta=400).status_code, 200)
        self.assertFalse(self.status()['cameras'][0]['view_blockage_open'])
        self.assertTrue(self.status()['cameras'][1]['view_blockage_open'])
        with SessionLocal() as db:
            self.assertEqual(sorted(row.event_type for row in db.query(Alert).all()),
                             ['camera-view-blocked-1', 'camera-view-blocked-2', 'camera-view-restored-1'])
            self.assertEqual(db.query(AlarmPushDelivery).count(), 3)
            self.assertEqual(db.query(Esp32Command).count(), 0)
            self.assertEqual(sorted(row.camera_id for row in db.query(AlertEvidence).all()), [1, 2])

    def test_revocation_stale_observations_and_legacy_arbitration(self):
        wrong = dict(self.recorder, **{'X-NETTRA-RECORDER-TOKEN': 'wrong-token-one-two-three-four'})
        self.assertEqual(self.report('blocked', headers=wrong).status_code, 401)
        self.assertEqual(self.report('blocked', revision='b' * 32).status_code, 409)
        self.assertEqual(self.report('blocked', delta=-60000).status_code, 409)
        self.assertEqual(self.report('healthy').status_code, 200)
        legacy = self.client.post('/esp32/device/camera-advisory', headers=self.device,
                                  json={'camera_id': 1, 'event_id': 'legacy-duplicate'})
        self.assertEqual(legacy.json['status'], 'suppressed')
        self.assertEqual(self.report('blocked', delta=100).status_code, 200)
        with patch('os.environ', {**os.environ, 'NETTRA_CAMERA_VIEW_PILOT': 'ESP32-TEST:2'}):
            self.assertEqual(self.report('healthy', delta=200).status_code, 400)
            self.assertNotIn('view_state', self.status()['cameras'][0])

    def test_push_timeout_on_view_notice_is_not_replayed(self):
        self.assertEqual(self.report('blocked').status_code, 200)
        with patch('builtins.print'):
            with patch('app.send_expo_push_messages', side_effect=TimeoutError) as push:
                deliver_pending_alarm_pushes(push)
                deliver_pending_alarm_pushes(push)
                self.assertEqual(push.call_count, 1)
        with SessionLocal() as db:
            row = db.query(AlarmPushDelivery).one()
            self.assertEqual(row.status, 'uncertain')
            row.status = 'sending'
            row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        with patch('app.send_expo_push_messages') as push:
            deliver_pending_alarm_pushes(push)
            push.assert_not_called()
