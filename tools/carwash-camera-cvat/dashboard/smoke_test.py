import unittest
from fastapi.testclient import TestClient
import dashboard

class DashboardSmokeTest(unittest.TestCase):
    def test_archive_routes_and_read_only(self):
        with TestClient(dashboard.app) as client:
            for route in ("/", "/v2", "/api/sessions/today", "/api/sessions/recent"):
                with self.subTest(route=route):
                    self.assertEqual(client.get(route).status_code, 200)
            self.assertEqual(client.post("/api/services/start/recorder").status_code, 405)

if __name__ == "__main__":
    unittest.main()
