# Casper Vehicle Monitor

GitHub Actions 환경에서 현대 캐스퍼 특별기획전 페이지를 주기적으로 확인하고, 신규 차량이 등록되면 Telegram 채널로 알림을 보냅니다.

## 구성

- GitHub Actions: 정기 실행
- Python: 웹페이지/JSON 조회
- Telegram Bot API: 알림 전송
- state.json: 마지막으로 전송한 차량 ID 저장

## 필수 설정

GitHub 저장소의 Secrets 또는 Variables에 다음 값을 등록하면 됩니다.

- `TELEGRAM_BOT_TOKEN`: Telegram Bot 토큰
- `TELEGRAM_CHAT_ID`: 채널 또는 그룹의 chat id
- `state.json`의 `exhibition_no`: 모니터링에 사용할 기획전 번호

차량 수집은 선택된 기획전에서 `2027 캐스퍼 일렉트릭`과 `2026 캐스퍼 일렉트릭`을 각각 조회하고, 출고센터 필터는 `전체`로 설정합니다. 배송지역(시/도·시/군/구)을 순회하지 않고 모든 출고센터의 차량을 한 번에 조회합니다. 한 페이지에 최대 18대가 표시되므로, 응답의 `totalCount`를 기준으로 2페이지 이후도 모두 조회합니다(사이트의 요청 헤더를 재사용해 API를 직접 호출하고, 실패하면 화면의 페이지 버튼을 눌러 수집).

수집 범위가 변경되면 이전 차량 ID를 초기화하므로, 범위 변경 후 첫 실행에서는 현재 등록 차량도 다시 알림될 수 있습니다.

모니터는 `state.json`에 기획전 번호가 없으면 검색을 시작하지 않습니다. 기획전 페이지가 비활성일 때에는 기존 홈페이지 기획전 링크 자동 탐색을 수행합니다.

## 로컬 실행

```bash
python -m venv .venv
. .venv\Scripts\activate
pip install -r requirements.txt
set TELEGRAM_BOT_TOKEN=YOUR_BOT_TOKEN
set TELEGRAM_CHAT_ID=YOUR_CHAT_ID
python app/monitor.py
```

PC에서 GitHub Actions와 같은 URL을 브라우저로 확인하려면 PowerShell에서 다음처럼 실행합니다.

```powershell
$env:TELEGRAM_BOT_TOKEN=""
$env:TELEGRAM_CHAT_ID=""
$env:HEADLESS="false"
$env:DEBUG_ARTIFACTS="true"
python -m app.monitor
```

실행 URL은 `state.json`의 `exhibition_no` 값으로 구성되며, 실행 후 `casper-debug.png`와 `casper-debug.html`이 생성됩니다.

## GitHub Actions 자동 실행

워크플로는 10분마다 실행됩니다.

- `.github/workflows/casper-monitor.yml`

수동 실행도 가능합니다.

## 동작 방식

1. Hyundai Casper 전시 API를 조회
2. 현재 차량 목록을 모아서 ID 기준으로 비교
3. 이전에 본 적 없는 차량만 필터링
4. Telegram 메시지 전송
5. `state.json`에 신규 ID를 저장

## 주의

- `state.json`은 GitHub Actions에서 커밋되어 다음 실행 시 재사용됩니다.
- 의도치 않은 중복 전송을 막기 위해 차량 고유 ID 기준으로 판별합니다.
- 홈페이지 구조가 변경되면 `app/casper_client.py`의 파싱 로직을 조정해야 합니다.
