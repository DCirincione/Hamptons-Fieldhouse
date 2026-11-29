import unittest
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import Response
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.config import Settings, get_settings
from app.main import app
from app.routes.contact import ContactReadState, get_contact_db, set_message_read_state, staff_messages


class ContactTurnstileTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(_env_file=None, site_url='https://www.hamptonsfieldhouse.com',
                                 turnstile_site_key='widget-key', turnstile_secret_key='verification-key')
        self.db = Mock()
        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_contact_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        verify = patch('app.routes.contact.httpx.post')
        alert = patch('app.routes.contact.send_contact_notification')
        self.verify = verify.start()
        self.alert = alert.start()
        self.addCleanup(verify.stop)
        self.addCleanup(alert.stop)
        self.result = {'success': True, 'action': 'contact', 'hostname': 'hamptonsfieldhouse.com'}
        self.verify.return_value.json.return_value = self.result
        self.message = dict(first_name='Test', last_name='Visitor', phone_number='631-555-0123',
                            email='visitor@example.com', message='I have a question about a rental.')
        self.path = '/api/contact-messages'

    def test_accepts_verified_token_and_only_exposes_public_key(self):
        page = self.client.get('/contact')
        self.assertIn('data-sitekey="widget-key"', page.text)
        self.assertNotIn('verification-key', page.text)
        self.assertEqual(self.client.post(self.path, json=self.message | {'turnstile_token': 'token'}).status_code, 201)
        self.verify.assert_called_once_with('https://challenges.cloudflare.com/turnstile/v0/siteverify',
                                            json={'secret': 'verification-key', 'response': 'token'}, timeout=5)
        self.db.table.return_value.insert.assert_called_once_with(
            self.message | {'turnstile_token_hash': sha256(b'token').hexdigest()}, returning='minimal')
        self.alert.assert_called_once()

    def test_contact_handler_loads_before_deferred_turnstile_callback(self):
        page = self.client.get('/contact').text
        self.assertIn('<form id="contact-form" method="post">', page)
        self.assertIn('type="submit" disabled', page)
        self.assertLess(page.index('/assets/contact.js'), page.index('&amp;onload=onContactTurnstileLoad'))

    def test_blocks_unverified_submissions_before_storage_and_email(self):
        self.assertEqual(self.client.post(self.path, json=self.message).status_code, 400)
        self.verify.assert_not_called()
        for invalid in ({'success': False}, {'action': 'other_form'}, {'hostname': 'example.net'}):
            with self.subTest(invalid=invalid):
                self.verify.return_value.json.return_value = self.result | invalid
                self.assertEqual(self.client.post(self.path, json=self.message | {'turnstile_token': 'token'}).status_code, 400)
        self.verify.side_effect = httpx.ConnectError('unavailable')
        self.assertEqual(self.client.post(self.path, json=self.message | {'turnstile_token': 'token'}).status_code, 503)
        self.db.table.assert_not_called()
        self.alert.assert_not_called()

    def test_replayed_token_cannot_send_a_second_email(self):
        self.db.table.return_value.insert.return_value.execute.side_effect = APIError({
            'code': '23505', 'message': 'duplicate key value violates unique constraint "contact_messages_turnstile_token_hash_idx"',
        })
        self.assertEqual(self.client.post(self.path, json=self.message | {'turnstile_token': 'token'}).status_code, 400)
        self.alert.assert_not_called()

    def test_supports_rollout_before_turnstile_keys_are_added(self):
        self.settings = Settings(_env_file=None, turnstile_site_key='', turnstile_secret_key='')
        self.assertNotIn('id="contact-turnstile"', self.client.get('/contact').text)
        self.assertEqual(self.client.post(self.path, json=self.message).status_code, 201)
        self.verify.assert_not_called()
        self.db.table.return_value.insert.assert_called_once_with(self.message, returning='minimal')


class ContactAdminTests(unittest.TestCase):
    def test_staff_messages_are_requested_newest_first(self):
        rows = [{'id': '1', 'first_name': 'Pat', 'last_name': 'Lee', 'created_at': '2026-10-21T12:00:00Z'}]
        db = Mock()
        query = db.table.return_value.select.return_value.order.return_value.limit.return_value
        query.execute.return_value = SimpleNamespace(data=rows)
        response = Response()

        self.assertEqual(staff_messages(response, db), rows)
        db.table.assert_called_once_with('contact_messages')
        db.table.return_value.select.return_value.order.assert_called_once_with('created_at', desc=True)
        db.table.return_value.select.return_value.order.return_value.limit.assert_called_once_with(200)
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_staff_can_mark_message_read(self):
        db = Mock()
        row = {'id': '11111111-1111-1111-1111-111111111111', 'read_at': '2026-10-21T17:00:00Z'}
        query = db.table.return_value.update.return_value.eq.return_value
        query.execute.return_value = SimpleNamespace(data=[row])
        result = set_message_read_state(row['id'], ContactReadState(is_read=True), db)
        self.assertEqual(result, row)
        update = db.table.return_value.update.call_args.args[0]
        self.assertIsNotNone(update['read_at'])
        db.table.return_value.update.return_value.eq.assert_called_once_with('id', row['id'])


if __name__ == '__main__':
    unittest.main()
