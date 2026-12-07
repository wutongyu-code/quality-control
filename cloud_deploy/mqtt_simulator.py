# -*- coding: utf-8 -*-
"""
=============================================================================
mqtt_simulator.py  —  采集端(手机App / 4080)模拟器
=============================================================================
它造出"真实采集端会发出的 MQTT 消息", 让你在没有服务器账号、没有真机器人时,
也能完整验证监听端的全链路。

发布的主题与消息体, 与 mqtt_common.py 顶部定义的契约【完全一致】。
将来真实采集端(手机App / 4080)按同样的 topic + JSON 字段发消息即可,
监听端(mqtt_listener.py)无需改动。

运行方式:
    # 连本地 broker(配合 mqtt_listener.py --sim 启动的本地 broker 使用)
    python mqtt_simulator.py

    # 连你自己的真实 broker(拿到账号后)
    python mqtt_simulator.py --broker tcp://your-broker:1883 --user xxx --pw yyy

它会模拟 N 台机器人, 每台跑若干次采集, 每次采集含一类型、若干回合。
质量被刻意混入 顺畅/勉强/不可用, 以便你在网页上看到不同的实时状态。
=============================================================================
"""

import argparse
import json
import math
import random
import time
import threading
import urllib.request
from datetime import datetime, timedelta

import paho.mqtt.client as mqtt

import mqtt_common as mc

# ─────────────────────────────────────────────────────────────────────────
# 模拟配置 (可调)
# ─────────────────────────────────────────────────────────────────────────
RANDOM_SEED = 42
NUM_MACHINES = 3                       # 模拟的机器人台数(多机器监管演示)
COLLECTIONS_PER_MACHINE = (1, 2)       # 每台机器人跑几次采集(区间随机)
EPISODES_PER_COLLECTION = (4, 8)       # 每次采集含多少回合(演示控量, 真实可~50)
EPISODE_SEC_RANGE = (5, 15)            # 每个回合持续秒数
TARGET_HZ = 50                         # 目标采样率
PUBLISH_DELAY = 0.25                   # 回合间延时(秒), 仅为演示实时刷新

# 每台机器人固定一位采集员(更贴近"一人操作一台机器人")
MACHINE_COLLECTORS = {
    "robot_01": "Alice",
    "robot_02": "Bob",
    "robot_03": "Chen",
}
COLLECTION_TYPES = ["move_box", "open_door", "pick_place_bottle"]

# 质量混入比例(演示时刻意多放问题数据, 让三类状态都出现)
QUALITY_WEIGHTS = {"smooth": 0.55, "marginal": 0.28, "bad": 0.17}

# 采集质量 → 帧捕获率(丢帧越严重, 捕获率越低 → 监听端算出的 Hz 越低)
CAPTURE_RATIO = {
    "smooth": (0.97, 1.00),
    "marginal": (0.80, 0.90),
    "bad": (0.45, 0.62),
}


def _pick(weights: dict):
    items, w = list(weights.keys()), list(weights.values())
    return random.choices(items, weights=w, k=1)[0]


def build_collection_plans(seed=RANDOM_SEED):
    """生成一批"采集计划": 哪些机器、各跑几次采集、每次什么类型/质量。"""
    random.seed(seed)
    plans = []
    cid = 0
    for i in range(NUM_MACHINES):
        dev = f"robot_{i + 1:02d}"
        collector = MACHINE_COLLECTORS.get(dev, f"User{i + 1}")
        n_col = random.randint(*COLLECTIONS_PER_MACHINE)
        for _ in range(n_col):
            ctype = random.choice(COLLECTION_TYPES)
            quality = _pick(QUALITY_WEIGHTS)
            n_ep = random.randint(*EPISODES_PER_COLLECTION)
            plans.append({
                "collection_id": f"col_{cid:04d}",
                "device_id": dev,
                "device_name": "Robot Wifi",
                "collector": collector,
                "collection_type": ctype,
                "n_episodes": n_ep,
                "quality": quality,
            })
            cid += 1

    # 保证演示里三类状态都出现(真实数据不会做此处理, 仅为教学可视化)
    _ensure_variety(plans)
    return plans


def _ensure_variety(plans):
    """若某类质量缺失, 把多余 smooth 改写为该类, 确保 顺畅/勉强/不可用 都可见。"""
    if len(plans) < 3:
        return
    have = {q: [p for p in plans if p["quality"] == q] for q in QUALITY_WEIGHTS}
    for q in ("bad", "marginal"):
        if not have.get(q):
            spare = next((p for p in plans if p["quality"] == "smooth"), None)
            if spare:
                spare["quality"] = q


def _episode_payloads(plan):
    """为一个采集计划造出每个回合的【低带宽摘要】。"""
    rng = random.Random(plan["collection_id"])
    lo, hi = CAPTURE_RATIO[plan["quality"]]
    payloads = []
    for k in range(plan["n_episodes"]):
        dur = round(rng.uniform(*EPISODE_SEC_RANGE), 2)
        ratio = rng.uniform(lo, hi)
        n_frames = max(5, int(round(TARGET_HZ * dur * ratio)))
        # 严重丢帧的"坏"回合: 偶发极低帧数
        if plan["quality"] == "bad" and rng.random() < 0.3:
            n_frames = max(3, int(n_frames * 0.4))
        payloads.append({
            "collection_id": plan["collection_id"],
            "episode_id": f"{plan['collection_id']}_e{k:03d}",
            "num_frames": n_frames,
            "duration_s": dur,
        })
    return payloads


def _joint_trajectory(duration_s, seed_str, n_points=30):
    """生成一条平滑、在合理范围内的关节角度时间线(单位: 度)。

    每个关节有独立的 基准/幅度/频率/相位, 用正弦叠加得到自然的运动曲线。
    返回 [{t, shoulder, elbow, ...}, ...], t 从 0 到 duration_s 均匀采样。
    """
    rng = random.Random("jt::" + seed_str)
    cfg = {}
    for k, (lo, hi) in mc.JOINT_RANGES.items():
        cfg[k] = dict(
            base=(lo + hi) / 2.0,
            amp=(hi - lo) * rng.uniform(0.22, 0.40),
            freq=rng.uniform(0.30, 1.20),
            phase=rng.uniform(0, math.tau),
        )
    pts = []
    for i in range(n_points):
        t = round(duration_s * i / max(1, n_points - 1), 3)
        pt = {"t": t}
        for k, c in cfg.items():
            v = c["base"] + c["amp"] * math.sin(c["freq"] * t + c["phase"])
            pt[k] = round(v, 2)
        pts.append(pt)
    return pts


def _publish_episode_frames(client, dev, cid, ep, burst_sleep=0.03):
    """为一个回合发布一批 frame 消息(降采样后的关节时间线, 模拟实时帧流)。

    不阻塞真实采集: 以较快的 burst 节奏发出, 监听端会按 episode_id 归并,
    并写入 machines[dev].joints(最新姿态) 与 episodes[i].joints(时间线)。
    """
    ep_id = ep["episode_id"]
    dur = ep["duration_s"]
    n_pts = max(16, min(36, int(round(dur * 6))))
    traj = _joint_trajectory(dur, ep_id, n_pts)
    for i, pt in enumerate(traj):
        frame = {"collection_id": cid, "episode_id": ep_id, "t": pt["t"]}
        for k in mc.JOINT_KEYS:
            frame[k] = pt[k]
        client.publish(mc.topic_for(dev, mc.EVENT_FRAME), json.dumps(frame), qos=0)
        if i < len(traj) - 1:
            time.sleep(burst_sleep)


def publish_collection(client, plan, delay=PUBLISH_DELAY):
    """把一次采集的 start → 各 episode → end 依次发出。"""
    cid = plan["collection_id"]
    dev = plan["device_id"]

    # 1) start
    client.publish(mc.topic_for(dev, mc.EVENT_START), json.dumps({
        "collection_id": cid,
        "collector": plan["collector"],
        "collection_type": plan["collection_type"],
        "device_id": dev,
        "device_name": plan["device_name"],
        "app_version": "1.0.0",
    }), qos=1)
    time.sleep(delay)

    # 2) 各 episode 摘要 + 该回合的关节角度帧流
    for ep in _episode_payloads(plan):
        client.publish(mc.topic_for(dev, mc.EVENT_EPISODE),
                       json.dumps(ep), qos=1)
        _publish_episode_frames(client, dev, cid, ep)
        time.sleep(delay)

    # 3) end
    client.publish(mc.topic_for(dev, mc.EVENT_END), json.dumps({
        "collection_id": cid,
    }), qos=1)
    time.sleep(delay)
    print(f"  [END]   {cid} · {plan['collector']} · "
          f"{mc.type_zh(plan['collection_type'])} · {plan['n_episodes']}回合")


def run_simulator(broker_url, username=None, password=None, loop=False):
    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    if username:
        client.username_pw_set(username, password)
    netloc = broker_url.split("://")[-1].split("/")[0]
    if ":" in netloc:
        host, port = netloc.split(":", 1)
        port = int(port)
    else:
        host, port = netloc, 1883
    client.connect(host, port, 60)
    client.loop_start()

    print("=" * 60)
    print("采集端模拟器启动 (发布 MQTT 消息)")
    print(f"  Broker: {broker_url}")
    print("=" * 60)

    while True:
        plans = build_collection_plans()
        for p in plans:
            print(f"[START] {p['collection_id']}  采集者={p['collector']}  "
                  f"类型={mc.type_zh(p['collection_type'])}  机器={p['device_id']}")
            publish_collection(client, p)
        print(f"\n本轮 {len(plans)} 次采集发布完成。")
        if not loop:
            break
        print("5 秒后再次模拟一轮…\n")
        time.sleep(5)

    client.loop_stop()
    client.disconnect()


def _publish_minute(client, devices, interval, eps, spread, seq_holder):
    """在「一个时间间隔」内, 让每台机器发 1 条采集(随机类型), 各机器错峰发布。

    节奏目标: 每台机器每轮 1 条采集 = 1 个回合, 配合 interval≈40s →
    约 15 条数据/台/10分钟(虚拟数据量可控, 且仍保持实时流动感)。
    seq_holder: 长度为 1 的列表, 用作跨轮递增的采集序号计数器。
    """
    minute_start = datetime.now()
    plans = []
    for dev in devices:
        collector = MACHINE_COLLECTORS.get(dev, f"User{dev}")
        # 每台机器每轮只发 1 条采集(= 1 个回合); n_ep 固定为 1 以控量
        ctype = random.choice(COLLECTION_TYPES)
        quality = _pick(QUALITY_WEIGHTS)
        n_ep = 1
        cid = f"live_{minute_start.strftime('%H%M%S')}_{seq_holder[0]:03d}"
        seq_holder[0] += 1
        plans.append({
            "collection_id": cid,
            "device_id": dev,
            "device_name": "Robot Wifi",
            "collector": collector,
            "collection_type": ctype,
            "n_episodes": n_ep,
            "quality": quality,
        })
    # 自适应发送速率: 保证每条采集在间隔内发完
    ep_spread = min(spread, max(0.3, (interval * 0.6) / eps))
    # 错峰启动(带抖动), 让多台机器"同时采集"更明显
    stagger = max(0.4, (interval * 0.3) / max(1, len(plans)))
    for p in plans:
        print(f"[START {minute_start.strftime('%H:%M:%S')}] {p['collection_id']}  "
              f"采集者={p['collector']} 类型={mc.type_zh(p['collection_type'])}  "
              f"机器={p['device_id']} 回合≈{p['n_episodes']}")
        t = threading.Thread(target=publish_collection, args=(client, p, ep_spread), daemon=True)
        t.start()
        time.sleep(stagger * (0.6 + 0.8 * random.random()))
    # 睡到本分钟结束, 再开下一分钟
    elapsed = (datetime.now() - minute_start).total_seconds()
    time.sleep(max(0, interval - elapsed))


def run_forever(broker_url, interval=40, eps=1, spread=2.0, machines=3, seed=None):
    """公开演示模式: 持续不断地推送"新采集", 用于部署在公网服务器上,
    让任何人在任何时刻打开页面都能看到实时流动的数据(配合 --sim 本地 broker 使用)。"""
    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    netloc = broker_url.split("://")[-1].split("/")[0]
    if ":" in netloc:
        host, port = netloc.split(":", 1)
        port = int(port)
    else:
        host, port = netloc, 1883
    client.connect(host, port, 60)
    client.loop_start()
    if seed is not None:
        random.seed(seed)
    devices = [f"robot_{i + 1:02d}" for i in range(machines)]
    seq = [0]
    print("=" * 60)
    print("采集端模拟器 · 公开演示模式(持续推送)")
    print(f"  {machines} 台机器, 每 {interval}s 一批(每台 1 条采集=1 回合)")
    print(f"  → 约 {int(round(600 / interval))} 条数据/台/10分钟")
    print(f"  Broker: {broker_url}")
    print("=" * 60)
    while True:
        _publish_minute(client, devices, interval, eps, spread, seq)


def run_live(broker_url, until_str, interval=40, eps=1, spread=2.0, machines=3, seed=None, reset=False):
    """
    定时直播模式(多机器): 从现在到 until_str(如 "18:00"), 每 interval 秒每台机器发 1 条采集,
    每条采集随机类型 + 1 个回合, 各机器错峰启动, 网页上多台机器人"同时采集"的实时感更明显。
    节奏目标 ≈ 15 条数据/台/10分钟(interval=40)。
    """
    if reset:
        try:
            urllib.request.urlopen("http://127.0.0.1:8090/api/reset", timeout=3)
            print("[reset] 已清空监听端历史数据")
        except Exception as e:
            print(f"[reset] 跳过(监听端未运行?): {e}")

    client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    netloc = broker_url.split("://")[-1].split("/")[0]
    if ":" in netloc:
        host, port = netloc.split(":", 1)
        port = int(port)
    else:
        host, port = netloc, 1883
    client.connect(host, port, 60)
    client.loop_start()

    now = datetime.now()
    target_t = datetime.strptime(until_str, "%H:%M").time()
    until = datetime.combine(now.date(), target_t)
    if until <= now:
        until = until + timedelta(days=1)
        print(f"[注意] 目标时间 {until_str} 已过, 顺延至明日同一时刻")

    if seed is not None:
        random.seed(seed)

    devices = [f"robot_{i + 1:02d}" for i in range(machines)]
    print("=" * 60)
    print("采集端模拟器 · 定时直播模式(多机器)")
    print(f"  {machines} 台机器, 每 {interval}s 每台 1 条采集(=1 回合), 直到 {until_str}")
    print(f"  → 约 {int(round(600 / interval))} 条数据/台/10分钟")
    print(f"  Broker: {broker_url}")
    print("=" * 60)

    seq_holder = [0]
    while datetime.now() < until:
        _publish_minute(client, devices, interval, eps, spread, seq_holder)

    print(f"\n[直播结束] 已到达目标时间 {until_str}")
    client.loop_stop()
    client.disconnect()


def main():
    ap = argparse.ArgumentParser(description="采集端(手机App/4080) MQTT 模拟器")
    ap.add_argument("--broker", default="127.0.0.1:1883",
                    help="Broker 地址, 如 tcp://host:1883 或 127.0.0.1:1883")
    ap.add_argument("--user", default=None, help="Broker 用户名(可选)")
    ap.add_argument("--pw", default=None, help="Broker 密码(可选)")
    ap.add_argument("--loop", action="store_true", help="循环不断模拟(整批重发)")
    ap.add_argument("--until", default=None,
                    help="定时直播模式: 到该时刻停止, 如 18:00 (此后每分钟发一条采集)")
    ap.add_argument("--interval", type=int, default=40, help="每轮(每台1条采集)间隔秒数(默认40, 约15条/台/10分钟)")
    ap.add_argument("--eps", type=int, default=1, help="每条采集的回合数(演示模式固定为1以控量)")
    ap.add_argument("--spread", type=float, default=2.0, help="回合间延时秒数(实时感)")
    ap.add_argument("--machines", type=int, default=3, help="直播的机器台数(默认3)")
    ap.add_argument("--reset", action="store_true", help="开播前清空监听端历史数据")
    ap.add_argument("--forever", action="store_true",
                    help="公开演示模式: 持续不断推送新采集(用于公网常驻演示)")
    args = ap.parse_args()

    url = args.broker if "://" in args.broker else f"tcp://{args.broker}"
    if args.forever:
        run_forever(url, args.interval, args.eps, args.spread, args.machines)
    elif args.until:
        run_live(url, args.until, args.interval, args.eps, args.spread,
                 machines=args.machines, reset=args.reset)
    else:
        run_simulator(url, args.user, args.pw, args.loop)


if __name__ == "__main__":
    main()
