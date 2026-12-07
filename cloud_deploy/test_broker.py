#!/usr/bin/env python3
"""测试公司服务器本机 MQTT broker 是否可连、是否需要认证。"""
import sys
import time
import paho.mqtt.client as mqtt

BROKER = "127.0.0.1"
PORT = 1883
TOPIC = "robot/qc/test"
TIMEOUT = 5


def on_connect(client, userdata, flags, rc, properties=None):
    # paho v2: rc 是 ReasonCode 对象; v1: 是 int
    code = rc.value if hasattr(rc, "value") else rc
    if code == 0:
        print("[OK] 连接成功, broker 不需要认证 (或已提供正确账号)")
        client.subscribe(TOPIC)
    elif code == 5:
        print("[AUTH] 连接被拒: 需要用户名/密码 (CONNACK rc=5)")
        client.disconnect_flag = "auth_required"
    else:
        print(f"[FAIL] 连接被拒, 返回码: {code}")
        client.disconnect_flag = f"rc_{code}"


def on_message(client, userdata, msg):
    print(f"[MSG] 收到 topic={msg.topic}: {msg.payload.decode('utf-8', errors='ignore')[:200]}")


def test_broker(user: str = "", pw: str = ""):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    client.disconnect_flag = None

    if user:
        client.username_pw_set(user, pw)
        print(f"[INFO] 尝试用账号 {user} 连接 {BROKER}:{PORT} ...")
    else:
        print(f"[INFO] 尝试匿名连接 {BROKER}:{PORT} ...")

    try:
        client.connect(BROKER, PORT, keepalive=TIMEOUT)
    except Exception as e:
        print(f"[FAIL] 无法建立 TCP 连接: {e}")
        return False

    client.loop_start()
    # 发一条测试消息, 看自己能不能收到
    client.publish(TOPIC, "robot_qc broker probe")
    time.sleep(TIMEOUT)
    client.loop_stop()
    client.disconnect()

    if getattr(client, "disconnect_flag", None) == "auth_required":
        return "auth"
    return client.disconnect_flag is None


if __name__ == "__main__":
    print("=== Robot QC Broker 连通性测试 ===")
    result = test_broker()

    if result == "auth":
        print("\n请提供 broker 账号密码, 再次运行:")
        print("  python3 test_broker.py <用户名> <密码>")
        sys.exit(2)
    elif result is True:
        print("\n[结论] broker 可匿名连接, .broker.env 里 BROKER_USER/BROKER_PW 留空即可")
        sys.exit(0)
    else:
        print("\n[结论] broker 连接失败, 请检查 1883 端口和 broker 状态")
        sys.exit(1)
