"""RoboMaster SDKと状態受信を接続する"""

from __future__ import annotations

import socket
import threading
import time
from datetime import datetime

from tello_status import MAX_PACKET_BYTES


def host_time():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class SdkStatusSession:
    def __init__(self, store, logger, local_ip=None):
        self.store = store
        self.logger = logger
        self.local_ip = local_ip
        self.generation = None
        self.drone = None

    def connect(self):
        from robomaster import client, config, conn, protocol, robot

        config.LOCAL_IP_STR = self.local_ip
        local_ip = self.local_ip or conn.get_local_ip()
        config.te_conf.default_sdk_addr = (local_ip, 8890)
        config.te_conf.video_stream_addr = (local_ip, 11111)
        self.generation = self.store.start()
        generation = self.generation
        sdk_client = client.TextClient(config.te_conf)
        connection = sdk_client._conn
        original_create = connection.create

        def create():
            original_create()
            connection._sock.settimeout(0.2)

        def receive():
            while sdk_client._running:
                try:
                    data, _ = connection._sock.recvfrom(MAX_PACKET_BYTES + 1)
                except socket.timeout:
                    continue
                timestamp = time.monotonic()
                iso = host_time()
                # コマンド応答と状態データは同じソケットで受信する
                response = data.strip().lower()
                if response in (b"ok", b"error") or response.startswith(b"error "):
                    message, _ = protocol.decode_msg(bytearray(data), "text")
                    message.unpack_protocol()
                    return message
                if sdk_client._has_cmd_wait_ack and b":" not in data and data:
                    message, _ = protocol.decode_msg(bytearray(data), "text")
                    message.unpack_protocol()
                    return message
                values = self.store.receive(data, generation, timestamp)
                if values is None:
                    return None
                self.logger.status(iso, timestamp, values)
                message, _ = protocol.decode_msg(bytearray(data), "text")
                message.unpack_protocol()
                return message
            return None

        connection.create = create
        connection.recv = receive
        self.drone = robot.Drone(cli=sdk_client)
        try:
            if not self.drone.initialize():
                raise RuntimeError("Drone SDK initialization failed")
            stream_connection = self.drone.camera._liveview._video_stream_conn
            def connect_stream(addr, ip_proto="tcp"):
                if ip_proto != "udp":
                    raise RuntimeError(f"Unsupported video protocol: {ip_proto}")
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.settimeout(0.2)
                    sock.bind(addr)
                except Exception:
                    sock.close()
                    raise
                stream_connection._sock = sock
                stream_connection._sock_recv = threading.Thread(target=stream_connection._recv_task)
                stream_connection._sock_recv.start()
                return True

            stream_connection.connect = connect_stream
            return self.drone
        except Exception as exc:
            self.close()
            self.store.stop(str(exc))
            raise

    def close(self):
        drone = self.drone
        self.drone = None
        if drone is None:
            return
        self.store.stop(self.store.snapshot().error)
        if drone.client._thread.is_alive():
            drone.client.stop()
        else:
            drone.client._conn.close()
        if "TelloSubscriber" in drone._modules:
            drone.dds.stop()
