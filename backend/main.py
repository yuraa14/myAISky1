"""myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 백엔드).

실행 (프로젝트 루트에서):
    uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
    또는 run.bat 더블클릭

구조:
    backend/main.py        : FastAPI 앱, 기상청 연동, SQLite 적재 API
    backend/weather_logs.db: 서버 시작 시 자동 생성되는 SQLite DB (git 제외)
    frontend/              : 대시보드 HTML 및 정적 파일 (images/sky.jpg 등)

기상청 인증키는 환경변수 KMA_SERVICE_KEY 에서 읽습니다.
프로젝트 루트의 .env 파일(git 제외)에 적어두면 서버 시작 시 자동으로 로드됩니다.
키가 없거나 호출이 실패하면 mock 데이터로 대시보드가 계속 동작합니다.
"""

from __future__ import annotations

import logging
import os
import random
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator
from urllib.parse import unquote

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 경로 및 기본 설정 (모든 경로는 파일 위치 기준으로 계산 → 실행 위치와 무관)
# ---------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_DIR / "frontend"
DASHBOARD_PATH = FRONTEND_DIR / "index.html"
DB_PATH = BACKEND_DIR / "weather_logs.db"
ENV_PATH = PROJECT_DIR / ".env"


def _load_dotenv(path: Path) -> None:
    """간단한 .env 로더 (KEY=VALUE 형식). 이미 설정된 환경변수는 덮어쓰지 않는다."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(ENV_PATH)

KST = timezone(timedelta(hours=9))
KMA_ULTRA_NCST_URL = (
    "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
)
KMA_ULTRA_FCST_URL = (
    "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtFcst"
)
# 공공데이터포털 키는 인코딩(%2F 등) 형태로 발급되므로, requests 가 다시 인코딩하지 않도록 디코딩한다.
KMA_SERVICE_KEY = unquote(os.getenv("KMA_SERVICE_KEY", "").strip())
DEFAULT_LOCATION = "서울"
DEFAULT_GRID = (55, 127)  # 기상청 격자 좌표 (nx, ny) - 서울

PTY_LABELS = {
    0: "강수 없음",
    1: "비",
    2: "비/눈",
    3: "눈",
    5: "빗방울",
    6: "빗방울/눈날림",
    7: "눈날림",
}
SKY_LABELS = {1: "맑음", 3: "구름많음", 4: "흐림"}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("myAISky")


# ---------------------------------------------------------------------------
# SQLite 적재 허브
# ---------------------------------------------------------------------------
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS weather_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    temperature REAL,
    "condition" TEXT NOT NULL,
    timestamp   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_weather_logs_timestamp ON weather_logs (timestamp);
"""


def get_connection() -> sqlite3.Connection:
    """DB 연결을 만든다. 행을 dict처럼 다루기 위해 row_factory 지정."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """DB 파일과 테이블이 없으면 자동 생성한다 (여러 번 호출해도 안전)."""
    with closing(get_connection()) as conn, conn:
        conn.executescript(SCHEMA_SQL)
    logger.info("SQLite DB 준비 완료: %s", DB_PATH)


def insert_weather_log(temperature: float | None, condition: str, timestamp: str) -> int:
    """기상 데이터 1건 적재. 값은 파라미터 바인딩으로 전달해 SQL 인젝션을 막는다."""
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            'INSERT INTO weather_logs (temperature, "condition", timestamp) VALUES (?, ?, ?)',
            (temperature, condition, timestamp),
        )
        return int(cur.lastrowid)


def fetch_weather_logs(limit: int) -> list[dict]:
    """최신순으로 기상 기록을 조회한다."""
    with closing(get_connection()) as conn:
        rows = conn.execute(
            'SELECT id, temperature, "condition", timestamp FROM weather_logs '
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_db()  # 서버 시작 시 DB 자동 생성
    yield


# ---------------------------------------------------------------------------
# 앱 및 정적 파일
# ---------------------------------------------------------------------------
app = FastAPI(title="myAISky API", version="0.3.0", lifespan=lifespan)

# /static/... 전체 프론트 자산, /images/sky.jpg 는 대시보드 HTML 의 배경 경로
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
app.mount("/images", StaticFiles(directory=FRONTEND_DIR / "images"), name="images")


# ---------------------------------------------------------------------------
# 응답 모델
# ---------------------------------------------------------------------------
class WeatherData(BaseModel):
    log_id: int | None = None            # DB 적재 시 생성된 id
    location: str
    temperature_c: float | None = None   # 기온 (T1H, ℃)
    humidity_pct: float | None = None    # 습도 (REH, %)
    wind_ms: float | None = None         # 풍속 (WSD, m/s)
    condition: str                       # 날씨 상태 (강수 우선, 없으면 하늘상태)
    precipitation: str                   # 강수 형태 (PTY 코드 → 라벨)
    observed_at: str                     # 관측 기준 시각 (KST)
    source: str                          # "KMA 초단기실황" 또는 "mock"
    note: str | None = None              # 폴백 사유 등


class WeatherLog(BaseModel):
    id: int
    temperature: float | None
    condition: str
    timestamp: str


# ---------------------------------------------------------------------------
# 기상청 API 연동
# ---------------------------------------------------------------------------
def _ncst_base(now: datetime) -> tuple[str, str]:
    """초단기실황은 매시 40분경 발표되므로, 45분 이전이면 이전 시각을 사용한다."""
    if now.minute < 45:
        now -= timedelta(hours=1)
    return now.strftime("%Y%m%d"), now.strftime("%H00")


def _fcst_base(now: datetime) -> tuple[str, str]:
    """초단기예보는 매시 45분에 발표(base_time = HH30)되므로 그 이전이면 이전 시각을 사용한다."""
    base = now if now.minute >= 45 else now - timedelta(hours=1)
    return base.strftime("%Y%m%d"), base.strftime("%H30")


def _kma_get_items(url: str, base_date: str, base_time: str, nx: int, ny: int,
                   num_rows: int) -> list[dict]:
    """기상청 API 를 호출하고 response.body.items.item 목록을 반환한다.

    오류 메시지에는 요청 URL(=인증키 포함)이 들어가지 않도록 가공한다.
    """
    if not KMA_SERVICE_KEY:
        raise RuntimeError("KMA_SERVICE_KEY 환경변수가 설정되지 않았습니다.")

    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": num_rows,
        "dataType": "JSON",
        "base_date": base_date,
        "base_time": base_time,
        "nx": nx,
        "ny": ny,
    }
    try:
        resp = requests.get(url, params=params, timeout=5)
    except requests.RequestException as exc:
        raise RuntimeError(f"기상청 API 연결 실패 ({type(exc).__name__})") from None
    if resp.status_code != 200:
        raise RuntimeError(f"기상청 API HTTP {resp.status_code}")

    try:
        body = resp.json()["response"]
    except (ValueError, KeyError):
        # 인증키 미등록 등은 XML/텍스트 오류로 내려온다
        raise RuntimeError("기상청 API 응답 파싱 실패 (인증키 또는 요청값 확인)") from None

    header = body["header"]
    if header["resultCode"] != "00":
        raise RuntimeError(f"기상청 API 오류 {header['resultCode']}: {header['resultMsg']}")

    return body["body"]["items"]["item"]


def fetch_kma_current(nx: int, ny: int) -> dict[str, float]:
    """초단기실황(getUltraSrtNcst): 기온(T1H), 습도(REH), 풍속(WSD), 강수형태(PTY)."""
    base_date, base_time = _ncst_base(datetime.now(KST))
    items = _kma_get_items(KMA_ULTRA_NCST_URL, base_date, base_time, nx, ny, 10)
    return {item["category"]: float(item["obsrValue"]) for item in items}


def fetch_kma_sky(nx: int, ny: int) -> int | None:
    """초단기예보(getUltraSrtFcst)에서 가장 가까운 시각의 하늘상태(SKY) 코드를 가져온다."""
    base_date, base_time = _fcst_base(datetime.now(KST))
    items = _kma_get_items(KMA_ULTRA_FCST_URL, base_date, base_time, nx, ny, 60)
    sky_items = [item for item in items if item["category"] == "SKY"]
    if not sky_items:
        return None
    nearest = min(sky_items, key=lambda item: (item["fcstDate"], item["fcstTime"]))
    return int(float(nearest["fcstValue"]))


def fetch_kma_realtime(nx: int, ny: int) -> dict[str, float | None]:
    """실황(기온·습도·풍속·강수)과 예보의 하늘상태를 합쳐서 반환한다."""
    raw: dict[str, float | None] = dict(fetch_kma_current(nx, ny))
    try:
        raw["SKY"] = fetch_kma_sky(nx, ny)
    except RuntimeError as exc:
        # 하늘상태만 실패한 경우에도 실황 데이터는 살린다
        logger.warning("초단기예보(SKY) 조회 실패: %s", exc)
        raw["SKY"] = None
    return raw


def fetch_mock_current() -> dict[str, float | None]:
    """API 키가 없거나 호출이 실패할 때 쓰는 샘플 데이터."""
    return {
        "T1H": round(random.uniform(14.0, 24.0), 1),
        "REH": round(random.uniform(40.0, 70.0), 1),
        "WSD": round(random.uniform(0.5, 6.0), 1),
        "PTY": 0,
        "SKY": random.choice([1, 3, 4]),
    }


def build_condition(pty: int, sky: int | None) -> str:
    """강수가 있으면 강수 형태, 없으면 하늘상태를 날씨 상태로 쓴다."""
    if pty:
        return PTY_LABELS.get(pty, "알 수 없음")
    return SKY_LABELS.get(sky, "정보 없음") if sky is not None else "정보 없음"


def get_current_weather(nx: int = DEFAULT_GRID[0], ny: int = DEFAULT_GRID[1]) -> WeatherData:
    """기상청 실데이터를 조회(실패 시 mock 폴백)하고 SQLite 에 적재한 뒤 결과를 반환한다."""
    now = datetime.now(KST)
    note = None
    try:
        raw = fetch_kma_realtime(nx, ny)
        source = "KMA 초단기실황"
    except RuntimeError as exc:
        logger.warning("기상청 API 조회 실패, mock 사용: %s", exc)
        raw = fetch_mock_current()
        source = "mock"
        note = str(exc)

    pty = int(raw.get("PTY") or 0)
    sky = raw.get("SKY")
    sky_code = int(sky) if sky is not None else None
    data = WeatherData(
        location=DEFAULT_LOCATION,
        temperature_c=raw.get("T1H"),
        humidity_pct=raw.get("REH"),
        wind_ms=raw.get("WSD"),
        condition=build_condition(pty, sky_code),
        precipitation=PTY_LABELS.get(pty, "알 수 없음"),
        observed_at=now.strftime("%Y-%m-%d %H:%M"),
        source=source,
        note=note,
    )
    data.log_id = insert_weather_log(
        temperature=data.temperature_c,
        condition=data.condition,
        timestamp=now.isoformat(timespec="seconds"),
    )
    return data


# ---------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------
@app.get("/", response_class=FileResponse)
def dashboard() -> FileResponse:
    """대시보드 HTML 반환 (배경: /images/sky.jpg)."""
    return FileResponse(DASHBOARD_PATH, media_type="text/html; charset=utf-8")


@app.get("/api/weather", response_model=WeatherData)
def api_weather(nx: int = DEFAULT_GRID[0], ny: int = DEFAULT_GRID[1]) -> WeatherData:
    """기상청 실시간 기온·날씨 상태를 조회해 DB 에 적재하고 JSON 으로 반환."""
    return get_current_weather(nx, ny)


@app.get("/api/logs", response_model=list[WeatherLog])
def api_logs(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    """적재된 기상 기록을 최신순으로 조회."""
    return fetch_weather_logs(limit)


@app.get("/api/logs/{log_id}", response_model=WeatherLog)
def api_log_by_id(log_id: int) -> dict:
    """id 로 기상 기록 1건 조회."""
    with closing(get_connection()) as conn:
        row = conn.execute(
            'SELECT id, temperature, "condition", timestamp FROM weather_logs WHERE id = ?',
            (log_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="해당 id의 기록이 없습니다.")
    return dict(row)


@app.get("/api/weather/history")
def api_weather_history(limit: int = Query(48, ge=1, le=500)) -> list[dict]:
    """온도 트렌드 차트용: 오래된 순으로 정렬된 최근 기온 기록."""
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT timestamp, temperature FROM weather_logs "
            "WHERE temperature IS NOT NULL ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"time": row["timestamp"], "temperature_c": row["temperature"]}
        for row in reversed(rows)
    ]


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "kma_key_configured": bool(KMA_SERVICE_KEY),
        "db_path": DB_PATH.name,
        "time": datetime.now(KST).isoformat(timespec="seconds"),
    }
