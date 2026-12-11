"""기상청 호출 자가 치유 로직 검증 (표준 라이브러리 unittest, 네트워크 호출 없음).

실행 (프로젝트 루트에서):
    .venv\\Scripts\\python.exe -m unittest tests.test_kma_healing -v

requests.get 을 모킹하고, DB 는 임시 파일을 사용하므로 weather_logs.db 를 건드리지 않는다.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import requests

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from backend import main  # noqa: E402

TEST_KEY = "TEST-KEY-NOT-REAL"  # 실제 키가 아님. 응답·메시지에 섞여 들어가지 않는지 검사용

NCST_ITEMS = [
    {"category": "T1H", "obsrValue": "5.8"},
    {"category": "REH", "obsrValue": "67"},
    {"category": "WSD", "obsrValue": "2.4"},
    {"category": "PTY", "obsrValue": "0"},
]
FCST_ITEMS = [
    {"category": "SKY", "fcstDate": "20261211", "fcstTime": "1500", "fcstValue": "1"},
    {"category": "SKY", "fcstDate": "20261211", "fcstTime": "1400", "fcstValue": "4"},
    {"category": "TMP", "fcstDate": "20261211", "fcstTime": "1400", "fcstValue": "6"},
]


def ok_payload(items) -> dict:
    """정상 응답 JSON 구조 (items 가 "" 이면 조회 결과 없음)."""
    return {
        "response": {
            "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
            "body": {"items": {"item": items} if items != "" else ""},
        }
    }


class FakeResp:
    def __init__(self, status: int = 200, payload=None, json_error: bool = False):
        self.status_code = status
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("Expecting value: XML 응답")
        return self._payload


class KmaHealingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            mock.patch.object(main, "DB_PATH", Path(self._tmp.name) / "test_logs.db"),
            mock.patch.object(main, "KMA_SERVICE_KEY", TEST_KEY),
        ]
        for p in self._patches:
            p.start()
        main.init_db()
        main._KMA_CACHE.clear()
        self.routes: dict[str, object] = {}
        self._get = mock.patch.object(main.requests, "get", side_effect=self._fake_get)
        self.mock_get = self._get.start()

    def tearDown(self) -> None:
        self._get.stop()
        for p in reversed(self._patches):
            p.stop()
        main._KMA_CACHE.clear()
        self._tmp.cleanup()

    # --- 헬퍼 -----------------------------------------------------------
    def _fake_get(self, url, params=None, timeout=None):
        route = self.routes[url]
        if isinstance(route, Exception):
            raise route
        return route

    def set_all(self, ncst, fcst=None) -> None:
        self.routes[main.KMA_ULTRA_NCST_URL] = ncst
        self.routes[main.KMA_ULTRA_FCST_URL] = fcst if fcst is not None else ncst

    def set_ok(self) -> None:
        self.set_all(
            FakeResp(200, ok_payload(NCST_ITEMS)),
            FakeResp(200, ok_payload(FCST_ITEMS)),
        )
        self.routes[main.KMA_ULTRA_NCST_URL] = FakeResp(200, ok_payload(NCST_ITEMS))
        self.routes[main.KMA_ULTRA_FCST_URL] = FakeResp(200, ok_payload(FCST_ITEMS))

    def set_fail_both(self, resp) -> None:
        self.routes[main.KMA_ULTRA_NCST_URL] = resp
        self.routes[main.KMA_ULTRA_FCST_URL] = resp

    def assert_no_key_leak(self, w) -> None:
        self.assertNotIn(TEST_KEY, w.note or "")
        self.assertNotIn(TEST_KEY, w.source)
        self.assertNotIn("serviceKey", w.note or "")

    def db_rows(self) -> list[dict]:
        return main.fetch_weather_logs(100)

    # --- (a) 정상 응답 ---------------------------------------------------
    def test_a_normal_response_uses_kma(self) -> None:
        self.set_ok()
        w = main.get_current_weather(55, 127)

        self.assertEqual(w.source, main.KMA_SOURCE_LABEL)
        self.assertIsNone(w.note)
        self.assertEqual(w.temperature_c, 5.8)
        self.assertEqual(w.humidity_pct, 67.0)
        self.assertEqual(w.wind_ms, 2.4)
        self.assertEqual(w.condition, "흐림")  # 가장 이른 SKY 예보(1400, 4=흐림)
        self.assertEqual(w.precipitation, "강수 없음")
        self.assertIsNotNone(w.log_id)
        self.assertEqual(self.db_rows()[0]["id"], w.log_id)

        # 요청 파라미터: JSON 응답 요청 + 디코딩된 키 전달 확인 (값은 출력하지 않음)
        params = self.mock_get.call_args_list[0].kwargs["params"]
        self.assertEqual(params["dataType"], "JSON")
        self.assertEqual(params["serviceKey"], TEST_KEY)

    # --- (b) 403 + 캐시 있음 → 캐시 폴백 ---------------------------------
    def test_b_403_with_fresh_cache_uses_cache(self) -> None:
        self.set_ok()
        first = main.get_current_weather(55, 127)  # 캐시 적재

        self.set_fail_both(FakeResp(403))
        w = main.get_current_weather(55, 127)

        self.assertEqual(w.source, main.KMA_CACHED_SOURCE_LABEL)
        self.assertNotEqual(w.source, main.KMA_SOURCE_LABEL)
        self.assertIn("HTTP 403", w.note)
        self.assertIn("캐시 사용", w.note)
        self.assertEqual(w.temperature_c, first.temperature_c)
        self.assertEqual(w.condition, "흐림 (캐시)")
        self.assertIsNotNone(w.log_id)
        self.assertEqual(len(self.db_rows()), 2)  # 캐시 값도 DB 에 적재
        self.assertEqual(self.db_rows()[0]["id"], w.log_id)
        self.assert_no_key_leak(w)

    # --- (c) 403 + 캐시 없음 → mock 폴백 ---------------------------------
    def test_c_403_without_cache_falls_back_to_mock(self) -> None:
        self.set_fail_both(FakeResp(403))
        w = main.get_current_weather(55, 127)

        self.assertEqual(w.source, "mock")
        self.assertIn("HTTP 403", w.note)
        self.assertIn("유효한 캐시 없음", w.note)
        self.assertTrue(14.0 <= w.temperature_c <= 24.0)  # fetch_mock_current 범위
        self.assertIsNotNone(w.log_id)
        self.assert_no_key_leak(w)

    def test_c2_stale_cache_falls_back_to_mock(self) -> None:
        self.set_ok()
        main.get_current_weather(55, 127)
        raw, _ = main._KMA_CACHE[(55, 127)]
        old = datetime.now(main.KST) - main.KMA_CACHE_MAX_AGE - timedelta(minutes=1)
        main._KMA_CACHE[(55, 127)] = (raw, old)  # 60분 초과 캐시

        self.set_fail_both(FakeResp(403))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("캐시 만료", w.note)

    # --- (d) JSON 파싱 실패 ----------------------------------------------
    def test_d_json_parse_failure(self) -> None:
        self.set_fail_both(FakeResp(200, json_error=True))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("응답 파싱 실패", w.note)
        self.assertIsNotNone(w.log_id)

    # --- (e) resultCode 오류 ---------------------------------------------
    def test_e_result_code_error(self) -> None:
        bad = FakeResp(200, {"response": {"header": {
            "resultCode": "03", "resultMsg": "NODATA_ERROR"}, "body": {"items": ""}}})
        self.set_fail_both(bad)
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("기상청 API 오류 03: NODATA_ERROR", w.note)

    def test_e2_result_code_error_uses_cache_when_available(self) -> None:
        self.set_ok()
        main.get_current_weather(55, 127)
        self.set_fail_both(FakeResp(200, {"response": {"header": {
            "resultCode": "22", "resultMsg": "LIMITED_NUMBER_OF_SERVICE_REQUESTS"},
            "body": {"items": ""}}}))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, main.KMA_CACHED_SOURCE_LABEL)
        self.assertIn("기상청 API 오류 22", w.note)

    # --- 추가: items 없음 / 연결 실패 / 5xx / 키 미설정 / 하늘상태만 실패 --
    def test_f_items_empty_is_handled(self) -> None:
        self.set_fail_both(FakeResp(200, ok_payload("")))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("items 없음", w.note)

    def test_g_connection_error(self) -> None:
        self.set_fail_both(requests.ConnectionError("boom"))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("연결 실패", w.note)

    def test_h_timeout_error(self) -> None:
        self.set_fail_both(requests.Timeout("slow"))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, "mock")
        self.assertIn("연결 실패", w.note)

    def test_i_server_error_5xx(self) -> None:
        self.set_fail_both(FakeResp(503))
        w = main.get_current_weather(55, 127)
        self.assertIn("HTTP 503", w.note)
        self.assertIn("서버 오류", w.note)

    def test_j_key_missing(self) -> None:
        with mock.patch.object(main, "KMA_SERVICE_KEY", ""):
            w = main.get_current_weather(55, 127)
        self.mock_get.assert_not_called()
        self.assertEqual(w.source, "mock")
        self.assertIn("설정되지 않았습니다", w.note)

    def test_k_sky_failure_keeps_observation(self) -> None:
        self.routes[main.KMA_ULTRA_NCST_URL] = FakeResp(200, ok_payload(NCST_ITEMS))
        self.routes[main.KMA_ULTRA_FCST_URL] = FakeResp(403)
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, main.KMA_SOURCE_LABEL)  # 실황은 살린다
        self.assertEqual(w.temperature_c, 5.8)
        self.assertEqual(w.condition, "정보 없음")  # SKY 없음, 강수 없음

    def test_l_malformed_items_do_not_crash(self) -> None:
        items = [{"category": "T1H"}, {"obsrValue": "1"}, {"category": "REH", "obsrValue": "x"},
                 {"category": "WSD", "obsrValue": "3.1"}]
        self.set_fail_both(FakeResp(200, ok_payload(items)))
        self.routes[main.KMA_ULTRA_NCST_URL] = FakeResp(200, ok_payload(items))
        w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, main.KMA_SOURCE_LABEL)
        self.assertIsNone(w.temperature_c)
        self.assertEqual(w.wind_ms, 3.1)

    def test_m_sqlite_insert_failure_does_not_break_response(self) -> None:
        self.set_ok()
        with mock.patch.object(main, "insert_weather_log",
                               side_effect=sqlite3.OperationalError("database is locked")):
            w = main.get_current_weather(55, 127)
        self.assertEqual(w.source, main.KMA_SOURCE_LABEL)
        self.assertIsNone(w.log_id)


if __name__ == "__main__":
    unittest.main()
