import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from app.browser_monitor import BrowserMonitor, SCAN_SCOPE_ID


class FakeRequest:
    url = "https://casper.hyundai.com/gw/wp/product/v2/product/exhibition/cars"
    method = "POST"

    def __init__(self, payload):
        self.post_data = json.dumps(payload)


class FakeRoute:
    def __init__(self):
        self.post_data = None

    async def continue_(self, post_data=None):
        self.post_data = post_data


class BrowserMonitorRouteTests(unittest.TestCase):
    def test_load_seen_ignores_ids_from_an_old_scan_scope(self):
        state = {
            "exhibition_no": "E20261225",
            "seen_ids": ["old-car"],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            state_path = Path(temp_dir) / "state.json"
            state_path.write_text(json.dumps(state), encoding="utf-8")
            monitor = BrowserMonitor("E20261225", str(state_path))

            self.assertEqual(monitor.load_seen(), set())

            state["scan_scope_id"] = SCAN_SCOPE_ID
            state_path.write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(monitor.load_seen(), {"old-car"})

    def test_vehicle_request_expands_top_level_page_size_and_removes_price_limits(self):
        route = FakeRoute()
        request = FakeRequest({
            "carCode": "AX08",
            "exhbNo": "E20261225",
            "pageNo": 1,
            "pageSize": 18,
        })

        asyncio.run(BrowserMonitor._handle_cars_route(route, request))
        payload = json.loads(route.post_data)

        self.assertEqual(payload["minSalePrice"], "0")
        self.assertEqual(payload["maxSalePrice"], "99999999")
        self.assertEqual(payload["pageNo"], 1)
        self.assertEqual(payload["pageSize"], 100)

    def test_vehicle_request_expands_page_size_and_removes_price_limits(self):
        route = FakeRoute()
        request = FakeRequest({
            "minSalePrice": "30000000",
            "maxSalePrice": "35000000",
            "param": {"pageNo": 2, "pageSize": 4},
        })

        asyncio.run(BrowserMonitor._handle_cars_route(route, request))
        payload = json.loads(route.post_data)

        self.assertEqual(payload["minSalePrice"], "0")
        self.assertEqual(payload["maxSalePrice"], "99999999")
        self.assertEqual(payload["param"]["pageNo"], 1)
        self.assertEqual(payload["param"]["pageSize"], 100)


if __name__ == "__main__":
    unittest.main()
