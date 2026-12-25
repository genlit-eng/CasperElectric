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

    def test_vehicle_request_keeps_page_size_and_removes_price_limits(self):
        route = FakeRoute()
        request = FakeRequest({
            "carCode": "AX08",
            "exhbNo": "E20261225",
            "minSalePrice": "30000000",
            "maxSalePrice": "35000000",
            "pageNo": 1,
            "pageSize": 18,
        })

        asyncio.run(BrowserMonitor._handle_cars_route(route, request))
        payload = json.loads(route.post_data)

        self.assertEqual(payload["minSalePrice"], "0")
        self.assertEqual(payload["maxSalePrice"], "99999999")
        self.assertEqual(payload["pageNo"], 1)
        self.assertEqual(payload["pageSize"], 18)

    def test_fetch_remaining_pages_collects_all_pages(self):
        class FakePage:
            def __init__(self):
                self.requested_pages = []

            async def evaluate(self, script, arg):
                page_no = arg["payload"]["pageNo"]
                self.requested_pages.append(page_no)
                if page_no == 2:
                    return {"discountsearchcars": [{"carProductionNumber": f"P2-{i}"} for i in range(18)]}
                if page_no == 3:
                    return {"discountsearchcars": [{"carProductionNumber": f"P3-{i}"} for i in range(8)]}
                return {"discountsearchcars": []}

            async def wait_for_timeout(self, ms):
                pass

        monitor = BrowserMonitor("E20261225")
        monitor._add_captured_items([{"carProductionNumber": f"P1-{i}"} for i in range(18)])
        monitor._last_cars_response_count = 18
        monitor._last_cars_request = (
            "https://casper.hyundai.com/gw/wp/product/v2/product/exhibition/cars",
            {"exhbNo": "E20261225", "pageNo": 1, "pageSize": 18},
        )
        fake_page = FakePage()

        asyncio.run(monitor._fetch_remaining_pages(fake_page, "2027 캐스퍼 일렉트릭"))

        self.assertEqual(fake_page.requested_pages, [2, 3])
        self.assertEqual(len(monitor._all_captured_api_items), 44)


if __name__ == "__main__":
    unittest.main()
