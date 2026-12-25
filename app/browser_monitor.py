import asyncio
import hashlib
import json
import os
import re
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from app.state_store import load_saved_exhibition_no

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover
    async_playwright = None


BASE_URL = "https://casper.hyundai.com/vehicles/car-list/promotion"
SCAN_SCOPE_ID = "electric-2026-2027-all-centers-v1"
SIDO_ORDER = [
    "서울",
    "경기",
    "인천",
    "강원",
    "대전",
    "세종",
    "충남",
    "충북",
    "대구",
    "경북",
    "부산",
    "울산",
    "경남",
    "광주",
    "전북",
    "전남",
    "제주",
]
MAX_PAGES = 20
TARGET_MODEL_LABELS = ("2027 캐스퍼 일렉트릭", "2026 캐스퍼 일렉트릭")

# 전기차 구매보조금 신청 지역 설정 (기본값 빈 문자열: 보조금 상한가 및 가격 필터를 해제하여 모든 가격대 차량 수집)
SUBSIDY_SIDO = os.getenv("SUBSIDY_SIDO", "").strip()
SUBSIDY_SIGUN = os.getenv("SUBSIDY_SIGUN", "").strip()


class BrowserMonitor:
    def __init__(self, exhibition_no: str, state_file: str = "state.json") -> None:
        self.exhibition_no = (exhibition_no or "").strip()
        if not self.exhibition_no:
            raise ValueError("기획전 번호가 필요합니다.")
        self.state_file = state_file
        self._all_captured_api_items: List[Dict[str, Any]] = []
        self._network_candidates: List[str] = []
        self._last_cars_request: Optional[Tuple[str, Dict[str, Any]]] = None
        self._last_cars_headers: Dict[str, str] = {}
        self._last_cars_response_count: int = 0
        self._last_cars_total_count: Optional[int] = None
        self._first_pages: Dict[str, Dict[str, Any]] = {}
        self._response_seq: int = 0

    @staticmethod
    def _verbose() -> bool:
        return os.getenv("DEBUG_VERBOSE", "false").strip().lower() in {"1", "true", "yes"}

    def load_seen(self) -> set[str]:
        path = Path(self.state_file)
        if not path.exists():
            return set()
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
                if isinstance(data, dict):
                    saved_exhb = str(data.get("exhibition_no", "")).strip()
                    if self.exhibition_no and saved_exhb != self.exhibition_no:
                        return set()
                    if str(data.get("scan_scope_id") or "").strip() != SCAN_SCOPE_ID:
                        return set()
                    return {str(item) for item in data.get("seen_ids", [])}
                if isinstance(data, list):
                    return set()
        except Exception:
            pass
        return set()

    def save_seen(self, ids: Sequence[str]) -> None:
        path = Path(self.state_file)
        payload = {
            "exhibition_no": self.exhibition_no,
            "scan_scope_id": SCAN_SCOPE_ID,
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "seen_ids": list(dict.fromkeys(str(item) for item in ids)),
        }
        with path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)

    @staticmethod
    def _dedupe_key(text: str, link: str = "") -> str:
        raw = f"{text}|{link}".strip("|")
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    async def _all_inner_texts(locator) -> List[str]:
        try:
            items = await locator.all_inner_texts()
            return [str(item).strip() for item in items if str(item).strip()]
        except Exception:
            return []

    @staticmethod
    def _clean_option_label(value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()

    async def _open_page(self, page) -> bool:
        url = f"{BASE_URL}?exhbNo={self.exhibition_no}"
        print(f"페이지 접속: {url}")
        await page.goto(url, wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)

        # 기획전 활성 여부 확인: 배송지역 변경 버튼·차량 카드가 감지되면 활성
        if await self._check_exhibition_active(page):
            return True

        print(
            f"기획전({self.exhibition_no}) 비활성 감지 "
            "(배송지역 변경 버튼·차량 목록 미감지). 최신 기획전 자동 탐색 중..."
        )
        new_exhb = await self._discover_exhibition_from_homepage(page)
        if not new_exhb:
            print(
                "현재 활성 기획전을 찾지 못했습니다. "
                "(기획전 미개설 기간이거나 배너가 아직 게시되지 않았을 수 있음)"
            )
            return False

        print(f"[최신 기획전 자동 발견] {new_exhb}")
        self.exhibition_no = new_exhb
        self._all_captured_api_items.clear()
        url = f"{BASE_URL}?exhbNo={self.exhibition_no}"
        print(f"새 기획전 페이지 접속: {url}")
        await page.goto(url, wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)
        return await self._check_exhibition_active(page)

    async def _check_exhibition_active(self, page) -> bool:
        """배송지역 변경 버튼이나 차량 카드가 있는지 확인합니다."""
        # URL이 promotion 페이지가 아니면 비활성 (리다이렉트됨)
        if "promotion" not in page.url:
            return False

        # 배송지역 변경 버튼이 있으면 활성
        if await page.locator("button:has-text('배송지역 변경')").count() > 0:
            return True

        # 차량 카드 요소가 있으면 활성
        if await page.locator(
            ".car-item, .product-item, .vehicle-item, [data-car-code]"
        ).count() > 0:
            return True

        return False

    async def _discover_exhibition_from_homepage(self, page) -> Optional[str]:
        """
        캐스퍼 메인 페이지 상단 메뉴를 호버하여 '특별 기획전 확인하기'
        배너/링크에서 최신 기획전 번호(exhbNo)를 자동 감지합니다.
        기획전 미개설 기간에는 배너가 없으므로 None을 반환합니다.
        """
        try:
            print("[자동 탐색] 캐스퍼 메인 페이지에서 기획전 배너 탐색 시작...")
            await page.goto(
                "https://casper.hyundai.com", wait_until="domcontentloaded"
            )
            await page.wait_for_timeout(2000)

            # 상단 GNB 메뉴를 호버해 하위 메뉴와 기획전 배너를 노출
            for selector in (
                "header nav li > a",
                "header li > a",
                ".gnb li > a",
                "nav li > a",
            ):
                nav_items = page.locator(selector)
                nav_count = await nav_items.count()
                if nav_count == 0:
                    continue

                for i in range(min(nav_count, 10)):
                    try:
                        item = nav_items.nth(i)
                        if not await item.is_visible():
                            continue
                        await item.hover()
                        await page.wait_for_timeout(800)

                        found = await self._find_promotion_link_on_page(page)
                        if found:
                            return found
                    except Exception:
                        continue
                break  # 유효한 nav selector에서 탐색 완료 후 종료

            # 메뉴가 이미 펼쳐져 있거나 구조가 다른 경우 페이지 내 링크도 확인
            found = await self._find_promotion_link_on_page(page)
            if found:
                return found

            print(
                "[자동 탐색] 기획전 배너/링크를 찾지 못했습니다. "
                "(기획전 미개설 기간)"
            )
        except Exception as exc:
            print(f"[자동 탐색] 최신 기획전 탐색 중 오류: {exc}")
        return None

    async def _find_promotion_link_on_page(self, page) -> Optional[str]:
        """페이지 내 promotion 링크 또는 '기획전' 텍스트/이미지 링크에서 exhbNo를 추출."""
        # href에 promotion + exhbNo가 있는 링크 직접 탐색
        promo = page.locator("a[href*='promotion'][href*='exhbNo=E']:visible")
        for i in range(await promo.count()):
            href = (await promo.nth(i).get_attribute("href")) or ""
            m = re.search(r"exhbNo=(E[A-Za-z0-9]+)", href)
            if m:
                print(f"[자동 탐색] 기획전 링크 발견: {m.group(1)}")
                return m.group(1)

        # '기획전' 텍스트 또는 이미지 alt가 포함된 보이는 링크
        kihak = page.locator(
            "a:has-text('기획전'):visible, a:has(img[alt*='기획전']):visible"
        )
        if await kihak.count() > 0:
            try:
                href = (await kihak.first.get_attribute("href")) or ""
                m = re.search(r"exhbNo=(E[A-Za-z0-9]+)", href)
                if m:
                    print(f"[자동 탐색] '기획전' 링크에서 발견: {m.group(1)}")
                    return m.group(1)
                # href에 exhbNo가 없으면 클릭하여 이동 후 URL에서 추출
                await kihak.first.click()
                await page.wait_for_timeout(2500)
                m = re.search(r"exhbNo=(E[A-Za-z0-9]+)", page.url)
                if m:
                    print(f"[자동 탐색] 기획전 배너 클릭 → URL에서 발견: {m.group(1)}")
                    return m.group(1)
                # 실패 시 홈으로 복귀
                await page.goto(
                    "https://casper.hyundai.com", wait_until="domcontentloaded"
                )
                await page.wait_for_timeout(1000)
            except Exception:
                pass

        return None

    def _capture_cars_request(self, request) -> None:
        if "/exhibition/cars" in request.url.lower() and request.method == "POST":
            try:
                raw_payload = request.post_data
                if not raw_payload:
                    return
                payload = json.loads(raw_payload)
                if isinstance(payload, dict):
                    self._last_cars_request = (request.url, payload)
                    self._last_cars_headers = self._replayable_headers(request.headers)
                    print(
                        f"[REQ /exhibition/cars] carCode={payload.get('carCode')} "
                        f"pageNo={payload.get('pageNo')} pageSize={payload.get('pageSize')} "
                        f"area={payload.get('deliveryAreaCode')} center={payload.get('deliveryCenterCode')}"
                    )
            except Exception:
                pass

    def _add_captured_items(self, items: List[Dict[str, Any]]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = (
                item.get("carProductionNumber")
                or item.get("saleCtyNo")
                or item.get("vinNo")
                or item.get("id")
            )
            already_exists = False
            if cid:
                already_exists = any(
                    (
                        c.get("carProductionNumber")
                        or c.get("saleCtyNo")
                        or c.get("vinNo")
                        or c.get("id")
                    )
                    == cid
                    for c in self._all_captured_api_items
                )
            if not already_exists:
                self._all_captured_api_items.append(item)

    async def _capture_vehicle_response(self, response) -> None:
        url_lower = response.url.lower()
        if any(term in url_lower for term in ("/gw/", "api", "product", "vehicle", "car")):
            if response.url not in self._network_candidates:
                self._network_candidates.append(response.url)
        if "/exhibition/cars" not in url_lower:
            return
        try:
            payload = await response.json()
        except Exception as exc:
            content_type = response.headers.get("content-type", "")
            body_preview = ""
            try:
                body_preview = (await response.text())[:200].replace("\n", " ")
            except Exception:
                pass
            print(
                f"[API /exhibition/cars] status={response.status} "
                f"content-type={content_type!r} JSON 파싱 실패: {exc} body={body_preview!r}"
            )
            return

        if self._verbose():
            print(f"차량 페이지 응답: status={response.status} url={response.url}")
            if isinstance(payload, dict) and payload.get("rspStatus"):
                print(f"차량 페이지 rspStatus: {payload.get('rspStatus')}")

        items = self._find_vehicle_items(payload)
        rsp_status = payload.get("rspStatus") if isinstance(payload, dict) else None
        print(
            f"[API /exhibition/cars] status={response.status} "
            f"items={len(items) if isinstance(items, list) else 'None'} "
            f"rspStatus={rsp_status}"
        )
        if isinstance(items, list):
            self._last_cars_response_count = len(items)
            self._last_cars_total_count = self._extract_total_count(payload)
            self._add_captured_items(items)
            await self._record_first_page(response, items, payload)

    async def _record_first_page(self, response, items: List[Dict[str, Any]], payload: Any) -> None:
        """
        사이트가 보낸 1페이지 응답을 모델(carCode)별로 저장합니다.
        모델 전환 시 응답이 늦게 도착해도 모델별 페이지네이션 정보가 섞이지 않도록 합니다.
        """
        request = response.request
        try:
            req_payload = json.loads(request.post_data or "{}")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(req_payload, dict):
            return
        params = req_payload.get("param") if isinstance(req_payload.get("param"), dict) else req_payload
        try:
            page_no = int(params.get("pageNo") or 1)
        except (TypeError, ValueError):
            page_no = 1
        if page_no != 1:
            return
        try:
            raw_headers = await request.all_headers()
        except Exception:
            raw_headers = request.headers
        self._response_seq += 1
        car_code = str(params.get("carCode") or "")
        self._first_pages[car_code] = {
            "seq": self._response_seq,
            "car_code": car_code,
            "url": request.url,
            "payload": req_payload,
            "headers": self._replayable_headers(raw_headers),
            "count": len(items),
            "total": self._extract_total_count(payload),
        }

    async def _wait_first_page(self, page, after_seq: int, exclude: set, timeout_ms: int = 15000) -> Optional[Dict[str, Any]]:
        """after_seq 이후 도착한, 아직 처리하지 않은 모델의 1페이지 응답을 기다려 반환합니다."""
        waited = 0
        found = None
        while waited <= timeout_ms:
            candidates = [
                snap for snap in self._first_pages.values()
                if snap["seq"] > after_seq and snap["car_code"] not in exclude
            ]
            if candidates:
                found = max(candidates, key=lambda snap: snap["seq"])
                break
            await page.wait_for_timeout(250)
            waited += 250
        if found is None:
            return None
        # 같은 조건으로 요청이 중복 발생하는 경우가 있어 잠시 더 기다린 뒤 최신 값을 사용
        await page.wait_for_timeout(1000)
        return self._first_pages.get(found["car_code"], found)

    # 브라우저가 자동으로 붙이거나 fetch()에서 지정할 수 없는 헤더는 제외합니다.
    _NON_REPLAYABLE_HEADERS = {
        "cookie", "content-length", "host", "user-agent", "referer", "origin",
        "accept-encoding", "connection", "priority",
    }

    @classmethod
    def _replayable_headers(cls, headers: Optional[Dict[str, str]]) -> Dict[str, str]:
        """
        차량 조회 API는 사이트가 붙이는 커스텀 헤더(ep-channel, service-type,
        x-ux-state-key 등)가 없으면 빈 목록을 반환하므로, 원본 요청 헤더를 재사용합니다.
        """
        result: Dict[str, str] = {}
        for key, value in (headers or {}).items():
            lower = key.lower()
            if lower.startswith(":") or lower.startswith("sec-") or lower in cls._NON_REPLAYABLE_HEADERS:
                continue
            result[key] = value
        result.setdefault("content-type", "application/json")
        return result

    @staticmethod
    def _extract_total_count(payload: Any) -> Optional[int]:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return None
        try:
            return int(data.get("totalCount"))
        except (TypeError, ValueError):
            return None

    @staticmethod
    async def _handle_cars_route(route, request) -> None:
        if "/exhibition/cars" in request.url.lower() and request.method == "POST":
            raw_payload = request.post_data
            if not raw_payload:
                print("차량 조회 API 요청 본문이 비어 있습니다.")
                await route.continue_()
                return
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError as exc:
                print(f"차량 조회 API 요청 JSON 해석 실패: {exc}")
                await route.continue_()
                return
            if not isinstance(payload, dict):
                print("차량 조회 API 요청 본문 형식이 객체가 아닙니다.")
                await route.continue_()
                return

            # UI 가격 필터만 해제하고, API가 거부하지 않도록 pageSize/pageNo는 웹사이트 기본값을 유지합니다.
            payload["minSalePrice"] = "0"
            payload["maxSalePrice"] = "99999999"
            await route.continue_(post_data=json.dumps(payload))
            return
        await route.continue_()

    async def _print_network_candidates(self) -> None:
        if not self._verbose():
            return
        candidates = [
            url for url in self._network_candidates
            if "/exhibition/cars" in url or "/exhibition/filter/" in url
        ]
        if candidates:
            print("페이지 네트워크 후보 URL:")
            for url in candidates[:10]:
                print(f"  {url}")

    @classmethod
    def _find_vehicle_items(cls, value: Any) -> List[Dict[str, Any]]:
        if isinstance(value, list):
            if value and all(isinstance(item, dict) for item in value):
                vehicle_keys = {"carCode", "carName", "modelName", "productCode", "carId", "carProductionNumber"}
                if any(vehicle_keys.intersection(item.keys()) for item in value):
                    return value
            for item in value:
                found = cls._find_vehicle_items(item)
                if found:
                    return found
        elif isinstance(value, dict):
            if isinstance(value.get("discountsearchcars"), list):
                return value["discountsearchcars"]
            for item in value.values():
                found = cls._find_vehicle_items(item)
                if found:
                    return found
        return []

    @staticmethod
    def is_electric_vehicle(car: Dict[str, Any]) -> bool:
        """연식(2026, 2027, 2028 등)과 무관하게 캐스퍼 일렉트릭 모델인지 판별합니다."""
        engine_code = str(car.get("carEngineCode") or car.get("engine_code") or "").strip().upper()
        if engine_code == "V":
            return True

        engine_name = str(car.get("carEngineName") or car.get("engine_name") or "").strip().lower()
        if "전기" in engine_name or "electric" in engine_name:
            return True

        text_fields = (
            car.get("name"),
            car.get("carName"),
            car.get("modelName"),
            car.get("saleModelName"),
            car.get("splitSaleModelName2"),
        )
        combined = " ".join(str(v or "") for v in text_fields).lower()
        return "일렉트릭" in combined or "electric" in combined

    @classmethod
    def filter_electric_vehicles(cls, vehicles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """수집된 차량 목록에서 캐스퍼 일렉트릭 모델만 남기고 가솔린 등 비일렉트릭 모델을 제외합니다."""
        filtered = [car for car in vehicles if cls.is_electric_vehicle(car)]
        excluded_count = len(vehicles) - len(filtered)
        if excluded_count > 0:
            print(f"비일렉트릭(가솔린 등) 차량 {excluded_count}대 제외 -> 일렉트릭 {len(filtered)}대 유지")
        return filtered

    def _normalize_api_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        vehicle_id = (
            str(item.get("carProductionNumber") or "").strip()
            or str(item.get("saleCtyNo") or "").strip()
            or str(item.get("vinNo") or "").strip()
            or str(item.get("id") or item.get("carId") or item.get("productCode") or "").strip()
        )
        if not vehicle_id:
            vehicle_id = hashlib.sha256(json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]

        car_name = str(item.get("carName") or "").strip()
        model_name = str(item.get("splitSaleModelName2") or item.get("modelName") or item.get("saleModelName") or "").strip()
        if car_name and model_name and model_name not in car_name:
            full_name = f"{car_name} {model_name}"
        else:
            full_name = car_name or model_name or "캐스퍼"

        trim = str(item.get("carTrimName") or item.get("trimName") or item.get("trim") or "미상").strip()

        ext_color = str(item.get("exteriorColorName") or item.get("colorName") or "미상").strip()
        int_color = str(item.get("realityInteriorColorName") or item.get("interiorColorName") or "").strip()
        color = f"{ext_color} (내장: {int_color})" if int_color else ext_color

        raw_price = item.get("finalAmount") or item.get("saleCtyPce") or item.get("carPrice") or item.get("salePrice") or item.get("price") or 0
        try:
            price = int(float(str(raw_price).replace(",", "")))
        except (ValueError, TypeError):
            price = 0

        delivery_center = str(item.get("deliveryCenterName") or item.get("deliveryCenter") or "미상").strip()

        # 세부 옵션 추출 (매칭용 raw_options 및 표시용 options)
        choice_options_display = []
        raw_options = []
        for opt in item.get("carChoiceOption") or []:
            if isinstance(opt, dict) and opt.get("choiceOptionName"):
                opt_name = str(opt.get("choiceOptionName")).strip()
                if opt_name:
                    raw_options.append(opt_name)
                    opt_price = opt.get("choiceOptionPrice")
                    if opt_price and str(opt_price).isdigit() and int(opt_price) > 0:
                        pval = int(opt_price)
                        pstr = f"{pval//10000}만원" if pval >= 10000 else f"{pval:,}원"
                        choice_options_display.append(f"{opt_name}({pstr})")
                    else:
                        choice_options_display.append(opt_name)

        if not raw_options and item.get("optionSummary"):
            for o in str(item.get("optionSummary")).split(","):
                clean_o = o.strip()
                if clean_o:
                    raw_options.append(clean_o)
                    choice_options_display.append(clean_o)

        options_text = ", ".join(choice_options_display) if choice_options_display else ""

        # 차량 개별 상세 및 즉시 구매 페이지 다이렉트 URL 생성
        car_prod_no = str(item.get("carProductionNumber") or "").strip()
        criterion_ym = str(item.get("criterionYearMonth") or datetime.now().strftime("%Y%m")).strip()
        exhb_no = str(item.get("exhbNo") or self.exhibition_no).strip()

        if car_prod_no:
            query = urllib.parse.urlencode({
                "carProductionNumber": car_prod_no,
                "criterionYearMonth": criterion_ym,
                "exhbNo": exhb_no,
            }, quote_via=urllib.parse.quote)
            link = f"https://casper.hyundai.com/vehicles/car-list/detail?{query}"
        else:
            link = str(item.get("detailUrl") or f"{BASE_URL}?exhbNo={self.exhibition_no}").strip()

        return {
            "id": vehicle_id,
            "name": full_name,
            "trim": trim,
            "color": color,
            "price": price,
            "deliveryCenter": delivery_center,
            "options": options_text,
            "raw_options": raw_options,
            "link": link,
            "car_prod_no": car_prod_no,
            "criterion_ym": criterion_ym,
            "exhb_no": exhb_no,
            "engine_code": str(item.get("carEngineCode") or "").strip(),
            "engine_name": str(item.get("carEngineName") or "").strip(),
        }

    async def _find_selects(self, page) -> List[Tuple[Any, List[str]]]:
        selects = page.locator("select")
        count = await selects.count()
        entries: List[Tuple[Any, List[str]]] = []
        for idx in range(count):
            item = selects.nth(idx)
            texts = await self._all_inner_texts(item)
            labels = [self._clean_option_label(text) for text in texts if self._clean_option_label(text)]
            if len(labels) > 1:
                entries.append((item, labels))
        return entries

    async def _get_select_options(self, select_locator) -> List[Dict[str, str]]:
        options = select_locator.locator("option")
        result: List[Dict[str, str]] = []
        count = await options.count()
        for idx in range(count):
            option = options.nth(idx)
            label = self._clean_option_label(await option.inner_text())
            value = (await option.get_attribute("value")) or label
            if not label:
                continue
            result.append({"label": label, "value": value})
        return result

    async def _get_sigun_options(self, sigungu_select) -> List[Dict[str, str]]:
        if sigungu_select is None:
            return []
        options = await self._get_select_options(sigungu_select)
        return [
            item for item in options
            if item["label"] not in {"시/군/구 선택", "선택", "전체", ""}
        ]

    async def _click_search(self, page) -> None:
        selectors = [
            "button:has-text('조회')",
            "button:has-text('검색')",
            "button:has-text('검색하기')",
            "input[type='submit']",
            "a:has-text('조회')",
            "a:has-text('검색')",
        ]
        for selector in selectors:
            locator = page.locator(selector)
            if await locator.count() > 0:
                try:
                    await locator.first.click()
                    await page.wait_for_timeout(1200)
                    return
                except Exception:
                    continue

    async def _extract_result_cards(self, page) -> List[Dict[str, Any]]:
        selectors = [
            ".car-item",
            ".product-item",
            ".vehicle-item",
            "[data-car-code]",
            "li[data-v-a293210e]",
        ]

        collected: List[Dict[str, Any]] = []
        for selector in selectors:
            locators = page.locator(selector)
            count = await locators.count()
            if count == 0:
                continue
            for idx in range(min(count, 50)):
                card = locators.nth(idx)
                text = self._clean_option_label(await card.inner_text())
                if len(text) < 5 or text in {"카드형", "리스트형"}:
                    continue
                href = None
                if await card.locator("a").count() > 0:
                    href = await card.locator("a").first.get_attribute("href")
                item = {
                    "text": text,
                    "href": href or f"{BASE_URL}?exhbNo={self.exhibition_no}",
                }
                if item not in collected:
                    collected.append(item)
        return collected

    async def _scan_region(self, page) -> List[Dict[str, Any]]:
        filter_sections = page.locator(".search-filter .opt-list > li")
        center_section = None
        for index in range(await filter_sections.count()):
            section = filter_sections.nth(index)
            title = section.locator(".title .label")
            if await title.count() and "출고센터" in await title.first.inner_text():
                center_section = section
                break

        if center_section is None:
            raise RuntimeError("출고센터 필터를 찾을 수 없습니다.")

        all_centers = center_section.locator("label.all-check")
        if await all_centers.count() != 1:
            raise RuntimeError("출고센터 전체 선택 항목을 찾을 수 없습니다.")

        all_centers_class = (await all_centers.get_attribute("class")) or ""
        if "is-checked" not in all_centers_class.split():
            async with page.expect_response(
                lambda response: "/exhibition/cars" in response.url.lower(),
                timeout=15000,
            ):
                await all_centers.click()
            await page.wait_for_timeout(500)

        model_radios = page.locator(
            ".search-filter .optionFilter.radio label.el-radio"
        )
        available_models = {}
        for index in range(await model_radios.count()):
            radio = model_radios.nth(index)
            label = self._clean_option_label(await radio.inner_text())
            if label in TARGET_MODEL_LABELS:
                available_models[label] = radio

        missing_models = [label for label in TARGET_MODEL_LABELS if label not in available_models]
        if missing_models:
            raise RuntimeError(
                f"대상 모델 필터를 찾을 수 없습니다: {', '.join(missing_models)}"
            )

        # 현재 선택되지 않은 모델을 먼저 조회하고, 초기 선택된 모델은 마지막에 조회해
        # 모든 모델에서 라디오 클릭 및 /exhibition/cars 응답 대기가 확실히 발생하도록 함
        unchecked_models: List[str] = []
        checked_models: List[str] = []
        for model_label in TARGET_MODEL_LABELS:
            radio_class = (await available_models[model_label].get_attribute("class")) or ""
            if "is-checked" in radio_class.split():
                checked_models.append(model_label)
            else:
                unchecked_models.append(model_label)

        processed_car_codes: set = set()
        current_car_code: str = ""
        if self._first_pages:
            latest_initial = max(self._first_pages.values(), key=lambda snap: snap["seq"])
            current_car_code = latest_initial.get("car_code", "")

        for model_label in unchecked_models + checked_models:
            radio = available_models[model_label]
            radio_class = (await radio.get_attribute("class")) or ""
            if "is-checked" not in radio_class.split():
                # 직전 선택 모델이나 이미 처리한 모델의 지연 응답은 무시하고 새 모델 응답만 기다림
                exclude = set(processed_car_codes)
                if current_car_code:
                    exclude.add(current_car_code)
                after_seq = self._response_seq
                async with page.expect_response(
                    lambda response: "/exhibition/cars" in response.url.lower(),
                    timeout=15000,
                ):
                    await radio.click()
                snapshot = await self._wait_first_page(page, after_seq, exclude)
            else:
                # 이미 선택된 모델: 처리하지 않은 가장 최근 응답을 사용
                snapshot = await self._wait_first_page(page, 0, processed_car_codes)

            if snapshot is None:
                print(f"[{model_label}] 주의: 차량 조회 응답을 받지 못했습니다.")
                continue
            current_car_code = snapshot["car_code"]
            processed_car_codes.add(current_car_code)
            await self._fetch_remaining_pages(page, model_label, snapshot)
            print(
                f"[{model_label}] 출고센터 전체 조회, "
                f"현재 수집 누적: {len(self._all_captured_api_items)}대"
            )

        results: List[Dict[str, Any]] = []
        seen_ids = set()
        for item in self._all_captured_api_items:
            normalized = self._normalize_api_item(item)
            vehicle_id = normalized["id"]
            if vehicle_id and vehicle_id not in seen_ids:
                seen_ids.add(vehicle_id)
                results.append(normalized)
        return self.filter_electric_vehicles(results)

    async def _fetch_remaining_pages(self, page, model_label: str, snapshot: Dict[str, Any]) -> None:
        """
        출고센터 전체 조회 결과가 한 페이지(pageSize, 기본 18대)를 넘으면 2페이지 이후를 순차 조회합니다.

        - 응답의 totalCount로 전체 페이지 수를 계산합니다(없으면 '가득 찬 페이지' 여부로 판단).
        - 사이트가 붙이는 커스텀 헤더(ep-channel, service-type 등)를 재사용해 API를 직접 호출합니다.
        - 직접 호출이 빈 결과를 주면 화면의 '다음' 페이지 버튼을 눌러 응답을 수집합니다.
        """
        req_url = snapshot["url"]
        base_payload = snapshot["payload"]
        headers = snapshot.get("headers") or {}
        params_obj = base_payload.get("param") if isinstance(base_payload.get("param"), dict) else None
        raw_page_size = (
            params_obj.get("pageSize") if params_obj else None
        ) or base_payload.get("pageSize") or 18
        try:
            page_size = int(raw_page_size)
        except (TypeError, ValueError):
            page_size = 18

        total_count = snapshot.get("total")
        first_count = int(snapshot.get("count") or 0)
        print(
            f"[{model_label}] 페이지네이션 체크: carCode={snapshot.get('car_code')}, "
            f"first_page={first_count}, total={total_count}, page_size={page_size}"
        )
        if page_size <= 0:
            return
        if total_count is not None:
            total_pages = min(max(-(-total_count // page_size), 1), MAX_PAGES)
        elif first_count >= page_size:
            total_pages = MAX_PAGES  # totalCount가 없으면 빈/부족 페이지가 나올 때까지 조회
        else:
            total_pages = 1
        if total_pages <= 1:
            return

        model_collected = first_count
        use_ui_fallback = False
        for page_no in range(2, total_pages + 1):
            items: List[Dict[str, Any]] = []
            if not use_ui_fallback:
                items = await self._fetch_page_via_api(page, req_url, base_payload, headers, page_no, model_label)
                if not items:
                    print(f"[{model_label}] {page_no}페이지 API 직접 조회 결과 없음 -> 화면 페이지 버튼으로 전환")
                    use_ui_fallback = True
            if use_ui_fallback:
                items = await self._fetch_page_via_ui(page, page_no, model_label)

            if not items:
                break
            self._add_captured_items(items)
            model_collected += len(items)
            print(
                f"[{model_label}] {page_no}/{total_pages}페이지 조회 결과: "
                f"{len(items)}대 (전체 누적 {len(self._all_captured_api_items)}대)"
            )
            if len(items) < page_size:
                break
            await page.wait_for_timeout(200)

        if total_count is not None and model_collected < total_count:
            print(
                f"[{model_label}] 경고: 전체 {total_count}대 중 {model_collected}대만 수집되었습니다."
            )

    async def _fetch_page_via_api(
        self, page, req_url: str, base_payload: Dict[str, Any], headers: Dict[str, str], page_no: int, model_label: str
    ) -> List[Dict[str, Any]]:
        next_payload = json.loads(json.dumps(base_payload))
        next_payload["minSalePrice"] = "0"
        next_payload["maxSalePrice"] = "99999999"
        if isinstance(next_payload.get("param"), dict):
            next_payload["param"]["pageNo"] = page_no
        else:
            next_payload["pageNo"] = page_no

        headers = dict(headers) or {"content-type": "application/json"}
        try:
            resp_json = await page.evaluate(
                """async ({url, payload, headers}) => {
                    const res = await fetch(url, {
                        method: 'POST',
                        headers: headers,
                        credentials: 'include',
                        body: JSON.stringify(payload)
                    });
                    return await res.json();
                }""",
                {"url": req_url, "payload": next_payload, "headers": headers},
            )
        except Exception as exc:
            print(f"[{model_label}] {page_no}페이지 API 직접 조회 실패: {exc}")
            return []
        items = self._find_vehicle_items(resp_json)
        if not items and isinstance(resp_json, dict) and resp_json.get("rspStatus"):
            print(f"[{model_label}] {page_no}페이지 응답: {resp_json.get('rspStatus')}")
        return items if isinstance(items, list) else []

    async def _fetch_page_via_ui(self, page, page_no: int, model_label: str) -> List[Dict[str, Any]]:
        """화면 하단 페이지 번호(없으면 '다음' 버튼)를 클릭해 해당 페이지 응답을 받습니다."""
        pager = page.locator(".pagination")
        target = pager.locator(".el-pager li.number").filter(
            has_text=re.compile(rf"^\s*{page_no}\s*$")
        )
        if await target.count() == 0:
            target = pager.locator("button.btn-next")
        if await target.count() == 0:
            print(f"[{model_label}] {page_no}페이지 버튼을 찾지 못했습니다.")
            return []
        try:
            async with page.expect_response(
                lambda response: "/exhibition/cars" in response.url.lower(),
                timeout=15000,
            ) as response_info:
                await target.first.click()
            response = await response_info.value
            payload = await response.json()
        except Exception as exc:
            print(f"[{model_label}] {page_no}페이지 버튼 조회 실패: {exc}")
            return []
        await page.wait_for_timeout(300)
        items = self._find_vehicle_items(payload)
        return items if isinstance(items, list) else []

    async def _scan_region_custom_ui(self, page) -> List[Dict[str, Any]]:
        target_sido_raw = os.getenv("TEST_SIDO", "").strip()
        if target_sido_raw:
            parts = target_sido_raw.split(None, 1)
            target_sido = parts[0]
            target_sigun = parts[1] if len(parts) > 1 else ""
            sidos = [target_sido]
            print(f"지정된 단일 지역 검색: {target_sido_raw}")
        else:
            target_sigun = ""
            sidos = SIDO_ORDER
            print(f"전국 {len(sidos)}개 시/도 순회 조회를 시작합니다.")

        # If any cars were captured on initial page load (default region)
        if self._all_captured_api_items:
            print(f"기본 지역 로드 시 차량 {len(self._all_captured_api_items)}대 감지")

        for sido in sidos:
            trigger = page.locator("button:has-text('배송지역 변경')")
            if await trigger.count() == 0:
                print("배송지역 변경 버튼을 찾지 못했습니다.")
                break

            try:
                await trigger.first.click()
                await page.wait_for_timeout(500)
            except Exception as exc:
                print(f"배송지역 변경 클릭 실패: {exc}")
                break

            dialog = page.locator(".el-dialog").filter(has_text="배송지 변경")
            if await dialog.count() == 0:
                dialog = page.locator(".el-dialog:visible")
            if await dialog.count() == 0:
                print("배송지 변경 모달을 찾지 못했습니다.")
                break

            # 1. 배송지 시/도 선택
            sido_input = dialog.locator("input[placeholder='시/도']")
            if await sido_input.count() > 0:
                try:
                    await sido_input.click()
                    await page.wait_for_timeout(250)

                    sido_opt = page.locator(
                        ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                    ).filter(has_text=re.compile(rf"^\s*{re.escape(sido)}\s*$"))

                    if await sido_opt.count() == 0:
                        sido_opt = page.locator(
                            ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                        ).filter(has_text=sido)

                    if await sido_opt.count() > 0:
                        await sido_opt.first.click()
                        await page.wait_for_timeout(250)
                    else:
                        print(f"[{sido}] 옵션을 찾지 못했습니다.")
                        continue
                except Exception as exc:
                    print(f"[{sido}] 시/도 선택 실패: {exc}")
                    continue

                # 1-2. 배송지 시/군/구 선택 (첫 번째 도시 선택, 환경변수 target_sigun이 있을 때만 해당 시/군 선택)
                sigungu_input = dialog.locator("input[placeholder='시/군/구']")
                if await sigungu_input.count() > 0:
                    try:
                        await sigungu_input.click()
                        await page.wait_for_timeout(250)
                        sig_opts = page.locator(
                            ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                        )
                        if target_sigun and await sig_opts.filter(has_text=target_sigun).count() > 0:
                            await sig_opts.filter(has_text=target_sigun).first.click()
                        elif await sig_opts.count() > 0:
                            await sig_opts.first.click()
                        await page.wait_for_timeout(250)
                    except Exception:
                        pass

                # 2. 전기차 구매보조금 신청 지역 (환경변수 명시 시에만 설정, 기본값은 미설정하여 보조금 상한가 해제)
                if SUBSIDY_SIDO and SUBSIDY_SIGUN:
                    sub_sido_input = dialog.locator("input[placeholder='시/도 선택']")
                    if await sub_sido_input.count() > 0:
                        try:
                            current_sub_sido = await sub_sido_input.input_value()
                            if current_sub_sido != SUBSIDY_SIDO:
                                await sub_sido_input.click()
                                await page.wait_for_timeout(200)

                                sub_sido_opt = page.locator(
                                    ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                                ).filter(has_text=re.compile(rf"^\s*{re.escape(SUBSIDY_SIDO)}\s*$"))
                                if await sub_sido_opt.count() == 0:
                                    sub_sido_opt = page.locator(
                                        ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                                    ).filter(has_text=SUBSIDY_SIDO)

                                if await sub_sido_opt.count() > 0:
                                    await sub_sido_opt.first.click()
                                    await page.wait_for_timeout(250)

                            sub_sig_input = dialog.locator("input[placeholder='시/군 선택']")
                            if await sub_sig_input.count() > 0:
                                current_sub_sig = await sub_sig_input.input_value()
                                if current_sub_sig != SUBSIDY_SIGUN:
                                    await sub_sig_input.click()
                                    await page.wait_for_timeout(200)
                                    sub_sig_opts = page.locator(
                                        ".el-select-dropdown:not([style*='display: none']) .el-select-dropdown__item"
                                    )
                                    sub_sig_target = sub_sig_opts.filter(has_text=SUBSIDY_SIGUN)
                                    if await sub_sig_target.count() > 0:
                                        await sub_sig_target.first.click()
                                    elif await sub_sig_opts.count() > 0:
                                        await sub_sig_opts.first.click()
                                    await page.wait_for_timeout(200)
                        except Exception as exc:
                            if self._verbose():
                                print(f"[{sido}] 보조금 지역({SUBSIDY_SIDO} {SUBSIDY_SIGUN}) 설정 참고: {exc}")

                # 3. 변경 버튼 클릭하여 적용
                change_btn = dialog.locator("button:has-text('변경')")
                if await change_btn.count() > 0:
                    try:
                        await change_btn.click()
                        await page.wait_for_timeout(1000)
                        print(f"[{sido}] 배송지역 변경 완료 (현재 수집 누적: {len(self._all_captured_api_items)}대)")
                    except Exception as exc:
                        print(f"[{sido}] 변경 버튼 클릭 실패: {exc}")

        # 정규화 및 중복 제거
        results: List[Dict[str, Any]] = []
        seen_run_ids = set()

        for raw_item in self._all_captured_api_items:
            normalized = self._normalize_api_item(raw_item)
            vid = normalized["id"]
            if vid and vid not in seen_run_ids:
                seen_run_ids.add(vid)
                results.append(normalized)

        if not results:
            cards = await self._extract_result_cards(page)
            for card in cards:
                text = card.get("text", "")
                link = card.get("href", "")
                vid = self._dedupe_key(text, link)
                if vid not in seen_run_ids:
                    seen_run_ids.add(vid)
                    results.append({
                        "id": vid,
                        "name": text[:80],
                        "trim": "미상",
                        "color": "미상",
                        "price": 0,
                        "deliveryCenter": "미상",
                        "options": "",
                        "link": link,
                    })

        return self.filter_electric_vehicles(results)

    async def run(self) -> List[Dict[str, Any]]:
        if async_playwright is None:
            raise RuntimeError(
                "Playwright가 설치되지 않았습니다. pip install playwright 및 playwright install chromium 를 먼저 실행하세요."
            )

        headless = os.getenv("HEADLESS", "true").strip().lower() not in {"0", "false", "no"}
        save_debug = os.getenv("DEBUG_ARTIFACTS", "false").strip().lower() in {"1", "true", "yes"}

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
        ]

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=headless, args=launch_args)
            context = await browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                locale="ko-KR",
                timezone_id="Asia/Seoul",
            )
            page = await context.new_page()
            await page.route(
                re.compile(r"/exhibition/cars(?:/[^?]*)?(?:\?.*)?$"),
                self._handle_cars_route,
            )
            page.on("request", self._capture_cars_request)
            page.on("response", self._capture_vehicle_response)
            try:
                if not await self._open_page(page):
                    print("활성 기획전이 없어 차량 검색을 종료합니다.")
                    return []
                results = await self._scan_region(page)

                # 매칭 차량(특급 매칭 및 관심 차량) 발견 시 동일 세션에서 즉시 원클릭 자동 견적/계약 URL 생성
                seen_ids = self.load_seen()
                for car in results:
                    cid = car.get("id")
                    if cid and cid not in seen_ids:
                        try:
                            from app.telegram import TelegramNotifier
                            cat = TelegramNotifier.classify_target(car)
                            if cat in (1, 2) and car.get("car_prod_no"):
                                from app.contract_service import ContractService
                                print(f"⚡ 매칭 차량(순위 {cat}, {car.get('name')}) 자동 견적/계약 URL 생성 시작...")
                                est_url = await ContractService.generate_auto_contract_url(
                                    page,
                                    car_prod_no=car["car_prod_no"],
                                    criterion_ym=car.get("criterion_ym", ""),
                                    exhb_no=car.get("exhb_no", self.exhibition_no),
                                )
                                if est_url:
                                    car["contract_url"] = est_url
                                    print(f"✅ 자동 견적 URL 생성 완료: {est_url}")
                        except Exception as exc:
                            print(f"자동 견적 URL 생성 중 오류 ({cid}): {exc}")

                await self._print_network_candidates()
                if save_debug:
                    await page.screenshot(path="casper-debug.png", full_page=True)
                    Path("casper-debug.html").write_text(await page.content(), encoding="utf-8")
                    print("진단 파일 저장: casper-debug.png, casper-debug.html")
                return results
            finally:
                await context.close()
                await browser.close()

    def scan_once(self) -> List[Dict[str, Any]]:
        async def _inner() -> List[Dict[str, Any]]:
            return await self.run()
        return asyncio.run(_inner())


async def main() -> None:
    exhibition_no = load_saved_exhibition_no("state.json")
    if not exhibition_no:
        print("[Monitor] state.json에 기획전 번호가 없어 검색을 종료합니다.")
        return
    monitor = BrowserMonitor(exhibition_no=exhibition_no, state_file="state.json")
    try:
        vehicles = await monitor.run()
        if not vehicles:
            print("선택하신 조건에 맞는 기획전 차량이 없습니다.")
            return
        for item in vehicles:
            print(item)
    except Exception as exc:
        print(f"브라우저 검색 중 오류: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
