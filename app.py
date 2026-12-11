"""myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 미니 백엔드).

실행:
    uvicorn app:app --reload --host 127.0.0.1 --port 8000

기상청 초단기실황 API 키는 환경변수 KMA_SERVICE_KEY 로 설정합니다.
키가 없거나 호출이 실패하면 mock 데이터로 대시보드가 계속 동작합니다.
"""

from __future__ import annotations

import logging
import os
import random
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"                 # images/sky.jpg 위치
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"

KST = timezone(timedelta(hours=9))
KMA_ULTRA_NCST_URL = (
    "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
)
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "")
DEFAULT_LOCATION = "서울"
DEFAULT_GRID = (60, 127)  # 기상청 격자 좌표 (nx, ny) - 서울

PTY_LABELS = {
    0: "강수 없음",
    1: "비",
    2: "비/눈",
    3: "눈",
    5: "빗방울",
    6: "빗방울/눈날림",
    7: "눈날림",
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("myAISky")

# 온도 트렌드용 최근 관측값 메모리 저장소 (프로세스 재시작 시 초기화)
weather_history: deque[dict] = deque(maxlen=48)

app = FastAPI(title="myAISky API", version="0.1.0")

# 배경 이미지 등 정적 파일: /images/sky.jpg 로 접근
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")


# ---------------------------------------------------------------------------
# 응답 모델
# ---------------------------------------------------------------------------
class WeatherData(BaseModel):
    location: str
    temperature_c: float | None = None   # 기온 (T1H, ℃)
    humidity_pct: float | None = None    # 습도 (REH, %)
    wind_ms: float | None = None         # 풍속 (WSD, m/s)
    precipitation: str                   # 강수 형태 (PTY 코드 → 라벨)
    observed_at: str                     # 관측 기준 시각 (KST)
    source: str                          # "KMA 초단기실황" 또는 "mock"
    note: str | None = None              # 폴백 사유 등


# ---------------------------------------------------------------------------
# 기상청 API 연동
# ---------------------------------------------------------------------------
def _kma_base_datetime(now: datetime) -> tuple[str, str]:
    """초단기실황은 매시 40분경 발표되므로, 45분 이전이면 이전 시각을 사용한다."""
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.strftime("%Y%m%d"), now.strftime("%H00")


def fetch_kma_current(nx: int, ny: int) -> dict[str, float]:
    """기상청 초단기실황 조회 → {'T1H': 21.3, 'REH': 55.0, ...} 형태로 반환.

    NOTE: data.go.kr 에서 발급받은 'Decoding' 키를 그대로 넣으면 requests 가 인코딩합니다.
    """
    if not KMA_SERVICE_KEY:
        raise RuntimeError("KMA_SERVICE_KEY 환경변수가 설정되지 않았습니다.")

    base_date, base_time = _kma_base_datetime(datetime.now(KST))
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 10,
        "dataType": "JSON",
        "base_date": base_date,
        "base_time": base_time,
        "nx": nx,
        "ny": ny,
    }
    resp = requests.get(KMA_ULTRA_NCST_URL, params=params, timeout=5)
    resp.raise_for_status()

    body = resp.json()["response"]
    header = body["header"]
    if header["resultCode"] != "00":
        raise RuntimeError(f"기상청 API 오류: {header['resultMsg']}")

    items = body["body"]["items"]["item"]
    return {item["category"]: float(item["obsrValue"]) for item in items}


def fetch_mock_current() -> dict[str, float]:
    """API 키가 없을 때 쓰는 샘플 데이터 (대시보드 개발/샌드박스용)."""
    return {
        "T1H": round(random.uniform(14.0, 24.0), 1),
        "REH": round(random.uniform(40.0, 70.0), 1),
        "WSD": round(random.uniform(0.5, 6.0), 1),
        "PTY": 0,
    }


def get_current_weather(nx: int = DEFAULT_GRID[0], ny: int = DEFAULT_GRID[1]) -> WeatherData:
    """실데이터 조회를 시도하고, 실패하면 mock 데이터로 폴백한다."""
    now = datetime.now(KST)
    note = None
    try:
        raw = fetch_kma_current(nx, ny)
        source = "KMA 초단기실황"
    except Exception as exc:  # 네트워크/키/파싱 오류 모두 폴백
        logger.warning("기상청 API 조회 실패, mock 사용: %s", exc)
        raw = fetch_mock_current()
        source = "mock"
        note = str(exc)

    pty = int(raw.get("PTY", 0))
    data = WeatherData(
        location=DEFAULT_LOCATION,
        temperature_c=raw.get("T1H"),
        humidity_pct=raw.get("REH"),
        wind_ms=raw.get("WSD"),
        precipitation=PTY_LABELS.get(pty, "알 수 없음"),
        observed_at=now.strftime("%Y-%m-%d %H:%M"),
        source=source,
        note=note,
    )
    weather_history.append({"time": data.observed_at, "temperature_c": data.temperature_c})
    return data


# ---------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------
@app.get("/", response_class=FileResponse)
def dashboard() -> FileResponse:
    """대시보드 HTML 반환 (배경: /images/sky.jpg)."""
    return FileResponse(TEMPLATE_PATH, media_type="text/html; charset=utf-8")


@app.get("/api/weather", response_model=WeatherData)
def api_weather(nx: int = DEFAULT_GRID[0], ny: int = DEFAULT_GRID[1]) -> WeatherData:
    """현재 기온·상태를 JSON 으로 반환."""
    return get_current_weather(nx, ny)


@app.get("/api/weather/history")
def api_weather_history() -> list[dict]:
    """온도 트렌드 차트용 최근 관측 기록."""
    return list(weather_history)


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "kma_key_configured": bool(KMA_SERVICE_KEY),
        "time": datetime.now(KST).isoformat(timespec="seconds"),
    }
