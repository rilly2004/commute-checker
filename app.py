import os
from typing import Optional

from flask import Flask, jsonify
import requests

app = Flask(__name__)

DIRECTIONS_5_URL = (
    "https://naveropenapi.apigw.ntruss.com/map-direction/v1/driving"
)

# Render 환경변수(Environment Variables)에서 API 인증정보 불러오기
CLIENT_ID = os.getenv("NCP_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("NCP_CLIENT_SECRET", "").strip()

# 출발지와 도착지 좌표 ("경도,위도") - 실제 좌표로 교체 필수
START_COORD = "127.1397164185082,37.82496528070898"
GOAL_COORD = "127.20777894589482,37.64904428609501"

# 비교할 두 경로 ("의정부" vs "내촌") - 각 경로 경유지("경도,위도")를 실제 값으로 교체
ROUTES = {
    "경로1": {
        "name": "의정부",
        "waypoints": "127.15292076974352,37.672075003905064",
    },
    "경로2": {
        "name": "내촌",
        "waypoints": "127.15839515433882,37.67187406874354",
    },
}


def _validate_coord(coord: str, label: str) -> None:
    if not coord or "," not in coord or "000000" in coord:
        raise ValueError(
            f"{label} 좌표('{coord}')가 아직 실제 값으로 설정되지 않았습니다."
        )


def get_free_route_info(
    start: str,
    goal: str,
    waypoints: Optional[str] = None,
) -> dict:
    if not CLIENT_ID or not CLIENT_SECRET:
        raise ValueError(
            "NCP_CLIENT_ID 또는 NCP_CLIENT_SECRET 환경변수가 비어 있습니다."
        )

    _validate_coord(start, "출발지(START_COORD)")
    _validate_coord(goal, "도착지(GOAL_COORD)")
    if waypoints:
        _validate_coord(waypoints, "경유지(waypoints)")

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
            raise RuntimeError(
                "네이버 지도 API 응답이 올바른 JSON 형식이 아닙니다."
            )

        if resp.status_code >= 400:
            raise RuntimeError(
                f"HTTP 오류 {resp.status_code}: "
                f"{data.get('message', 'API 요청 실패')}"
            )

    except requests.exceptions.Timeout:
        raise RuntimeError("네이버 지도 API 응답 시간이 초과되었습니다.")
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"네이버 지도 API 통신 오류: {e}")

    if data.get("code") != 0:
        raise RuntimeError(
            f"Directions API 오류: {data.get('message')} "
            f"(code={data.get('code')})"
        )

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


def compare_two_routes() -> dict:
    route1_name = ROUTES["경로1"]["name"]  # 의정부
    route2_name = ROUTES["경로2"]["name"]  # 내촌

    r1 = get_free_route_info(
        START_COORD,
        GOAL_COORD,
        ROUTES["경로1"]["waypoints"],
    )
    r2 = get_free_route_info(
        START_COORD,
        GOAL_COORD,
        ROUTES["경로2"]["waypoints"],
    )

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

    if diff_sec < 30:
        summary_text = (
            f"의정부·내촌 소요시간 거의 동일 ({winner_name} 추천): "
            f"{route1_name} {r1['duration_min']}분 / {route2_name} {r2['duration_min']}분"
        )
    elif diff_min == 0:
        summary_text = (
            f"{winner_name} 추천 (약 {diff_sec}초 빠름): "
            f"{route1_name} {r1['duration_min']}분 / {route2_name} {r2['duration_min']}분"
        )
    else:
        summary_text = (
            f"{winner_name} 추천 (약 {diff_min}분 빠름): "
            f"{route1_name} {r1['duration_min']}분 / {route2_name} {r2['duration_min']}분"
        )

    return {
        "winner_key": winner_key,
        "winner_name": winner_name,
        "loser_name": loser_name,
        "diff_sec": diff_sec,
        "diff_min": diff_min,
        "route1": {"name": route1_name, **r1},
        "route2": {"name": route2_name, **r2},
        "message": summary_text,
    }


@app.route("/", methods=["GET"])
def health_check():
    return jsonify({"status": "ok", "endpoint": "/commute-check"}), 200


@app.route("/commute-check", methods=["GET"])
def commute_check():
    try:
        result = compare_two_routes()
        return jsonify(result), 200
    except Exception as e:
        app.logger.exception("출퇴근 경로 조회 실패")
        return jsonify({
            "error": str(e),
            "message": f"경로 조회 실패: {e}",
        }), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
