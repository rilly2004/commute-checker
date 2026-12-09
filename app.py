from datetime import date, datetime, time
import os
from typing import Optional
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request
import requests

app = Flask(__name__)

KST = ZoneInfo("Asia/Seoul")
DIRECTIONS_5_URL = "https://maps.apigw.ntruss.com/map-direction/v1/driving"

CLIENT_ID = os.getenv("NCP_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("NCP_CLIENT_SECRET", "").strip()

START_COORD = "127.1397164185082,37.82496528070898"
GOAL_COORD = "127.20777894589482,37.64904428609501"

# 출근(집 -> 회사) 경로: 체감과 차이가 날 때 출근길 본선 도로 위 경유지로 조정
TO_WORK_ROUTES = {
    "경로1": {
        "name": "의정부",
        "waypoints": "127.13848833675378,37.68572913598695",
    },
    "경로2": {
        "name": "내촌",
        "waypoints": "127.18754063815234,37.71705577433023",
    },
}

# 퇴근(회사 -> 집) 경로: 현재 퇴근길은 체감과 비슷하므로 기존 좌표 유지
TO_HOME_ROUTES = {
    "경로1": {
        "name": "의정부",
        "waypoints": "127.15292076974352,37.672075003905064",
    },
    "경로2": {
        "name": "내촌",
        "waypoints": "127.15839515433882,37.67187406874354",
    },
}

SHIFT_CYCLE = ["주간", "야간", "비번", "휴무"]

RAW_ANCHOR_DATE = os.getenv("SHIFT_ANCHOR_DATE", "2026-12-07").strip()
RAW_ANCHOR_SHIFT = os.getenv("SHIFT_ANCHOR_SHIFT", "야간").strip()

try:
    SHIFT_ANCHOR_DATE = date.fromisoformat(RAW_ANCHOR_DATE)
except ValueError:
    SHIFT_ANCHOR_DATE = date(2026, 12, 7)

SHIFT_ANCHOR_SHIFT = (
    RAW_ANCHOR_SHIFT if RAW_ANCHOR_SHIFT in SHIFT_CYCLE else "야간"
)

# 이미 알림을 발송한 (날짜, 방향) 키 저장 (인스턴스 재시작 시 초기화됨)
NOTIFIED_SLOTS: set[tuple[str, str]] = set()


def get_today_shift(now: Optional[datetime] = None) -> str:
    if now is None:
        now = datetime.now(KST)
    days_passed = (now.date() - SHIFT_ANCHOR_DATE).days
    anchor_index = SHIFT_CYCLE.index(SHIFT_ANCHOR_SHIFT)
    today_index = (anchor_index + days_passed) % len(SHIFT_CYCLE)
    return SHIFT_CYCLE[today_index]


def determine_schedule(now: Optional[datetime] = None) -> tuple[bool, Optional[str], str]:
    if now is None:
        now = datetime.now(KST)

    current_time = now.time()
    shift = get_today_shift(now)

    if shift == "주간":
        if time(7, 40) <= current_time < time(8, 10):
            return True, "to_work", "주간 출근 시간"
        if time(18, 30) <= current_time < time(19, 0):
            return True, "to_home", "주간 퇴근 시간"
    elif shift == "야간":
        if time(16, 40) <= current_time < time(17, 20):
            return True, "to_work", "야간 출근 시간"
    elif shift == "비번":
        if time(9, 0) <= current_time < time(9, 20):
            return True, "to_home", "비번 퇴근 시간"

    return False, None, f"{shift} 근무일 - 출퇴근 시간 외"


def _validate_coord(coord: str, label: str) -> None:
    if not coord or "," not in coord or "000000" in coord:
        raise ValueError(f"{label} 좌표('{coord}')가 실제 값으로 설정되지 않았습니다.")


def get_free_route_info(
    start: str,
    goal: str,
    waypoints: Optional[str] = None,
) -> dict:
    if not CLIENT_ID or not CLIENT_SECRET:
        raise ValueError("NCP_CLIENT_ID 또는 NCP_CLIENT_SECRET 환경변수가 비어 있습니다.")

    _validate_coord(start, "출발지")
    _validate_coord(goal, "도착지")
    if waypoints:
        _validate_coord(waypoints, "경유지")

    headers = {
        "x-ncp-apigw-api-key-id": CLIENT_ID,
        "x-ncp-apigw-api-key": CLIENT_SECRET,
    }
    params = {
        "start": start,
        "goal": goal,
        "option": "traavoidtoll",
        "cartype": 1,
        "lang": "ko",
    }
    if waypoints:
        params["waypoints"] = waypoints

    try:
        resp = requests.get(
            DIRECTIONS_5_URL,
            headers=headers,
            params=params,
            timeout=10,
        )
        try:
            data = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise RuntimeError("네이버 지도 API 응답이 올바른 JSON 형식이 아닙니다.")

        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP 오류 {resp.status_code}: {data.get('message', 'API 요청 실패')}")
    except requests.exceptions.Timeout:
        raise RuntimeError("네이버 지도 API 응답 시간이 초과되었습니다.")
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"네이버 지도 API 통신 오류: {e}")

    if data.get("code") != 0:
        raise RuntimeError(f"Directions API 오류: {data.get('message')} (code={data.get('code')})")

    route_list = data.get("route", {}).get("traavoidtoll", [])
    if not route_list:
        raise RuntimeError("무료도로 우선 경로 결과를 찾지 못했습니다.")

    summary = route_list[0].get("summary", {})
    duration_ms = summary.get("duration")
    distance_m = summary.get("distance")

    if (
        not isinstance(duration_ms, (int, float))
        or not isinstance(distance_m, (int, float))
        or duration_ms < 0
        or distance_m < 0
    ):
        raise RuntimeError("경로 시간 또는 거리 데이터가 올바르지 않습니다.")

    return {
        "duration_ms": duration_ms,
        "duration_sec": round(duration_ms / 1000),
        "duration_min": round(duration_ms / 60000),
        "distance_km": round(distance_m / 1000, 1),
    }


def compare_two_routes(direction: str) -> dict:
    if direction == "to_work":
        start = START_COORD
        goal = GOAL_COORD
        direction_name = "집 → 회사"
        routes_cfg = TO_WORK_ROUTES
    elif direction == "to_home":
        start = GOAL_COORD
        goal = START_COORD
        direction_name = "회사 → 집"
        routes_cfg = TO_HOME_ROUTES
    else:
        raise ValueError("올바르지 않은 이동 방향입니다.")

    route1_name = routes_cfg["경로1"]["name"]
    route2_name = routes_cfg["경로2"]["name"]

    r1 = get_free_route_info(start, goal, routes_cfg["경로1"]["waypoints"])
    r2 = get_free_route_info(start, goal, routes_cfg["경로2"]["waypoints"])

    diff_ms = abs(r1["duration_ms"] - r2["duration_ms"])
    diff_sec = round(diff_ms / 1000)
    diff_min = round(diff_ms / 60000)

    if r1["duration_ms"] <= r2["duration_ms"]:
        winner_key = "경로1"
        winner_name = route1_name
        loser_name = route2_name
    else:
        winner_key = "경로2"
        winner_name = route2_name
        loser_name = route1_name

    if diff_ms < 30_000:
        summary_text = (
            f"{direction_name}: 두 경로 소요시간 거의 동일 "
            f"({winner_name} 추천) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )
    elif diff_min == 0:
        summary_text = (
            f"{direction_name}: {winner_name} 추천 "
            f"(약 {diff_sec}초 빠름) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )
    else:
        summary_text = (
            f"{direction_name}: {winner_name} 추천 "
            f"(약 {diff_min}분 빠름) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )

    return {
        "direction": direction,
        "direction_name": direction_name,
        "winner_key": winner_key,
        "winner_name": winner_name,
        "loser_name": loser_name,
        "diff_sec": diff_sec,
        "diff_min": diff_min,
        "route1": {"name": route1_name, **r1},
        "route2": {"name": r2_name, **r2},
        "message": summary_text,
    }


@app.route("/", methods=["GET"])
def health_check():
    now = datetime.now(KST)
    shift = get_today_shift(now)
    should_run, direction, schedule_message = determine_schedule(now)
    today_str = now.strftime("%Y-%m-%d")
    already_notified = (
        (today_str, direction) in NOTIFIED_SLOTS if direction else False
    )

    return jsonify({
        "status": "ok",
        "today": today_str,
        "time": now.strftime("%H:%M:%S"),
        "shift": shift,
        "should_run": should_run,
        "direction": direction,
        "already_notified": already_notified,
        "schedule": schedule_message,
        "endpoint": "/commute-check",
    }), 200


@app.route("/commute-check", methods=["GET"])
def commute_check():
    try:
        now = datetime.now(KST)
        today_str = now.strftime("%Y-%m-%d")

        if request.args.get("reset") == "1":
            NOTIFIED_SLOTS.clear()

        shift = get_today_shift(now)
        should_run, direction, schedule_message = determine_schedule(now)

        if not should_run or direction is None:
            return jsonify({
                "status": "inactive",
                "should_notify": False,
                "today": today_str,
                "time": now.strftime("%H:%M:%S"),
                "shift": shift,
                "schedule": schedule_message,
                "message": "현재는 경로 조회 시간이 아닙니다.",
            }), 200

        slot_key = (today_str, direction)
        if slot_key in NOTIFIED_SLOTS:
            return jsonify({
                "status": "already_notified",
                "should_notify": False,
                "today": today_str,
                "time": now.strftime("%H:%M:%S"),
                "shift": shift,
                "direction": direction,
                "schedule": schedule_message,
                "message": "이번 출퇴근 시간대에 이미 알림을 발송했습니다.",
            }), 200

        result = compare_two_routes(direction)
        NOTIFIED_SLOTS.add(slot_key)

        return jsonify({
            "status": "success",
            "should_notify": True,
            "today": today_str,
            "time": now.strftime("%H:%M:%S"),
            "shift": shift,
            "schedule": schedule_message,
            **result,
        }), 200

    except Exception as e:
        app.logger.exception("출퇴근 경로 조회 실패")
        return jsonify({
            "status": "error",
            "should_notify": True,
            "error": str(e),
            "message": f"경로 조회 실패: {e}",
        }), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)from datetime import date, datetime, time
import os
from typing import Optional
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request
import requests

app = Flask(__name__)

KST = ZoneInfo("Asia/Seoul")
DIRECTIONS_5_URL = "https://maps.apigw.ntruss.com/map-direction/v1/driving"

CLIENT_ID = os.getenv("NCP_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("NCP_CLIENT_SECRET", "").strip()

START_COORD = "127.1397164185082,37.82496528070898"
GOAL_COORD = "127.20777894589482,37.64904428609501"

# 출근(집 -> 회사) 경로: 체감과 차이가 날 때 출근길 본선 도로 위 경유지로 조정
TO_WORK_ROUTES = {
    "경로1": {
        "name": "의정부",
        "waypoints": "127.15292076974352,37.672075003905064",
    },
    "경로2": {
        "name": "내촌",
        "waypoints": "127.15839515433882,37.67187406874354",
    },
}

# 퇴근(회사 -> 집) 경로: 현재 퇴근길은 체감과 비슷하므로 기존 좌표 유지
TO_HOME_ROUTES = {
    "경로1": {
        "name": "의정부",
        "waypoints": "127.15292076974352,37.672075003905064",
    },
    "경로2": {
        "name": "내촌",
        "waypoints": "127.15839515433882,37.67187406874354",
    },
}

SHIFT_CYCLE = ["주간", "야간", "비번", "휴무"]

RAW_ANCHOR_DATE = os.getenv("SHIFT_ANCHOR_DATE", "2026-12-07").strip()
RAW_ANCHOR_SHIFT = os.getenv("SHIFT_ANCHOR_SHIFT", "야간").strip()

try:
    SHIFT_ANCHOR_DATE = date.fromisoformat(RAW_ANCHOR_DATE)
except ValueError:
    SHIFT_ANCHOR_DATE = date(2026, 12, 7)

SHIFT_ANCHOR_SHIFT = (
    RAW_ANCHOR_SHIFT if RAW_ANCHOR_SHIFT in SHIFT_CYCLE else "야간"
)

# 이미 알림을 발송한 (날짜, 방향) 키 저장 (인스턴스 재시작 시 초기화됨)
NOTIFIED_SLOTS: set[tuple[str, str]] = set()


def get_today_shift(now: Optional[datetime] = None) -> str:
    if now is None:
        now = datetime.now(KST)
    days_passed = (now.date() - SHIFT_ANCHOR_DATE).days
    anchor_index = SHIFT_CYCLE.index(SHIFT_ANCHOR_SHIFT)
    today_index = (anchor_index + days_passed) % len(SHIFT_CYCLE)
    return SHIFT_CYCLE[today_index]


def determine_schedule(now: Optional[datetime] = None) -> tuple[bool, Optional[str], str]:
    if now is None:
        now = datetime.now(KST)

    current_time = now.time()
    shift = get_today_shift(now)

    if shift == "주간":
        if time(7, 40) <= current_time < time(8, 10):
            return True, "to_work", "주간 출근 시간"
        if time(18, 30) <= current_time < time(19, 0):
            return True, "to_home", "주간 퇴근 시간"
    elif shift == "야간":
        if time(16, 40) <= current_time < time(17, 20):
            return True, "to_work", "야간 출근 시간"
    elif shift == "비번":
        if time(9, 0) <= current_time < time(9, 20):
            return True, "to_home", "비번 퇴근 시간"

    return False, None, f"{shift} 근무일 - 출퇴근 시간 외"


def _validate_coord(coord: str, label: str) -> None:
    if not coord or "," not in coord or "000000" in coord:
        raise ValueError(f"{label} 좌표('{coord}')가 실제 값으로 설정되지 않았습니다.")


def get_free_route_info(
    start: str,
    goal: str,
    waypoints: Optional[str] = None,
) -> dict:
    if not CLIENT_ID or not CLIENT_SECRET:
        raise ValueError("NCP_CLIENT_ID 또는 NCP_CLIENT_SECRET 환경변수가 비어 있습니다.")

    _validate_coord(start, "출발지")
    _validate_coord(goal, "도착지")
    if waypoints:
        _validate_coord(waypoints, "경유지")

    headers = {
        "x-ncp-apigw-api-key-id": CLIENT_ID,
        "x-ncp-apigw-api-key": CLIENT_SECRET,
    }
    params = {
        "start": start,
        "goal": goal,
        "option": "traavoidtoll",
        "cartype": 1,
        "lang": "ko",
    }
    if waypoints:
        params["waypoints"] = waypoints

    try:
        resp = requests.get(
            DIRECTIONS_5_URL,
            headers=headers,
            params=params,
            timeout=10,
        )
        try:
            data = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise RuntimeError("네이버 지도 API 응답이 올바른 JSON 형식이 아닙니다.")

        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP 오류 {resp.status_code}: {data.get('message', 'API 요청 실패')}")
    except requests.exceptions.Timeout:
        raise RuntimeError("네이버 지도 API 응답 시간이 초과되었습니다.")
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"네이버 지도 API 통신 오류: {e}")

    if data.get("code") != 0:
        raise RuntimeError(f"Directions API 오류: {data.get('message')} (code={data.get('code')})")

    route_list = data.get("route", {}).get("traavoidtoll", [])
    if not route_list:
        raise RuntimeError("무료도로 우선 경로 결과를 찾지 못했습니다.")

    summary = route_list[0].get("summary", {})
    duration_ms = summary.get("duration")
    distance_m = summary.get("distance")

    if (
        not isinstance(duration_ms, (int, float))
        or not isinstance(distance_m, (int, float))
        or duration_ms < 0
        or distance_m < 0
    ):
        raise RuntimeError("경로 시간 또는 거리 데이터가 올바르지 않습니다.")

    return {
        "duration_ms": duration_ms,
        "duration_sec": round(duration_ms / 1000),
        "duration_min": round(duration_ms / 60000),
        "distance_km": round(distance_m / 1000, 1),
    }


def compare_two_routes(direction: str) -> dict:
    if direction == "to_work":
        start = START_COORD
        goal = GOAL_COORD
        direction_name = "집 → 회사"
        routes_cfg = TO_WORK_ROUTES
    elif direction == "to_home":
        start = GOAL_COORD
        goal = START_COORD
        direction_name = "회사 → 집"
        routes_cfg = TO_HOME_ROUTES
    else:
        raise ValueError("올바르지 않은 이동 방향입니다.")

    route1_name = routes_cfg["경로1"]["name"]
    route2_name = routes_cfg["경로2"]["name"]

    r1 = get_free_route_info(start, goal, routes_cfg["경로1"]["waypoints"])
    r2 = get_free_route_info(start, goal, routes_cfg["경로2"]["waypoints"])

    diff_ms = abs(r1["duration_ms"] - r2["duration_ms"])
    diff_sec = round(diff_ms / 1000)
    diff_min = round(diff_ms / 60000)

    if r1["duration_ms"] <= r2["duration_ms"]:
        winner_key = "경로1"
        winner_name = route1_name
        loser_name = route2_name
    else:
        winner_key = "경로2"
        winner_name = route2_name
        loser_name = route1_name

    if diff_ms < 30_000:
        summary_text = (
            f"{direction_name}: 두 경로 소요시간 거의 동일 "
            f"({winner_name} 추천) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )
    elif diff_min == 0:
        summary_text = (
            f"{direction_name}: {winner_name} 추천 "
            f"(약 {diff_sec}초 빠름) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )
    else:
        summary_text = (
            f"{direction_name}: {winner_name} 추천 "
            f"(약 {diff_min}분 빠름) / "
            f"{route1_name} {r1['duration_min']}분, "
            f"{route2_name} {r2['duration_min']}분"
        )

    return {
        "direction": direction,
        "direction_name": direction_name,
        "winner_key": winner_key,
        "winner_name": winner_name,
        "loser_name": loser_name,
        "diff_sec": diff_sec,
        "diff_min": diff_min,
        "route1": {"name": route1_name, **r1},
        "route2": {"name": r2_name, **r2},
        "message": summary_text,
    }


@app.route("/", methods=["GET"])
def health_check():
    now = datetime.now(KST)
    shift = get_today_shift(now)
    should_run, direction, schedule_message = determine_schedule(now)
    today_str = now.strftime("%Y-%m-%d")
    already_notified = (
        (today_str, direction) in NOTIFIED_SLOTS if direction else False
    )

    return jsonify({
        "status": "ok",
        "today": today_str,
        "time": now.strftime("%H:%M:%S"),
        "shift": shift,
        "should_run": should_run,
        "direction": direction,
        "already_notified": already_notified,
        "schedule": schedule_message,
        "endpoint": "/commute-check",
    }), 200


@app.route("/commute-check", methods=["GET"])
def commute_check():
    try:
        now = datetime.now(KST)
        today_str = now.strftime("%Y-%m-%d")

        if request.args.get("reset") == "1":
            NOTIFIED_SLOTS.clear()

        shift = get_today_shift(now)
        should_run, direction, schedule_message = determine_schedule(now)

        if not should_run or direction is None:
            return jsonify({
                "status": "inactive",
                "should_notify": False,
                "today": today_str,
                "time": now.strftime("%H:%M:%S"),
                "shift": shift,
                "schedule": schedule_message,
                "message": "현재는 경로 조회 시간이 아닙니다.",
            }), 200

        slot_key = (today_str, direction)
        if slot_key in NOTIFIED_SLOTS:
            return jsonify({
                "status": "already_notified",
                "should_notify": False,
                "today": today_str,
                "time": now.strftime("%H:%M:%S"),
                "shift": shift,
                "direction": direction,
                "schedule": schedule_message,
                "message": "이번 출퇴근 시간대에 이미 알림을 발송했습니다.",
            }), 200

        result = compare_two_routes(direction)
        NOTIFIED_SLOTS.add(slot_key)

        return jsonify({
            "status": "success",
            "should_notify": True,
            "today": today_str,
            "time": now.strftime("%H:%M:%S"),
            "shift": shift,
            "schedule": schedule_message,
            **result,
        }), 200

    except Exception as e:
        app.logger.exception("출퇴근 경로 조회 실패")
        return jsonify({
            "status": "error",
            "should_notify": True,
            "error": str(e),
            "message": f"경로 조회 실패: {e}",
        }), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
