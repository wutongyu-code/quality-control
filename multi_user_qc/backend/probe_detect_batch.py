#!/usr/bin/env python3
"""合成帧直接探测 /detect_batch（批量检测），复用 /detect 的引擎加载与解码路径。

原理：造 N 帧干净 JPEG，按 multipart/form-data 多文件 POST 给 /detect_batch，
验证批量前向 + 结果顺序还原是否正常。
  - 返回 {"results": [[...],[...]]} -> 后端批量检测 OK；
  - 返回 400/503 + error/detail -> 读 detail 定位。

用法（服务器上）：
  python3 probe_detect_batch.py                       # 默认 http://127.0.0.1:8100/detect_batch
  python3 probe_detect_batch.py http://127.0.0.1:8100/detect_batch
"""
import sys, base64, json, urllib.request, urllib.error

try:
    import cv2, numpy as np
except Exception as e:
    print("缺少 cv2/numpy：", repr(e))
    sys.exit(2)

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8100/detect_batch"
N = 4  # 4 帧：视角 L,R,L,R
H, W = 320, 960

frames, views = [], []
for i in range(N):
    img = np.zeros((H, W, 3), dtype=np.uint8)
    img[:, :, 0] = (i * 40) % 255
    img[:, :, 2] = 180
    x = 80 + i * 60
    img[100:200, x:x + 90] = (0, 0, 255)  # 红块
    ok, buf = cv2.imencode(".jpg", img)
    if not ok:
        print("imencode 失败 frame", i)
        sys.exit(3)
    frames.append(base64.b64decode(base64.b64encode(buf.tobytes())))  # 直接存原始 bytes
    views.append("L" if i % 2 == 0 else "R")

# 手工拼 multipart/form-data（避免依赖 requests）
boundary = b"----wbdetectbatchprobe"
parts = []
for i, raw in enumerate(frames):
    parts += [b"--" + boundary + b"\r\n",
              b'Content-Disposition: form-data; name="images"; filename="f%d.jpg"\r\n' % i,
              b"Content-Type: image/jpeg\r\n\r\n", raw, b"\r\n"]
parts += [b"--" + boundary + b"\r\n",
          b'Content-Disposition: form-data; name="views"\r\n\r\n',
          (",".join(views)).encode() + b"\r\n",
          b"--" + boundary + b"\r\n",
          b'Content-Disposition: form-data; name="engine"\r\n\r\n',
          b"yolo\r\n",
          b"--" + boundary + b"--\r\n"]
body = b"".join(parts)
headers = {"Content-Type": "multipart/form-data; boundary=" + boundary.decode()}

print("发送帧数=%d  views=%s  URL=%s" % (len(frames), views, URL))
req = urllib.request.Request(URL, data=body, headers=headers)
try:
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.loads(r.read().decode("utf-8"))
        print("HTTP", r.status)
        res = d.get("results")
        print("results 长度=%d" % len(res))
        for i, boxes in enumerate(res or []):
            print("  帧%d(%s): %d 框 -> %s" % (i, views[i], len(boxes),
                  [b.get("class") for b in boxes][:5]))
except urllib.error.HTTPError as e:
    print("HTTP", e.code)
    print("RESP", e.read().decode("utf-8"))
except Exception as e:
    print("请求异常：", repr(e))
