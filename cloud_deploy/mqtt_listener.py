# -*- coding: utf-8 -*-
"""
=============================================================================
mqtt_listener.py  —  监听端 / 接收服务器 (你这一侧)
=============================================================================
职责(与你的需求一一对应):
    1. 用 Python + MQTT 客户端(paho-mqtt)【订阅 broker】, 主题通配符:
           factory/robots/+/collection/#
       即监听所有机器人发来的 start / episode / end 消息。
    2. 收到消息后【自动完成】:
         · 打时间戳 —— 开始/结束时间 = 服务器【接收到命令的时刻】(不是采集端时间)
         · 算频率   —— 每个回合的 Hz = (帧数-1)/持续秒数, 由收到数据反算
         · 生成 JSON 摘要 —— 只存低带宽统计, 不收图像/原始关节流
    3. 同时起一个 HTTP 服务, 把统计快照通过 /api/stats 提供给网页实时轮询。

两种运行方式:
    A) 没有账号时, 本地一键演示(会启动一个本地 MQTT broker 模拟真实集群):
           python mqtt_listener.py --sim
       然后浏览器打开 http://localhost:8090/ 即可看到多机器实时数据。
       (此时也可在另一个终端另跑 python mqtt_simulator.py 继续喂数据)

    B) 拿到服务器账号后, 对接真实 broker(只需改地址, 逻辑不变):
           python mqtt_listener.py --broker tcp://your-broker:1883 --user xxx --pw yyy

说明: topic 结构、消息 JSON 字段的"契约"全部定义在 mqtt_common.py,
将来真实采集端只要按同样的 topic + 字段发消息, 本监听端无需改动。
=============================================================================
"""

import argparse
import json
import threading
import atexit
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt

import mqtt_common as mc

HERE = Path(__file__).parent
DASHBOARD = HERE / "dashboard.html"
HTTP_PORT = 8090
LOCAL_BROKER = "127.0.0.1:1883"


# ─────────────────────────────────────────────────────────────────────────
# 本地 MQTT broker (仅在 --sim 时使用, 模拟真实集群; 拿到账号后不需要它)
# ─────────────────────────────────────────────────────────────────────────
def _start_local_broker():
    """在后台线程启动一个纯 Python 的本地 MQTT broker(amqtt)。"""
    import asyncio
    from amqtt.broker import Broker

    cfg = {
        "listeners": {"default": {"type": "tcp", "bind": LOCAL_BROKER}},
        "plugins": [
            {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}},
            {"amqtt.plugins.sys.broker.BrokerSysPlugin": {"sys_interval": 20}},
        ],
    }

    async def _run():
        b = Broker(cfg)
        try:
            await b.start()
        except Exception as e:
            print(f"\n  [本地Broker] 启动失败: {e}")
            print("  [本地Broker] 端口 1883 可能已被其他 broker 占用。")
            print("  [提示] 若服务器已有真实 broker, 请用真实模式启动: --broker tcp://127.0.0.1:1883")
            return
        await asyncio.Event().wait()   # 永久运行

    def _thread():
        try:
            asyncio.run(_run())
        except Exception as e:
            print(f"\n  [本地Broker] 后台线程异常: {e}")

    t = threading.Thread(target=_thread, daemon=True)
    t.start()
    time.sleep(1.5)   # 给 broker 一点时间起来
    print(f"  [本地Broker] 尝试启动: {LOCAL_BROKER}")


# ─────────────────────────────────────────────────────────────────────────
# MQTT 监听客户端
# ─────────────────────────────────────────────────────────────────────────
def make_mqtt_client():
    return mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"  [MQTT] 已连接 broker, 状态: {reason_code}")
    # 订阅所有机器人的采集消息
    client.subscribe(mc.TOPIC_WILDCARD, qos=1)
    print(f"  [MQTT] 已订阅: {mc.TOPIC_WILDCARD}")


def on_connect_fail(client, userdata, reason_code):
    # broker 不可达时仅告警, 不影响 HTTP 看板; loop 会在后台自动重试
    print(f"  [MQTT] 连接 broker 失败: {reason_code} (看板照常启动, 后台自动重连)")


def on_message(client, userdata, msg):
    """收到任意消息 → 解析 topic → 交给 mqtt_common.apply_event 处理。"""
    parsed = mc.parse_topic(msg.topic)
    if not parsed:
        return
    dev, event = parsed
    try:
        ev = json.loads(msg.payload)
    except Exception:
        return
    mc.apply_event(ev, device_id=dev, event=event)


def connect_listener(broker_url, username=None, password=None):
    host = broker_url.split("://")[-1].split(":")[0]
    port = int(broker_url.split("://")[-1].split(":")[-1]) if ":" in broker_url.split("://")[-1] else 1883
    client = make_mqtt_client()
    if username:
        client.username_pw_set(username, password)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_message = on_message
    # 后台异步连接 + 自动重连: broker 不可达时不影响 HTTP 看板启动,
    # 主线程不会被 connect 阻塞, 看板始终可用; 连上后 on_connect 自动订阅。
    try:
        client.connect_async(host, port, keepalive=60)
    except Exception as e:
        print(f"  [MQTT] connect_async 异常: {e}")
    client.loop_start()
    print(f"  [MQTT] 正在后台连接 broker {host}:{port} (断线自动重连)")
    return client


# ─────────────────────────────────────────────────────────────────────────
# HTTP: 仪表板 + 统计接口
# ─────────────────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str = "application/octet-stream", code=200):
        """发送静态文件(支持大文件分块读取)。"""
        if not path.exists():
            self._send_json({"error": "not found"}, 404)
            return
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as e:
            # 客户端断开等异常静默忽略
            print(f"[HTTP] 发送文件异常 {path}: {e}")

    def do_GET(self):
        if self.path.startswith("/api/stats"):
            self._send_json(mc.build_stats())
        elif self.path.startswith("/api/episodes"):
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            start = (qs.get("start") or [""])[0]
            end = (qs.get("end") or [""])[0]
            ctype = (qs.get("type") or [""])[0] or None
            self._send_json(mc.get_episodes(start, end, ctype))
        elif self.path in ("/", "/dashboard.html"):
            if DASHBOARD.exists():
                body = DASHBOARD.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send_json({"error": "dashboard.html not found"}, 404)
        elif self.path.startswith("/api/joints/"):
            from urllib.parse import unquote
            parts = [p for p in self.path.split("/") if p]
            if len(parts) >= 4 and parts[0] == "api" and parts[1] == "joints":
                cid = unquote(parts[2])
                eid = unquote(parts[3])
                data = mc.get_episode_joints(cid, eid)
                if data is None:
                    self._send_json({"error": "not found"}, 404)
                else:
                    self._send_json(data)
            else:
                self._send_json({"error": "invalid path"}, 400)
        elif self.path.startswith("/api/reset"):
            mc.reset_state()
            self._send_json({"ok": True})
        elif self.path.startswith("/api/video/"):
            from urllib.parse import unquote
            parts = [p for p in self.path.split("/") if p]
            if len(parts) >= 5 and parts[0] == "api" and parts[1] == "video":
                cid = unquote(parts[2])
                eid = unquote(parts[3])
                side = unquote(parts[4])
                from import_offline import get_video_path
                video_path = get_video_path(cid, eid, side)
                if video_path:
                    self._send_file(video_path, content_type="video/mp4")
                else:
                    self._send_json({"error": "video not found"}, 404)
            else:
                self._send_json({"error": "invalid path"}, 400)
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        # 统一读取 body
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._send_json({"ok": False, "error": "bad body"}, 400)
            return

        if self.path.rstrip("/") in ("/api/import/offline", "/api/import/offline/"):
            from import_offline import import_offline_package
            base_path = body.get("base_path")
            if not base_path:
                self._send_json({"ok": False, "error": "missing base_path"}, 400)
                return
            res = import_offline_package(
                base_path=base_path,
                device_id=body.get("device_id", "robot_import"),
                collector=body.get("collector", "unknown"),
                collection_type=body.get("collection_type", "unknown"),
                device_name=body.get("device_name", "Imported Device"),
                collection_id=body.get("collection_id") or None,
                episode_id=body.get("episode_id") or None,
            )
            code = 200 if res.get("ok") else 400
            self._send_json(res, code)
            return

        if self.path.rstrip("/") in ("/api/episode/meta", "/api/episode/meta/"):
            cid = body.get("collection_id")
            eid = body.get("episode_id")
            if not cid or not eid:
                self._send_json({"ok": False, "error": "missing collection_id/episode_id"}, 400)
                return
            label = body.get("label")
            note = body.get("note")
            if label is None and note is None:
                self._send_json({"ok": False, "error": "nothing to update"}, 400)
                return
            # 仅接受合法标签值
            if label is not None and label not in ("", "pass", "fail"):
                self._send_json({"ok": False, "error": "invalid label"}, 400)
                return
            res = mc.set_episode_meta(cid, eid, label=label, note=note)
            if not res.get("ok"):
                self._send_json(res, 404)
                return
            self._send_json({"ok": True})
        else:
            self._send_json({"error": "not found"}, 404)


# ─────────────────────────────────────────────────────────────────────────
# --sim 一键演示: 内置采集端模拟器, 自动往本地 broker 发数据
# ─────────────────────────────────────────────────────────────────────────
def _auto_collector():
    from mqtt_simulator import build_collection_plans, publish_collection
    pub = make_mqtt_client()
    pub.connect(LOCAL_BROKER.split(":")[0], int(LOCAL_BROKER.split(":")[1]), 60)
    pub.loop_start()
    time.sleep(0.5)
    plans = build_collection_plans()
    print(f"\n  [模拟采集] 将发布 {len(plans)} 次采集会话…\n")
    for p in plans:
        print(f"[START] {p['collection_id']}  采集者={p['collector']}  "
              f"类型={mc.type_zh(p['collection_type'])}  机器={p['device_id']}")
        publish_collection(pub, p)
    print("\n  [模拟采集] 第一轮发布完成 (本地 broker 仍在运行, "
          "可另开终端跑 mqtt_simulator.py 继续喂数据)。")
    pub.loop_stop()
    pub.disconnect()


# ─────────────────────────────────────────────────────────────────────────
# 状态落盘后台线程
# ─────────────────────────────────────────────────────────────────────────
def _state_saver():
    """周期性把 STATE 落盘; 跨业务日时 save_state 内部会自动清空。"""
    while True:
        time.sleep(mc.SAVE_INTERVAL)
        try:
            mc.save_state()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="机器人采集数据 MQTT 监听端")
    ap.add_argument("--sim", action="store_true",
                    help="启动本地 broker 并自动模拟采集, 用于无账号时一键演示")
    ap.add_argument("--no-demo", action="store_true",
                    help="与 --sim 配合: 只起本地 broker + 网页, 不自动跑内置演示(数据由外部脚本控制)")
    ap.add_argument("--broker", default=None,
                    help="真实 broker 地址, 如 tcp://host:1883")
    ap.add_argument("--user", default=None, help="broker 用户名")
    ap.add_argument("--pw", default=None, help="broker 密码")
    ap.add_argument("--port", type=int, default=HTTP_PORT, help="HTTP 仪表板端口")
    ap.add_argument("--host", default="0.0.0.0",
                    help="HTTP 仪表板绑定地址(默认 0.0.0.0, 即允许外部/局域网/公网访问)")
    args = ap.parse_args()

    if args.sim:
        print("=" * 60)
        print("MQTT 监听端 (--sim 本地演示模式)")
        print("=" * 60)
        _start_local_broker()
        connect_listener(LOCAL_BROKER, None, None)
        # 后台自动跑采集端模拟器, 让网页立刻有数据(除非 --no-demo)
        if not args.no_demo:
            threading.Thread(target=_auto_collector, daemon=True).start()
        else:
            print("  [模式] 仅起 broker + 网页, 数据由外部模拟器控制")
    else:
        broker = args.broker or LOCAL_BROKER
        print("=" * 60)
        print("MQTT 监听端 (对接真实 broker)")
        print("=" * 60)
        print(f"  Broker: {broker}")
        connect_listener(broker, args.user, args.pw)

    # 启动时恢复磁盘快照(仅同业务日恢复; 跨天自动清空)
    status = mc.load_state()
    if status == "loaded":
        print("  [状态] 已从磁盘恢复今日数据 (state.json)")
    elif status == "rolled":
        print("  [状态] 检测到新的一天, 已清空昨日数据重新开始")
    else:
        print("  [状态] 无历史快照, 从头开始")

    # 后台周期性落盘 + 进程退出时落盘
    threading.Thread(target=_state_saver, daemon=True).start()
    atexit.register(mc.save_state)

    # 启动 HTTP 仪表板
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"\n  仪表板:   http://{args.host}:{args.port}/")
    print(f"            (外部/公网访问时, 请把 {args.host} 换成这台机器的 IP 或域名)")
    print(f"  统计接口: GET  http://{args.host}:{args.port}/api/stats")
    print("  按 Ctrl+C 停止\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
