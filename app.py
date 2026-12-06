import os
from typing import Optional
from flask import Flask, jsonify
import requests

app = Flask(__name__)

DIRECTIONS_5_URL = "https://naveropenapi.apigw.ntruss.com/map-direction/v1/driving"

# Render의 Environment Variables(환경변수)에서 값을 읽어옵니다.
CLIENT_ID = os.getenv("NCP_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("NCP_CLIENT_SECRET", "")

# 여기에 메모해 둔 "경도,위도" 좌표를 입력하세요. (예: "127.012345,37.123456")
START_COORD = "127.1397164185082,37.82496528070898"   # 집 (출발지)
GOAL_COORD = "127.20777894589482,37.64904428609501"    # 회사 (도착지)

ROUTES = {
    "경로1": {
        "name": "1번 무료경로",
        "waypoints": "127.10229470456282,37.719800404434686",  # 경로1 중간 지점
    },
    "경로2": {
        "name": "2번 무료경로",
        "waypoints": "127.22771860512519,37.7742729869445",  # 경로2 중간 지점
    },
}


def get_free_route_info(start: str, goal: str, waypoints: Optional[str] = None) -> dict:
    if not CLIENT_ID or not CLIENT_SECRET:
        raise ValueError("NCP_CLIENT_ID 또는 NCP_CLIENT_SECRET 환경변수가 비어 있습니다.")

    headers = {
        "x-ncp-apigw-api-key-id": CLIENT_ID,
        "x-ncp-apigw-api-key": CLIENT_SECRET,
    }
    params = {
        "start": start,
        "goal": goal,
        "option": "traavoidtoll",
    }
    if waypoints:
        params["waypoints"] = waypoints

    resp = requests.get(DIRECTIONS_5_URL, headers=headers, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()

    if data.get("code") != 0:
        raise RuntimeError(f"Directions API 오류: {data.get('message')} (code={data.get('code')})")

    route_list = data.get("route", {}).get("traavoidtoll", [])
    if not route_list:
        raise RuntimeError("traavoidtoll 경로 결과를 찾지 못했습니다.")

    summary = route_list[0]["summary"]
    duration_sec = round(summary["duration"] / 1000)
    distance_km = round(summary["distance"] / 1000, 1)

    return {
        "duration_sec": duration_sec,
        "duration_min": round(duration_sec / 60),
        "distance_km": distance_km,
    }


def compare_two_routes() -> dict:
    r1 = get_free_route_info(START_COORD, GOAL_COORD, ROUTES["경로1"]["waypoints"])
    r2 = get_free_route_info(START_COORD, GOAL_COORD, ROUTES["경로2"]["waypoints"])

    diff_sec = abs(r1["duration_sec"] - r2["duration_sec"])
    diff_min = round(diff_sec / 60)

    if r1["duration_sec"] <= r2["duration_sec"]:
        winner_key = "경로1"
        winner_name = ROUTES["경로1"]["name"]
        loser_name = ROUTES["경로2"]["name"]
    else:
        winner_key = "경로2"
        winner_name = ROUTES["경로2"]["name"]
        loser_name = ROUTES["경로1"]["name"]

    if diff_min == 0:
        summary_text = (
            f"무료도로 거의 동일: {ROUTES['경로1']['name']} {r1['duration_min']}분 vs "
            f"{ROUTES['경로2']['name']} {r2['duration_min']}분 ({winner_name} 추천)"
        )
    else:
        summary_text = (
            f"{winner_name} 추천 ({diff_min}분 빠름): "
            f"{ROUTES['경로1']['name']} {r1['duration_min']}분 / "
            f"{ROUTES['경로2']['name']} {r2['duration_min']}분"
        )

    return {
        "winner_key": winner_key,
        "winner_name": winner_name,
        "loser_name": loser_name,
        "diff_min": diff_min,
        "route1": r1,
        "route2": r2,
        "message": summary_text,
    }


@app.route("/commute-check", methods=["GET"])
def commute_check():
    try:
        result = compare_two_routes()
        return jsonify(result), 200
    except Exception as e:
        return jsonify({"error": str(e), "message": f"경로 조회 실패: {e}"}), 500


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
