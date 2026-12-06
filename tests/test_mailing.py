import smtplib
import unittest
from base64 import b64encode
from datetime import datetime, timezone
from os import environ
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID, uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import get_auth_client
from app.config import Settings, get_settings
from app.main import app
from app.routes.bookings import get_booking_db
from app.routes.mailing import (
    CampaignAttachment, CampaignDraft, broadcast_message, create_campaign,
    decode_attachments, recipient_hash, send_batch, send_recipient, sending_configured, unsubscribe_recipient,
)


class MailingTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(_env_file=None, site_url='https://example.com', smtp_password='test-key',
                                 smtp_username='updates@example.com', mailing_signing_key='test-signing-key')
        self.db = Mock()
        self.campaign = {'id': str(uuid4()), 'subject': 'Clinic update', 'message': 'We start at 10 AM.',
                         'audience': 'all', 'recipients': ['a@example.com', 'b@example.com'],
                         'created_at': datetime.now(timezone.utc).isoformat()}
        self.id = UUID(self.campaign['id'])

    def test_staff_gate_prevents_unauthenticated_recipient_access(self):
        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_booking_db] = lambda: self.db
        app.dependency_overrides[get_auth_client] = lambda: Mock()
        self.addCleanup(app.dependency_overrides.clear)
        with TestClient(app) as client:
            self.assertEqual(client.get('/api/mailing/staff/contacts').status_code, 401)
        self.db.table.assert_not_called()

    @patch('app.routes.mailing.campaign_progress', return_value={'total': 1})
    @patch('app.routes.mailing.mailing_contacts')
    @patch('app.routes.mailing.saved_campaign')
    def test_campaign_snapshots_all_eligible_addresses_and_rejects_freeform_addresses(self, saved, contacts, progress):
        contacts.return_value = [{'email': 'a@example.com', 'unsubscribed': False},
                                 {'email': 'b@example.com', 'unsubscribed': True}]
        draft = CampaignDraft(id=self.id, audience='all', subject=self.campaign['subject'], message=self.campaign['message'])
        saved.side_effect = [None, self.campaign | {'recipients': ['a@example.com']}, None]
        self.assertEqual(create_campaign(draft, self.db, self.settings), {'total': 1})
        self.assertEqual(self.db.table.return_value.upsert.call_args.args[0]['recipients'], ['a@example.com'])
        selected = draft.model_copy(update={'audience': 'selected', 'emails': ['unlisted@example.com']})
        with self.assertRaises(HTTPException) as error:
            create_campaign(selected, self.db, self.settings)
        self.assertEqual(error.exception.status_code, 409)

    @patch('app.routes.mailing.campaign_progress', return_value={'total': 2})
    @patch('app.routes.mailing.mailing_contacts', return_value=[{'email': 'a@example.com', 'unsubscribed': False}])
    @patch('app.routes.mailing.saved_campaign')
    def test_campaign_saves_attachments_and_rejects_changes_to_the_same_send(self, saved, contacts, progress):
        file = CampaignAttachment(filename='Clinic flyer.pdf', content_base64=b64encode(b'%PDF-1.7\nFlyer').decode())
        stored = self.campaign | {'attachments': [file.model_dump()]}
        saved.side_effect = [None, stored, stored]
        draft = CampaignDraft(id=self.id, audience='all', subject=self.campaign['subject'],
                              message=self.campaign['message'], attachments=[file])
        create_campaign(draft, self.db, self.settings)
        self.assertEqual(self.db.table.return_value.upsert.call_args.args[0]['attachments'], stored['attachments'])
        with self.assertRaises(HTTPException) as error:
            create_campaign(draft.model_copy(update={'attachments': []}), self.db, self.settings)
        self.assertEqual(error.exception.status_code, 409)

    def test_attachment_validation_checks_type_filename_and_combined_size(self):
        file = CampaignAttachment(filename='Flyer.pdf', content_base64=b64encode(b'%PDF-1.7\nData').decode())
        self.assertEqual(decode_attachments([file]), [('Flyer.pdf', 'application/pdf', b'%PDF-1.7\nData')])
        for changes in [{'filename': '../Flyer.pdf'}, {'filename': 'Flyer.exe'}, {'filename': 'Flyer.png'},
                        {'content_base64': '!!!!'}]:
            with self.subTest(changes=changes), self.assertRaises(HTTPException) as error:
                decode_attachments([file.model_copy(update=changes)])
            self.assertEqual(error.exception.status_code, 422)
        big = file.model_copy(update={'content_base64': b64encode(b'%PDF-' + b' ' * 1_700_000).decode()})
        with self.assertRaises(HTTPException) as error:
            decode_attachments([big, big])
        self.assertEqual(error.exception.status_code, 413)

    @patch('app.routes.mailing.campaign_progress', return_value={'next_batch': None})
    @patch('app.routes.mailing.saved_campaign')
    @patch('app.routes.mailing.delivery_states', side_effect=[{}, {0: 'accepted', 1: 'skipped'}])
    @patch('app.routes.mailing.smtp_connection')
    def test_batch_skips_new_opt_out_and_does_not_resend_delivered_email(self, connect, states, saved, progress):
        tables = {name: Mock() for name in ['mailing_deliveries', 'mailing_unsubscribes']}
        self.db.table.side_effect = tables.__getitem__
        pdf, image = b'%PDF-1.7\nFlyer', b'\x89PNG\r\n\x1a\nFlyer image'
        saved.return_value = self.campaign | {'attachments': [
            {'filename': 'Clinic flyer.pdf', 'content_base64': b64encode(pdf).decode()},
            {'filename': 'Clinic photo.png', 'content_base64': b64encode(image).decode()},
        ]}
        deliveries = tables['mailing_deliveries']
        deliveries.upsert.return_value.execute.return_value.data = [{'campaign_id': str(self.id)}]
        suppression = tables['mailing_unsubscribes'].select.return_value.in_.return_value
        suppression.execute.return_value.data = [{'recipient_hash': recipient_hash('b@example.com')}]
        connection = connect.return_value = MagicMock()
        server = connection.__enter__.return_value
        for _ in range(2):
            send_batch(self.id, 0, self.db, self.settings)
        server.send_message.assert_called_once()
        self.assertEqual(server.send_message.call_args.kwargs['to_addrs'], ['a@example.com'])
        self.assertEqual(server.send_message.call_args.args[0]['To'], 'a@example.com')
        message = server.send_message.call_args.args[0]
        self.assertEqual([(part.get_filename(), part.get_content_type(), part.get_payload(decode=True))
                          for part in message.iter_attachments()],
                         [('Clinic flyer.pdf', 'application/pdf', pdf), ('Clinic photo.png', 'image/png', image)])
        self.assertEqual([item.args[0]['status'] for item in deliveries.upsert.call_args_list], ['skipped', 'sending'])
        deliveries.update.assert_called_once_with({'status': 'accepted'})

    def test_uncertain_smtp_attempt_keeps_its_claim_and_does_not_repeat(self):
        server = Mock()
        claims = self.db.table.return_value.upsert.return_value.execute
        claims.side_effect = [SimpleNamespace(data=[{'campaign_id': str(self.id)}]), SimpleNamespace(data=[])]
        server.send_message.side_effect = smtplib.SMTPServerDisconnected('Disconnected during send')
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            send_recipient(self.db, self.campaign, 0, server, self.settings)
        send_recipient(self.db, self.campaign, 0, server, self.settings)
        server.send_message.assert_called_once()
        self.db.table.return_value.update.assert_not_called()
        self.db.table.return_value.delete.assert_not_called()

    def test_quota_rejection_releases_claim_before_resuming(self):
        server = Mock()
        self.db.table.return_value.upsert.return_value.execute.return_value.data = [{'campaign_id': str(self.id)}]
        server.send_message.side_effect = smtplib.SMTPDataError(550, b'5.4.5 Daily user sending limit exceeded')
        with self.assertRaises(HTTPException) as error:
            send_recipient(self.db, self.campaign, 0, server, self.settings)
        self.assertEqual(error.exception.status_code, 503)
        self.db.table.return_value.delete.assert_called_once()
        self.db.table.return_value.update.assert_not_called()

    def test_unsubscribe_header_trims_whitespace_from_site_url_environment_variable(self):
        with patch.dict(environ, {'SITE_URL': 'https://example.com/\r\n'}):
            settings = Settings(_env_file=None, smtp_username='updates@example.com', mailing_signing_key='test-signing-key')
        message = broadcast_message('a@example.com', self.campaign, settings)
        digest = recipient_hash('a@example.com')
        self.assertTrue(message['List-Unsubscribe'].startswith(f'<https://example.com/api/mailing/unsubscribe/{digest}.'))

    def test_sending_disabled_when_site_url_contains_an_embedded_line_break(self):
        settings = self.settings.model_copy(update={'site_url': 'https://exam\nple.com'})
        self.assertFalse(sending_configured(settings))

    def test_unsubscribe_is_signed_and_human_get_does_not_change_preferences(self):
        message = broadcast_message('a@example.com', self.campaign, self.settings)
        token = message['List-Unsubscribe'].strip('<>').rsplit('/', 1)[1]
        self.assertEqual(unsubscribe_recipient(token, self.settings), recipient_hash('a@example.com'))
        app.dependency_overrides[get_settings] = lambda: self.settings
        app.dependency_overrides[get_booking_db] = lambda: self.db
        self.addCleanup(app.dependency_overrides.clear)
        with TestClient(app) as client:
            path = f'/api/mailing/unsubscribe/{token}'
            self.assertEqual(client.get(path).status_code, 200)
            self.db.table.assert_not_called()
            self.assertEqual(client.post(path[:-1] + ('0' if token[-1] != '0' else '1')).status_code, 404)
            self.assertEqual(client.post(path).status_code, 200)
        self.assertEqual(self.db.table.return_value.upsert.call_args.args[0], {'recipient_hash': recipient_hash('a@example.com')})
