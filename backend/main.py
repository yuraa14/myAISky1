"""myAISky - AI Weather & Agent Monitoring Dashboard (FastAPI 백엔드).

실행 (프로젝트 루트에서):
    uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
    또는 run.bat 더블클릭

구조:
    backend/main.py        : FastAPI 앱, 기상청 연동, SQLite 적재 API
    backend/weather_logs.db: 서버 시작 시 자동 생성되는 SQLite DB (git 제외)
    frontend/              : 대시보드 HTML 및 정적 파일 (images/sky.jpg 등)

기상청 초단기실황 API 키는 환경변수 KMA_SERVICE_KEY 로 설정합니다.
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
    conn.execute("PRAGMA foreign_keys = ON")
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
app = FastAPI(title="myAISky API", version="0.2.0", lifespan=lifespan)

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
    """실데이터 조회(실패 시 mock 폴백) 후 SQLite 에 적재하고 결과를 반환한다."""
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
    data.log_id = insert_weather_log(
        temperature=data.temperature_c,
        condition=data.precipitation,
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
    """현재 기온·상태를 조회해 DB 에 적재하고 JSON 으로 반환."""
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
