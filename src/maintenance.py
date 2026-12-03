"""Tello EDUを指定した1方向に移動させ、挙動を確認する。"""

import argparse
import sys
import time

from tello_basic_flight import require_flight_confirmation
from tello_controller import DEFAULT_BATTERY_FLOOR, DEFAULT_DRONE_IP, TelloLink, read_battery


# 離陸の応答を受けてから移動指令を送るまでの待機時間
HOVER_SECONDS = 2
# 前後左右の距離指定に共通するSDKの最短距離
MOVE_DISTANCE_CM = 100
FLIGHT_TIMEOUT_SECONDS = 10.0


def check_flight(link: TelloLink, direction: str) -> None:
    link.command("command")
    battery = read_battery(link)
    print(f"Battery: {battery}%", flush=True)
    if not DEFAULT_BATTERY_FLOOR <= battery <= 100:
        raise RuntimeError(f"Battery is outside the allowed range ({DEFAULT_BATTERY_FLOOR}-100%).")

    print("Taking off...", flush=True)
    try:
        link.command("takeoff", timeout=FLIGHT_TIMEOUT_SECONDS)
        print(f"Takeoff acknowledged. Observe hover for {HOVER_SECONDS} seconds.", flush=True)
        time.sleep(HOVER_SECONDS)

        move_command = f"{direction} {MOVE_DISTANCE_CM}"
        print(f"Sending: {move_command}", flush=True)
        response = link.command(move_command, timeout=FLIGHT_TIMEOUT_SECONDS)
        print(f"Response to {move_command}: {response}", flush=True)

        print("Landing...", flush=True)
        link.command("land", timeout=FLIGHT_TIMEOUT_SECONDS)
    except (OSError, RuntimeError, KeyboardInterrupt):
        # 離陸の応答がなくても機体が浮いている可能性があるため、着陸を試みる。
        print("Flight interrupted. Attempting to land. Verify touchdown visually.", file=sys.stderr, flush=True)
        try:
            link.command("land", timeout=FLIGHT_TIMEOUT_SECONDS)
        except (OSError, RuntimeError) as exc:
            print(f"Landing response unavailable: {exc}", file=sys.stderr, flush=True)
        raise

    print("Landing acknowledged. Verify touchdown visually.", flush=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Take off, hover for {HOVER_SECONDS} seconds, move {MOVE_DISTANCE_CM} cm in one direction, and land."
    )
    parser.add_argument(
        "direction",
        choices=("forward", "back", "left", "right"),
        help="Move once in this direction relative to the drone.",
    )
    parser.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    parser.add_argument("--confirm-flight", action="store_true", help="Allow this check to fly the drone")
    args = parser.parse_args(argv)
    require_flight_confirmation(args.confirm_flight)

    try:
        link = TelloLink(DEFAULT_DRONE_IP, args.local_ip)
        try:
            check_flight(link, args.direction)
        finally:
            link.close()
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError) as exc:
        print(f"Flight check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
