import unittest
from unittest.mock import patch
from fastapi import HTTPException
from fastapi.testclient import TestClient
import main

class SessionRedirectTests(unittest.TestCase):
    def test_missing_session_returns_login_redirect(self):
        client = TestClient(main.app)
        response = client.get('/cloud', follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/')
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_expired_session_returns_login_redirect(self):
        with patch.object(main, 'authenticated', side_effect=HTTPException(401, 'Session expired')):
            response = TestClient(main.app).get('/cloud', follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers['location'], '/')

    def test_api_still_requires_authentication(self):
        self.assertEqual(TestClient(main.app).get('/api/me').status_code, 401)

    def test_authenticated_dashboard(self):
        with patch.object(main, 'authenticated', return_value=('test', {})):
            response = TestClient(main.app).get('/cloud')
        self.assertEqual(response.status_code, 200)
        self.assertIn('text/html', response.headers['content-type'])
        self.assertEqual(response.headers['cache-control'], 'no-store')
