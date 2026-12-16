from pathlib import Path
from contextlib import closing
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient

from enterpriseops_api.main import create_app
from enterpriseops_api.simulation.seed import seed


class DeploymentApiTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "evidence.sqlite3"
        seed(self.database)
        self.client = self.enterContext(TestClient(create_app(self.database)))

    def test_read_returns_seeded_data_without_mutating_the_store(self):
        before = self.database.read_bytes()
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        response = self.client.get("/v1/customers/northstar-commerce/incidents/INC-1042/deployment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        record = response.json()
        self.assertEqual(record["source"], "Release ledger")
        self.assertEqual(record["detail"]["deployedRelease"], "v2.8.1")
        self.assertEqual(record["customerId"], "northstar-commerce")
        self.assertEqual(self.database.read_bytes(), before)

    def test_scope_mismatch_and_unknown_record_return_not_found(self):
        for customer, incident in [
            ("contoso-retail", "INC-1042"),
            ("northstar-commerce", "INC-2031"),
            ("northstar-commerce", "INC-9999"),
        ]:
            with self.subTest(customer=customer, incident=incident):
                self.assertEqual(self.client.get(f"/v1/customers/{customer}/incidents/{incident}/deployment").status_code, 404)

        response = self.client.get("/v1/customers/contoso-retail/incidents/INC-2031/deployment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["detail"]["deployedRelease"], "v3.4.2")

    def test_parameter_validation_and_read_only_route(self):
        route = "/v1/customers/northstar-commerce/incidents/INC-1042/deployment"
        self.assertEqual(self.client.get(route.replace("INC-1042", "wrong")).status_code, 422)
        self.assertEqual(self.client.get(route.replace("northstar-commerce", "NorthStar")).status_code, 422)
        self.assertEqual(self.client.post(route).status_code, 405)

    def test_invalid_record_and_missing_store_return_unavailable(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE deployments SET payload = '{}' WHERE customer_id = 'northstar-commerce'")
        route = "/v1/customers/northstar-commerce/incidents/INC-1042/deployment"
        self.assertEqual(self.client.get(route).status_code, 503)
        self.database.unlink()
        self.assertEqual(self.client.get("/health").status_code, 503)
        self.assertEqual(self.client.get(route).status_code, 503)
        self.assertFalse(self.database.exists())

    def test_indexed_record_with_different_payload_scope_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE deployments SET payload = (SELECT payload FROM deployments WHERE customer_id = ?) WHERE customer_id = ?",
                ("contoso-retail", "northstar-commerce"),
            )
        route = "/v1/customers/northstar-commerce/incidents/INC-1042/deployment"
        self.assertEqual(self.client.get(route).status_code, 503)
