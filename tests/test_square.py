import base64
import hashlib
import hmac
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from app.main import app
from app.config import Settings, get_settings
from app.auth import get_auth_client
from app.routes.bookings import get_booking_db
from app.routes.square import process, finish


class SquareTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(_env_file=None, square_booking_payments_enabled=True,
            square_sandbox_access_token='private-token', square_sandbox_application_id='app-id', square_sandbox_location_id='location',
            square_sandbox_webhook_signature_key='signature-secret', square_webhook_url='https://example.com/api/square/webhook')
        self.db = Mock()
        self.auth = Mock()
        self.owner = str(uuid4())
        self.auth.auth.get_user.return_value = SimpleNamespace(user=SimpleNamespace(id=self.owner,email='test@example.com',email_confirmed_at='yes'))
        app.dependency_overrides[get_settings] = lambda:self.settings
        app.dependency_overrides[get_booking_db] = lambda:self.db
        app.dependency_overrides[get_auth_client] = lambda:self.auth
        self.client=TestClient(app)
        self.client.cookies.set('fh_access','session')
        self.client.headers['X-Fieldhouse-Request']='1'
        self.attempt={'id':str(uuid4()),'status':'processing','source_id':'card-token','amount_cents':20000,
                      'location_id':'location','created_at':datetime.now(timezone.utc).isoformat()}
        self.payment={'id':'square-payment','status':'COMPLETED','source_type':'CARD','reference_id':self.attempt['id'],
                      'location_id':'location','amount_money':{'amount':20000,'currency':'USD'}}

    def tearDown(self):
        app.dependency_overrides.clear(); self.client.close()

    def test_config_never_returns_secrets_and_production_disabled(self):
        result=self.client.get('/api/square/config')
        self.assertTrue(result.json()['enabled'])
        self.assertNotIn('private-token',result.text)
        self.assertNotIn('signature-secret',result.text)
        self.settings.square_environment='production'
        self.assertFalse(self.client.get('/api/square/config').json()['enabled'])

    def test_clinic_checkout_requires_birth_date_and_saves_named_answers(self):
        field_id = str(uuid4())
        field = {'id': field_id, 'label': 'Jersey size'}
        clinic = {'id': str(uuid4()), 'name': 'Test Clinic', 'category': 'clinic', 'published': True,
                  'program_data': {'sessions': ['11/29/26'], 'price_options': [{'label': 'Clinic', 'price_cents': 4500}],
                                   'registration_fields': [field]}}
        offerings, registrations = Mock(), Mock()
        self.db.table.side_effect = {'offerings': offerings, 'camp_registrations': registrations}.__getitem__
        offerings.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [clinic]
        find_registration = registrations.select.return_value.eq.return_value.limit.return_value.execute
        find_registration.return_value.data = []
        path = '/api/square/camp-checkout'
        body = dict(request_id=str(uuid4()), service_slug='test-clinic', session_label='11/29/26',
                    price_label='Clinic', guardian_name='Test Guardian', guardian_email='guardian@example.com',
                    guardian_phone='631-555-0123', participant_name='Test Player', participant_grade='Grade 4',
                    waiver_confirmed=True)
        self.assertEqual(self.client.post(path, json=body).status_code, 422)
        body['participant_birth_date'] = '2016-08-14'
        self.assertEqual(self.client.post(path, json=body).status_code, 422)
        body['registration_answers'] = {field_id: ' Youth M '}
        self.assertEqual(self.client.post(path, json=body | {'participant_birth_date': '2099-01-01'}).status_code, 422)
        self.assertEqual(self.client.post(path, json=body | {'registration_answers': {str(uuid4()): 'Youth M'}}).status_code, 422)
        self.db.rpc.assert_not_called()

        saved = body | {'offering_id': clinic['id'], 'amount_cents': 4500, 'status': 'awaiting_payment',
                        'registration_answers': [field | {'value': 'Youth M'}]}
        self.db.rpc.return_value.execute.return_value.data = body['request_id']
        find_registration.side_effect = [SimpleNamespace(data=[]), SimpleNamespace(data=[saved])]
        checkout_url = 'https://sandbox.square.link/test-clinic'
        with patch('app.routes.square.square_request', return_value=(200, {'payment_link': {'order_id': 'test', 'url': checkout_url}})) as square:
            result = self.client.post(path, json=body)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {'checkout_url': checkout_url})
            self.assertNotIn('2016-08-14', str(square.call_args))
            self.assertNotIn('Youth M', str(square.call_args))
        rpc_name, rpc_args = self.db.rpc.call_args.args
        self.assertEqual(rpc_name, 'begin_clinic_registration')
        self.assertEqual(rpc_args['p_participant_birth_date'], '2016-08-14')
        self.assertEqual(rpc_args['p_registration_answers'], [field | {'value': 'Youth M'}])

        find_registration.side_effect = None
        find_registration.return_value.data = [saved | {'payment_link_url': checkout_url}]
        clinic['program_data']['registration_fields'] = []
        self.assertEqual(self.client.post(path, json=body).json(), {'checkout_url': checkout_url})
        self.assertEqual(self.client.post(path, json=body | {'registration_answers': {field_id: 'Youth S'}}).status_code, 409)
        find_registration.return_value.data[0]['removed_at'] = '2026-11-29T20:00:00Z'
        removed = self.client.post(path, json=body)
        self.assertEqual(removed.status_code, 409)
        self.assertIn('was removed', removed.json()['detail'])
        self.db.rpc.assert_called_once()

        clinic['program_data']['registration_fields'] = [field]
        retry = body | {'request_id': str(uuid4())}
        find_registration.side_effect = [SimpleNamespace(data=[]), SimpleNamespace(data=[saved | {'payment_link_url': checkout_url}])]
        with patch('app.routes.square.square_request') as square:
            self.assertEqual(self.client.post(path, json=retry).json(), {'checkout_url': checkout_url})
            square.assert_not_called()
        self.assertEqual(self.db.rpc.call_args.args[1]['p_id'], retry['request_id'])
        registrations.select.return_value.eq.assert_called_with('request_id', body['request_id'])

        paid = saved | {'payment_link_url': checkout_url, 'status': 'paid'}
        find_registration.side_effect = [SimpleNamespace(data=[]), SimpleNamespace(data=[paid])]
        response = self.client.post(path, json=retry)
        self.assertEqual(response.status_code, 409)
        self.assertIn('already been paid', response.json()['detail'])

    @patch('app.routes.square.require_square')
    @patch('app.routes.square.square_request')
    def test_free_program_registration_confirms_without_square(self, square_request, require_square):
        self.settings.square_booking_payments_enabled = False
        offerings, registrations = Mock(), Mock()
        self.db.table.side_effect = {'offerings': offerings, 'camp_registrations': registrations}.__getitem__
        lookup = registrations.select.return_value.eq.return_value.limit.return_value.execute
        path = '/api/square/camp-checkout'
        for category, rpc in [('camp', 'reserve_camp_registration'), ('clinic', 'begin_clinic_registration')]:
            with self.subTest(category=category):
                self.db.rpc.reset_mock()
                program = {'id': str(uuid4()), 'name': 'Free program', 'category': category, 'published': True,
                           'program_data': {'sessions': ['July 13'], 'price_options': [{'label': 'General', 'price_cents': 0}]}}
                offerings.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [program]
                body = dict(request_id=str(uuid4()), service_slug='free-program', session_label='July 13',
                            price_label='General', expected_amount_cents=0, guardian_name='Test Guardian',
                            guardian_email='guardian@example.com', guardian_phone='631-555-0123',
                            participant_name='Test Player', participant_grade='Grade 4', waiver_confirmed=True)
                birth_date = '2016-08-14' if category == 'clinic' else None
                saved = body | {'offering_id': program['id'], 'amount_cents': 0, 'status': 'confirmed',
                                'participant_birth_date': birth_date, 'registration_answers': []}
                lookup.side_effect = [SimpleNamespace(data=[]), SimpleNamespace(data=[saved]), SimpleNamespace(data=[saved])]
                self.db.rpc.return_value.execute.return_value.data = body['request_id']
                body['participant_birth_date'] = birth_date
                self.assertEqual(self.client.post(path, json=body | {'waiver_confirmed': False}).status_code, 422)
                for _ in range(2):
                    result = self.client.post(path, json=body)
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json(), {'status': 'confirmed'})
                self.db.rpc.assert_called_once()
                self.assertEqual(self.db.rpc.call_args.args[0], rpc)
                self.assertEqual(self.db.rpc.call_args.args[1]['p_amount_cents'], 0)
                lookup.side_effect = None
                lookup.return_value.data = []
                reserve = self.db.rpc.return_value.execute
                reserve.side_effect = APIError({'code': 'P0001', 'message': 'Camp session is full.'})
                full = self.client.post(path, json=body | {'request_id': str(uuid4())})
                self.assertEqual(full.status_code, 409)
                self.assertIn('session is full', full.json()['detail'])
                reserve.side_effect = None
                program['program_data']['price_options'][0]['price_cents'] = 1500
                self.assertEqual(self.client.post(path, json=body).status_code, 409)
        square_request.assert_not_called()
        require_square.assert_not_called()

    def test_success_and_retries_use_durable_key_amount_and_source(self):
        self.db.rpc.return_value.execute.return_value.data={'status':'completed'}
        with patch('app.routes.square.square_request',return_value=(200,{'payment':self.payment})) as api:
            self.assertEqual(process(self.db,self.settings,self.attempt)['status'],'completed')
            self.assertEqual(api.call_args.args[3]['idempotency_key'],self.attempt['id'])
            self.assertEqual(api.call_args.args[3]['amount_money']['amount'],20000)
        self.assertEqual(self.db.rpc.call_args.args[1]['p_completed'],True)

    def test_incomplete_and_mismatched_payments_never_approve(self):
        for changes in [{'amount_money':{'amount':1,'currency':'USD'}},{'location_id':'other'},
                        {'reference_id':'other'},{'source_type':'CASH'}]:
            with self.assertRaises(Exception):finish(self.db,self.attempt,self.payment|changes)
        self.assertEqual(finish(self.db,self.attempt,self.payment|{'status':'APPROVED'}),{'status':'processing'})
        self.db.rpc.assert_not_called()

    def test_decline_releases_attempt_but_unknown_errors_do_not(self):
        with patch('app.routes.square.square_request',return_value=(400,{'errors':[{'code':'CARD_DECLINED'}]})):
            process(self.db,self.settings,self.attempt)
        self.assertFalse(self.db.rpc.call_args.args[1]['p_completed'])
        self.db.reset_mock()
        with patch('app.routes.square.square_request',return_value=(500,{'errors':[{'code':'INTERNAL_SERVER_ERROR'}]})):
            with self.assertRaises(Exception):process(self.db,self.settings,self.attempt)
        self.db.rpc.assert_not_called()

    def test_payment_requires_session_csrf_and_rejects_cash_source(self):
        body={'request_id':str(uuid4()),'booking_ids':[str(uuid4())],'source_id':'CASH','expected_amount_cents':20000}
        self.assertEqual(self.client.post('/api/square/pay',json=body).status_code,422)
        self.client.headers.pop('X-Fieldhouse-Request')
        self.assertEqual(self.client.post('/api/square/pay',json=body|{'source_id':'token'}).status_code,403)
        self.client.cookies.clear()
        self.assertEqual(self.client.post('/api/square/pay',json=body).status_code,401)
        self.db.rpc.assert_not_called()

    def test_quote_uses_owner_and_database_price(self):
        self.db.table.return_value.select.return_value.eq.return_value.in_.return_value.execute.return_value.data=[
            {'id':'id','total_price_cents':20000,'starts_at':'2099-01-01T00:00:00Z','status':'pending','payment_status':'unpaid','square_attempt_id':None}]
        result=self.client.post('/api/square/quote',json={'booking_ids':[str(uuid4())]})
        self.assertEqual(result.json()['amount_cents'],20000)
        self.assertEqual(result.json()['billing_contact']['email'],'test@example.com')
        self.db.table.return_value.select.return_value.eq.assert_called_with('customer_user_id',self.owner)

    def test_webhook_verifies_signature_then_retrieves_payment(self):
        body=json.dumps({'type':'payment.updated','data':{'object':{'payment':{'id':'square-payment'}}}})
        self.assertEqual(self.client.post('/api/square/webhook',content=body).status_code,403)
        signature=base64.b64encode(hmac.new(b'signature-secret',(self.settings.square_webhook_url+body).encode(),hashlib.sha256).digest()).decode()
        self.db.table.return_value.select.return_value.eq.return_value.execute.return_value.data=[self.attempt]
        with patch('app.routes.square.square_request',return_value=(200,{'payment':self.payment})) as api:
            result=self.client.post('/api/square/webhook',content=body,headers={'x-square-hmacsha256-signature':signature})
        self.assertEqual(result.status_code,200)
        api.assert_called_once_with(self.settings,'GET','/payments/square-payment')
        self.assertTrue(self.db.rpc.call_args.args[1]['p_completed'])

    def test_square_reservation_stays_pending_until_payment(self):
        self.db.rpc.return_value.execute.return_value.data={'bookings':[]}
        payload=dict(request_id=str(uuid4()), service='full-field',starts_at='2099-01-01T10:00:00-05:00',
                     first_name='Test',last_name='User',email='test@example.com',phone_number='6315550123',
                     party_size=1,payment_method='square',expected_total_cents=20000)
        self.assertEqual(self.client.post('/api/bookings',json=payload).status_code,201)
        saved=self.db.rpc.call_args.args[1]['p_request']
        self.assertEqual(saved['payment_method'],'other')
        self.assertEqual(saved['requested_payment_method'],'square')
        self.assertNotIn('status',saved)
