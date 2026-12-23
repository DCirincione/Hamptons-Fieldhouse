import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
from postgrest.exceptions import APIError
from pypdf import PdfReader

from app.main import app
from app.config import Settings, get_settings
from app.routes.bookings import get_booking_db
from app.auth import get_auth_client


class BookingAPITests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.settings = Settings(_env_file=None, supabase_url='', supabase_key='',
                                 supabase_service_role_key='')
        app.dependency_overrides[get_booking_db] = lambda: self.db
        app.dependency_overrides[get_settings] = lambda: self.settings
        self.auth = Mock()
        self.auth.auth.get_user.return_value = SimpleNamespace(user=SimpleNamespace(id='user-id', email='admin@example.com', email_confirmed_at='2026-10-01', app_metadata={'role':'admin'}, user_metadata={}))
        app.dependency_overrides[get_auth_client] = lambda: self.auth
        self.client = TestClient(app)
        self.client.cookies.set('fh_access','verified-session')
        self.client.headers['X-Fieldhouse-Request']='1'
        self.payload = dict(request_id=str(uuid4()), service='full-field',
                            starts_at='2026-10-15T10:00:00-04:00', first_name='Dan', last_name='Test',
                            email='dan@example.com', phone_number='631-555-0123', party_size=10,
                            payment_method='venmo', expected_total_cents=20000)

    def tearDown(self):
        app.dependency_overrides.clear()
        self.client.close()

    def test_availability_returns_only_rpc_result_and_disables_cache(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={'slots': []})
        result = self.client.get('/api/bookings/availability?service=full-field&month=2026-10-15')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.db.rpc.assert_called_once_with('booking_availability', {'p_slug': 'full-field', 'p_month': '2026-10-01'})

    def test_reservation_calls_atomic_rpc(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={'status': 'pending', 'reference': 'test'})
        result = self.client.post('/api/bookings', json=self.payload)
        self.assertEqual(result.status_code, 201)
        self.assertEqual(result.json()['status'], 'pending')
        self.assertEqual(self.db.rpc.call_args.args[0], 'reserve_customer_bookings')
        self.assertEqual(self.db.rpc.call_args.args[1]['p_request']['payment_method'], 'venmo')
        self.assertEqual(self.db.rpc.call_args.args[1]['p_user_id'], 'user-id')
        self.assertEqual(self.db.rpc.call_args.args[1]['p_request']['email'], 'admin@example.com')

    def test_conflict_and_price_change_are_recoverable(self):
        for code in ['23P01', 'P0002', 'P0003']:
            self.db.rpc.return_value.execute.side_effect = APIError({'code': code, 'message': 'private database message', 'details': '', 'hint': ''})
            response = self.client.post('/api/bookings', json=self.payload)
            self.assertEqual(response.status_code, 409)
            self.assertNotIn('private database', response.text)

    def test_invalid_data_never_reaches_database(self):
        for change in [dict(starts_at='2026-10-15T10:00:00'), dict(service='half-field'),
                       dict(payment_method='invalid'), dict(party_size=0), dict(party_size=1.2),
                       dict(email='bad'), dict(phone_number='abcdefghi'), dict(total_price_cents=1),
                       dict(extra_pizzas=21)]:
            response = self.client.post('/api/bookings', json=self.payload | change)
            self.assertEqual(response.status_code, 422, change)
        self.db.rpc.assert_not_called()

    def test_database_outage_has_no_fake_slots(self):
        self.db.rpc.return_value.execute.side_effect = APIError({'code': '55000', 'message': 'secret', 'details': '', 'hint': ''})
        response = self.client.get('/api/bookings/availability?service=full-field&month=2026-10-01')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('secret', response.text)

    def test_staff_requires_token(self):
        self.client.cookies.clear()
        for headers in [{}, {'Authorization': 'Bearer wrong'}]:
            self.assertEqual(self.client.get('/api/bookings/staff', headers=headers).status_code, 401)
            self.assertEqual(self.client.post(f'/api/bookings/staff/{uuid4()}', json={'action': 'approve'}, headers=headers).status_code, 401)
        self.db.table.assert_not_called()
        self.db.rpc.assert_not_called()

    def test_clinic_roster_requires_admin(self):
        path = '/api/bookings/staff/clinics/test-clinic/roster.pdf'
        self.auth.auth.get_user.return_value.user.app_metadata = {}
        self.assertEqual(self.client.get(path).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.get(path).status_code, 401)
        self.db.table.assert_not_called()

    def test_clinic_registration_removal_requires_admin(self):
        path = f'/api/bookings/staff/clinic-registrations/{uuid4()}'
        self.auth.auth.get_user.return_value.user.app_metadata = {}
        self.assertEqual(self.client.delete(path).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual(self.client.delete(path).status_code, 401)
        self.db.table.assert_not_called()

    def test_admin_removes_a_clinic_registration_once(self):
        registration_id = str(uuid4())
        path = f'/api/bookings/staff/clinic-registrations/{registration_id}'
        table = self.db.table.return_value
        lookup = table.select.return_value
        lookup.eq.return_value = lookup.limit.return_value = lookup
        lookup.execute.return_value.data = [{'id': registration_id, 'removed_at': None}]

        self.assertEqual(self.client.delete(path).json(), {'removed': True})
        lookup.eq.assert_any_call('id', registration_id)
        lookup.eq.assert_any_call('offerings.category', 'clinic')
        self.assertEqual(set(table.update.call_args.args[0]), {'removed_at'})
        table.update.return_value.eq.assert_called_once_with('id', registration_id)
        table.update.return_value.eq.return_value.is_.assert_called_once_with('removed_at', 'null')

        lookup.execute.return_value.data[0]['removed_at'] = '2026-11-29T20:00:00Z'
        self.assertEqual(self.client.delete(path).json(), {'removed': True})
        lookup.execute.return_value.data = []
        self.assertEqual(self.client.delete(path).status_code, 404)
        self.assertEqual(table.update.call_count, 1)

    def test_staff_registration_list_excludes_removed_entries(self):
        query = self.db.table.return_value.select.return_value
        query.is_.return_value = query.order.return_value = query.range.return_value = query
        query.execute.return_value.data = []
        response = self.client.get('/api/bookings/staff/camp-registrations')
        self.assertEqual(response.json(), [])
        query.is_.assert_called_once_with('removed_at', 'null')

    def test_admin_saves_named_registration_fields_for_clinics(self):
        field = {'id': str(uuid4()), 'label': 'Jersey size'}
        body = dict(name='Test Clinic', description='', details=[], price_cents=None,
                    duration_minutes=60, capacity=18, published=True, sort_order=10,
                    program_data={'registration_fields': [field | {'label': ' Jersey size '}]})
        table = self.db.table.return_value
        table.insert.return_value.select.return_value.execute.return_value.data = [{'id': 'clinic-id', 'slug': 'test-clinic'}]
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [{'id': 'clinic-id', 'category': 'clinic'}]
        path = '/api/bookings/staff/offerings'
        self.assertEqual(self.client.post(path, json=body | {'slug': 'test-clinic', 'category': 'clinic'}).status_code, 201)
        self.assertEqual(table.insert.call_args.args[0]['program_data']['registration_fields'], [field])
        self.assertEqual(self.client.put(f'{path}/test-clinic', json=body).status_code, 200)
        self.assertEqual(table.update.call_args.args[0]['program_data']['registration_fields'], [field])
        self.assertEqual(self.client.post(path, json=body | {'slug': 'test-camp', 'category': 'camp'}).status_code, 422)
        duplicate = body | {'program_data': {'registration_fields': [field, field | {'id': str(uuid4()), 'label': 'jersey SIZE'}]}}
        self.assertEqual(self.client.put(f'{path}/test-clinic', json=duplicate).status_code, 422)

    def test_admin_creates_and_updates_free_programs(self):
        table = self.db.table.return_value
        table.insert.return_value.select.return_value.execute.return_value.data = [{'id': 'program-id', 'slug': 'test-program'}]
        lookup = table.select.return_value.eq.return_value.limit.return_value.execute
        options = [{'label': 'General admission', 'price_cents': 0}]
        body = dict(name='Test Program', description='', details=[], price_cents=None,
                    duration_minutes=60, published=True, sort_order=10,
                    program_data={'sessions': ['July 13'], 'price_options': options})
        path = '/api/bookings/staff/offerings'
        for category in ('camp', 'clinic'):
            with self.subTest(category=category):
                lookup.return_value.data = [{'id': 'program-id', 'category': category}]
                self.assertEqual(self.client.post(path, json=body | {'slug': 'test-program', 'category': category}).status_code, 201)
                self.assertEqual(table.insert.call_args.args[0]['program_data']['price_options'], options)
                self.assertEqual(self.client.put(f'{path}/test-program', json=body).status_code, 200)
                self.assertEqual(table.update.call_args.args[0]['program_data']['price_options'], options)

    def test_clinic_roster_downloads_a_date_or_all_dates(self):
        offerings = Mock()
        rows = Mock()
        self.db.table.side_effect = {'offerings': offerings, 'camp_registrations': rows}.__getitem__
        offering_query = offerings.select.return_value
        offering_query.eq.return_value = offering_query
        offering_query.limit.return_value = offering_query
        offering_query.execute.return_value.data = [{
            'id': 'clinic-id', 'name': 'Clinic & Skills', 'program_data': {'sessions': ['11/29/26', '12/6/26']},
        }]
        query = rows.select.return_value
        query.eq.return_value = query.is_.return_value = query.order.return_value = query.range.return_value = query
        date_rows = [
            {'session_label': '11/29/26', 'participant_name': 'José <Reyes>', 'status': 'paid',
             'participant_grade': 'Grade 4', 'participant_birth_date': '2016-08-14',
             'guardian_name': 'Test Guardian', 'guardian_email': 'guardian@example.com',
             'guardian_phone': '631-555-0123', 'price_label': 'Full clinic', 'amount_cents': 4500,
             'waiver_confirmed': True, 'created_at': '2026-11-29T20:00:00Z',
             'registration_answers': [{'id': str(uuid4()), 'label': 'Jersey & Size', 'value': 'Youth <M>'}]},
            {'session_label': '11/29/26', 'participant_name': 'Avery Test', 'status': 'awaiting_payment'},
            {'session_label': '11/29/26', 'participant_name': 'Failed Attempt', 'status': 'payment_failed'},
        ]
        path = '/api/bookings/staff/clinics/test-clinic/roster.pdf'
        query.execute.return_value.data = date_rows + [
            {'session_label': '11/22/26', 'participant_name': 'Historical Signup', 'status': 'paid'},
        ]
        full = self.client.get(path)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers['cache-control'], 'private, no-store')
        self.assertEqual(full.headers['content-disposition'], 'attachment; filename="test-clinic-roster-all-dates.pdf"')
        full_text = PdfReader(BytesIO(full.content)).pages[0].extract_text()
        self.assertIn('12/6/26', full_text)
        self.assertIn('No active registrations', full_text)
        self.assertIn('Historical Signup', full_text)
        offering_query.eq.assert_any_call('category', 'clinic')
        query.eq.assert_called_once_with('offering_id', 'clinic-id')
        query.is_.assert_called_once_with('removed_at', 'null')

        query.execute.return_value.data = date_rows
        daily = self.client.get(path, params={'session': '11/29/26'})
        self.assertEqual(daily.status_code, 200)
        self.assertEqual(daily.headers['content-type'], 'application/pdf')
        self.assertEqual(daily.headers['content-disposition'], 'attachment; filename="test-clinic-roster-11-29-26.pdf"')
        query.eq.assert_any_call('session_label', '11/29/26')
        daily_text = PdfReader(BytesIO(daily.content)).pages[0].extract_text()
        for expected in ('Clinic & Skills', '11/29/26', 'José <Reyes>', 'Avery Test', 'Awaiting payment',
                         'Grade 4', '2016-08-14', 'Test Guardian', 'guardian@example.com', '631-555-0123',
                         'Full clinic', '$45.00', 'Confirmed', '03:00 PM EST', 'Jersey & Size', 'Youth <M>'):
            self.assertIn(expected, daily_text)
            self.assertIn(expected, full_text)
        for excluded in ('12/6/26', 'Historical Signup', 'Failed Attempt'):
            self.assertNotIn(excluded, daily_text)

        query.execute.return_value.data = []
        self.assertEqual(self.client.get(path, params={'session': '12/6/26'}).status_code, 200)
        self.assertEqual(self.client.get(path, params={'session': '12/13/26'}).status_code, 404)

    def test_staff_approval_uses_restricted_rpc(self):
        self.client.cookies.set('fh_access', 'verified-session')
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={'status': 'confirmed'})
        response = self.client.post(f'/api/bookings/staff/{uuid4()}', json={'action': 'approve'}, headers={'X-Fieldhouse-Request': '1'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.db.rpc.call_args.args[0], 'review_booking')

    def test_manual_payment_is_atomic_and_limited_to_unpaid_manual_bookings(self):
        query = Mock()
        query.eq.return_value = query
        query.in_.return_value = query
        self.db.table.return_value.update.return_value = query
        query.execute.return_value.data = [{'status':'confirmed','payment_status':'paid'}]
        for action in ('approve_paid', 'mark_paid'):
            with self.subTest(action=action):
                query.reset_mock()
                booking_id = str(uuid4())
                response = self.client.post(f'/api/bookings/staff/{booking_id}', json={'action':action})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'status':'confirmed','payment_status':'paid'})
                expected = {'payment_status':'paid'}
                if action == 'approve_paid': expected['status'] = 'confirmed'
                self.db.table.return_value.update.assert_called_with(expected)
                query.eq.assert_any_call('id', booking_id)
                query.eq.assert_any_call('status', 'pending' if action == 'approve_paid' else 'confirmed')
                query.eq.assert_any_call('payment_status', 'unpaid')
                query.in_.assert_called_once_with('payment_method', ['venmo','cash','other'])
        self.db.rpc.assert_not_called()

    def test_manual_payment_rejects_stale_state_and_processing_square_payment(self):
        query = Mock()
        query.eq.return_value = query
        query.in_.return_value = query
        self.db.table.return_value.update.return_value = query
        query.execute.return_value.data = []
        path = f'/api/bookings/staff/{uuid4()}'
        self.assertEqual(self.client.post(path,json={'action':'mark_paid'}).status_code,409)
        query.execute.side_effect = APIError({'code':'P0001','message':'private','details':'','hint':''})
        response = self.client.post(path,json={'action':'approve_paid'})
        self.assertEqual(response.status_code,409)
        self.assertIn('Square payment is processing',response.json()['detail'])
        self.assertNotIn('private',response.text)

    def test_customer_cannot_record_manual_payment(self):
        self.auth.auth.get_user.return_value.user.app_metadata = {}
        for action in ('mark_paid','approve_paid'):
            self.assertEqual(self.client.post(f'/api/bookings/staff/{uuid4()}',json={'action':action}).status_code,403)
        self.db.table.assert_not_called()
        self.db.rpc.assert_not_called()

    def test_my_bookings_uses_session_owner_and_no_cache(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={'bookings':[], 'has_more':False})
        response = self.client.get('/api/bookings/mine?user_id=someone-else')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.db.rpc.assert_called_once_with('customer_bookings',{'p_user_id':'user-id','p_view':'upcoming','p_offset':0})

    def test_customer_needs_verified_session(self):
        self.client.cookies.clear()
        self.assertEqual(self.client.get('/api/bookings/mine').status_code,401)
        self.assertEqual(self.client.post('/api/bookings',json=self.payload).status_code,401)
        self.client.cookies.set('fh_access','valid')
        self.auth.auth.get_user.return_value.user.email_confirmed_at = None
        self.assertEqual(self.client.get('/api/bookings/mine').status_code,403)
        self.db.rpc.assert_not_called()

    def test_recurring_requests_preserve_local_time_and_limit(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={})
        payload=self.payload | {'starts_at':'2026-10-25T10:00:00-04:00','payment_method':'cash','additional_dates':['2026-11-08','2026-10-28']}
        self.assertEqual(self.client.post('/api/bookings',json=payload).status_code,201)
        occurrences=self.db.rpc.call_args.args[1]['p_request']['occurrences']
        self.assertEqual(len(occurrences),3)
        self.assertEqual(occurrences[-1]['starts_at'],'2026-11-08T10:00:00-05:00')
        self.assertEqual(occurrences[1]['starts_at'],'2026-10-28T10:00:00-04:00')
        for dates in [['2026-10-25'], ['2026-10-28','2026-10-28'], ['2026-10-24'], ['2028-01-01'], ['2026-11-08'] * 30]:
            self.assertEqual(self.client.post('/api/bookings',json=payload | {'additional_dates':dates}).status_code,422)
        self.assertEqual(self.client.post('/api/bookings',json=payload | {'additional_dates':list(reversed(payload['additional_dates']))}).status_code,201)
        self.assertEqual(self.db.rpc.call_args.args[1]['p_request']['occurrences'], occurrences)
        self.assertEqual(self.client.post('/api/bookings',json=payload | {'customer_user_id':'another-user'}).status_code,422)

    def test_repeat_payment_choice_is_saved_without_marking_paid(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(data={})
        payload = self.payload | {'starts_at':'2026-10-25T10:00:00-04:00', 'additional_dates':['2026-10-28']}
        for plan, multiplier in [('one_session',1), ('all_sessions',2)]:
            self.assertEqual(self.client.post('/api/bookings',json=payload | {'payment_plan':plan}).status_code,201)
            saved = self.db.rpc.call_args.args[1]['p_request']
            self.assertEqual(saved['payment_plan'],plan)
            self.assertEqual(saved['initial_payment_cents'],payload['expected_total_cents'] * multiplier)
            self.assertEqual(saved['session_count'],2)
            self.assertNotIn('payment_status',saved)
        self.assertEqual(self.client.post('/api/bookings',json=payload | {'payment_plan':'free'}).status_code,422)
        self.assertEqual(self.client.post('/api/bookings',json=payload | {'initial_payment_cents':1}).status_code,422)
        self.assertEqual(self.client.post('/api/bookings',json=self.payload | {'payment_plan':'all_sessions'}).status_code,201)
        self.assertEqual(self.db.rpc.call_args.args[1]['p_request']['payment_plan'],'one_session')

    def test_customer_cancel_filters_owner_status_and_start_in_atomic_write(self):
        query = Mock()
        self.db.table.return_value = query
        for method in ['update','eq','in_','gt']:
            getattr(query,method).return_value = query
        query.execute.return_value = SimpleNamespace(data=[{'id':'booking','status':'cancelled'}])
        booking_id = str(uuid4())
        self.auth.auth.get_user.return_value.user.app_metadata = {}
        response = self.client.post(f'/api/bookings/mine/{booking_id}/cancel')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json(),{'status':'cancelled'})
        query.update.assert_called_once_with({'status':'cancelled'})
        query.eq.assert_any_call('id',booking_id)
        query.eq.assert_any_call('customer_user_id','user-id')
        query.in_.assert_called_once_with('status',['pending','confirmed'])
        self.assertEqual(query.gt.call_args.args[0],'starts_at')
        query.execute.return_value = SimpleNamespace(data=[])
        self.assertEqual(self.client.post(f'/api/bookings/mine/{booking_id}/cancel').status_code,404)
        query.execute.side_effect = APIError({'code':'55000','message':'secret','details':'','hint':''})
        response = self.client.post(f'/api/bookings/mine/{booking_id}/cancel')
        self.assertEqual(response.status_code,503)
        self.assertNotIn('secret',response.text)
        self.client.cookies.clear()
        self.assertEqual(self.client.post(f'/api/bookings/mine/{booking_id}/cancel').status_code,401)

    def test_missing_config_fails_closed(self):
        del app.dependency_overrides[get_booking_db]
        response = self.client.post('/api/bookings', json=self.payload)
        self.assertEqual(response.status_code, 503)


if __name__ == '__main__':
    unittest.main()
