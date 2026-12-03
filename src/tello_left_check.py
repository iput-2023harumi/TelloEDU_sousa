"""Tello EDUを離陸させ、SDKの左移動指令を1回だけ試す。"""

from __future__ import annotations

import argparse
import sys
import time

from tello_basic_flight import require_flight_confirmation
from tello_controller import DEFAULT_BATTERY_FLOOR, DEFAULT_DRONE_IP, TelloLink, read_battery


# 自律飛行の試行と同じ待機時間。横移動後も着陸前に挙動を確認する。
HOVER_SECONDS = 1.0
FLIGHT_TIMEOUT_SECONDS = 10.0


def send_and_report(link: TelloLink, command: str) -> None:
    print(f"Sending: {command}", flush=True)
    started = time.monotonic()
    response = link.command(command, timeout=FLIGHT_TIMEOUT_SECONDS)
    print(f"Response to {command}: {response} ({time.monotonic() - started:.2f} s)", flush=True)


def run_check(link: TelloLink) -> None:
    send_and_report(link, "command")
    battery = read_battery(link)
    print(f"Battery: {battery}%", flush=True)
    if not DEFAULT_BATTERY_FLOOR <= battery <= 100:
        raise RuntimeError(f"Battery is outside the allowed range ({DEFAULT_BATTERY_FLOOR}-100%).")

    try:
        send_and_report(link, "takeoff")
        print(f"Hovering before left movement ({HOVER_SECONDS:g} s)", flush=True)
        time.sleep(HOVER_SECONDS)
        send_and_report(link, "left 20")
        print(f"Observing after left movement ({HOVER_SECONDS:g} s)", flush=True)
        time.sleep(HOVER_SECONDS)
        send_and_report(link, "land")
    except (OSError, RuntimeError, KeyboardInterrupt):
        # 応答待ちで中断した場合、遅れて届いた応答を着陸確認として扱わない。
        print("Flight interrupted. Attempting to land. Verify touchdown visually.", file=sys.stderr, flush=True)
        try:
            link.command("land", timeout=FLIGHT_TIMEOUT_SECONDS)
        except (OSError, RuntimeError) as exc:
            print(f"Landing response unavailable: {exc}", file=sys.stderr, flush=True)
        raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Take off, hover, issue left 20 once, and land.")
    parser.add_argument("--local-ip", help="PC IP address on the Tello Wi-Fi adapter")
    parser.add_argument("--confirm-flight", action="store_true", help="Allow this check to fly the drone")
    options = parser.parse_args(argv)
    require_flight_confirmation(options.confirm_flight)

    try:
        link = TelloLink(DEFAULT_DRONE_IP, options.local_ip)
        try:
            run_check(link)
        finally:
            link.close()
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError) as exc:
        print(f"Check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
