#!/usr/bin/env python3
"""合成帧直接探测 /track 全链路（bytetrack + yolo），用于隔离前端数据问题。

原理：绕过浏览器，用 numpy 造 N 帧干净的 JPEG base64 直接 POST 给后端 /track。
  - 若后端返回 boxes（即使含 None=跟丢）-> 后端流水线正常，问题在前端发来的帧数据；
  - 若后端返回 400/503 且带 detail -> 直接读 detail 定位根因（解码 / imdecode / bytetrack）。

用法（在服务器上）：
  python3 probe_track.py                # 默认 http://127.0.0.1:8100/track
  python3 probe_track.py http://127.0.0.1:8100/track
"""
import sys, base64, json, urllib.request, urllib.error

try:
    import cv2, numpy as np
except Exception as e:
    print("缺少 cv2/numpy：", repr(e))
    sys.exit(2)

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8100/track"

# 造 10 帧 960x320 合成图：底色渐变 + 一个固定红块（模拟被跟踪物体）
H, W = 320, 960
frames = []
for i in range(10):
    img = np.zeros((H, W, 3), dtype=np.uint8)
    img[:, :, 0] = (i * 20) % 255       # B 通道渐变
    img[:, :, 1] = 80
    img[:, :, 2] = 200
    x = 100 + i * 30
    img[120:200, x:x + 80] = (0, 0, 255)   # 红块
    ok, buf = cv2.imencode(".jpg", img)
    if not ok:
        print("imencode 失败 frame", i)
        sys.exit(3)
    frames.append(base64.b64encode(buf.tobytes()).decode("ascii"))

# 第 0 帧框住红块
box = [100, 120, 180, 200]

payload = json.dumps({
    "frames": frames,
    "box": box,
    "algo": "bytetrack",
    "engine": "yolo",
    "prompt": "",
}).encode("utf-8")

print("发送帧数=%d  box=%s  URL=%s" % (len(frames), box, URL))
req = urllib.request.Request(URL, data=payload, headers={"Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=180) as r:
        body = r.read().decode("utf-8")
        print("HTTP", r.status)
        print("RESP", body)
except urllib.error.HTTPError as e:
    print("HTTP", e.code)
    print("RESP", e.read().decode("utf-8"))
except Exception as e:
    print("请求异常：", repr(e))
