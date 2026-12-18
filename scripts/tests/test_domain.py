import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

with patch.dict(os.environ, {"ALICE_TOKEN": "test-alice", "BORIS_TOKEN": "test-boris"}):
    from nimbusDeskService.api.nimbusDeskApi import app


class DomainApiTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_account_requires_valid_token(self):
        for headers in ({}, {"Authorization": "Bearer invalid"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get("/account", headers=headers).status_code, 401)

    def test_account_returns_authenticated_organization(self):
        response = self.client.get("/account", headers={"Authorization": "Bearer test-alice"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["plan"].lower(), "team")

    def test_unknown_service_is_rejected(self):
        response = self.client.get(
            "/services/unknown/status",
            headers={"Authorization": "Bearer test-alice"},
        )
        self.assertEqual(response.status_code, 422)
