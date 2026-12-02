import unittest
from datetime import datetime, timedelta, timezone

import test_esp32 as fixture
from database import Alert, SessionLocal


class AlertPagingTests(unittest.TestCase):
    sync = fixture.Esp32Tests.sync
    def setUp(self):
        fixture.Esp32Tests.setUp(self)
        now = datetime.now(timezone.utc)
        with SessionLocal() as db:
            for index in range(30):
                db.add(Alert(id=f'page-record-{index:02}', shop_id=self.shop_id,
                             event_type='intrusion' if index % 2 else 'armed',
                             timestamp=now - timedelta(seconds=index // 3)))
            db.commit()

    def test_pages_remain_stable_across_tied_times_and_new_events(self):
        path = f'/alerts/{self.shop_id}'
        first = self.client.get(path, headers=self.auth, query_string={'limit': 7})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.json['alerts']), 7)
        self.assertEqual(first.headers['Cache-Control'], 'private, no-store')
        seen = [row['id'] for row in first.json['alerts']]
        with SessionLocal() as db:
            db.add(Alert(id='new-alert', shop_id=self.shop_id, event_type='intrusion',
                         timestamp=datetime.now(timezone.utc) + timedelta(seconds=1)))
            db.commit()
        cursor = first.json['next_cursor']
        for _ in range(6):
            if not cursor:
                break
            page = self.client.get(path, headers=self.auth, query_string={'limit': 7, 'cursor': cursor})
            self.assertEqual(page.status_code, 200)
            seen.extend(row['id'] for row in page.json['alerts'])
            cursor = page.json['next_cursor']
        self.assertIsNone(cursor)
        self.assertEqual(len(seen), 30)
        self.assertEqual(len(set(seen)), len(seen))
        self.assertNotIn('new-alert', seen)
        legacy = self.client.get(path, headers=self.auth).json
        self.assertEqual(len(legacy['alerts']), 31)
        self.assertEqual(legacy['alerts'][0]['id'], 'new-alert')

    def test_filtered_page_and_direct_detail_enforce_scope(self):
        path = f'/alerts/{self.shop_id}'
        page = self.client.get(path, headers=self.auth, query_string={'limit': 5, 'view': 'alerts'})
        self.assertEqual({row['event_type'] for row in page.json['alerts']}, {'intrusion'})
        self.assertEqual(len(page.json['alerts']), 5)
        wrong_filter = self.client.get(path, headers=self.auth, query_string={
            'limit': 5, 'view': 'system', 'cursor': page.json['next_cursor'],
        })
        self.assertEqual(wrong_filter.status_code, 400)
        self.assertEqual(self.client.get(path, headers=self.auth, query_string={'cursor': 'broken!'}).status_code, 400)
        detail = self.client.get(path+'/page-record-28', headers=self.auth)
        self.assertEqual(detail.json['alert']['id'], 'page-record-28')
        self.assertEqual(detail.headers['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(path+'/page-record-28').status_code, 401)
        self.assertEqual(self.client.get(path+'/missing', headers=self.auth).status_code, 404)
