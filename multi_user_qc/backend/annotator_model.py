"""标注工具 8100 模型服务：/detect(YOLO/YOLOE 开放词汇) /segment(点选出框) /track(跟踪传播) /health

独立端口，绝不塞进 8000 的 app.py（gunicorn+gevent 单 worker 会被推理请求冻结整站）。
运行（用户级，非 root）：
  setsid python3 -u annotator_model.py > /tmp/model8100.log 2>&1 &
或：
  setsid python3 -u -m uvicorn annotator_model:app --host 0.0.0.0 --port 8100 > /tmp/model8100.log 2>&1 &

环境变量：
  USE_SAM=0          仅用 region_mask 颜色生长（默认 1，尝试 SAM2，失败自动回退）
  YOLO_WEIGHTS       YOLO 权重路径（默认 yolo11n.pt）
  YOLOE_WEIGHTS      YOLOE 开放词汇权重路径（默认 yoloe-11s-seg.pt），engine=yoloe 时使用
  SAM_WEIGHTS        SAM2 权重（默认 sam2.1_b.pt）
  SAM2_CFG / SAM2_CKPT  仅 algo=sam2 跟踪时需要（官方 sam2 包的配置和权重）
  PORT               监听端口（默认 8100）

依赖（按需 lazy import，缺失即优雅 503，不影响 region_mask）：
  必装（骨架 + region_mask）：fastapi uvicorn opencv-python-headless numpy
  可选（/detect 与 SAM2 /segment、/track sam2）：ultralytics torch
  CSRT 跟踪：opencv-contrib-python-headless（cv2 5.x 基础包无 TrackerCSRT）
浏览器访问：http://<服务器IP>:8100/ 即标注页（同源托管，免 CORS / 免本地文件限制）
"""
import base64, hashlib, os, tempfile
from pathlib import Path
from pydantic import BaseModel
import cv2, numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
M = {}  # 模型缓存


def dec(b: bytes):
    a = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
    if a is None:
        # imdecode 失败是静默返回 None，不会抛异常；这里主动抛，让 /track 的兜底能带上真实原因
        raise ValueError("cv2.imdecode 返回 None：JPEG 数据损坏/为空/未就绪（帧数=%d 字节）" % len(b))
    return a


def mask_box(m):
    ys, xs = np.where(m)
    return None if len(xs) == 0 else [
        float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1)
    ]


# ---------- region_mask：纯 OpenCV 颜色生长，零额外依赖，颜色与背景差异明显的物体够用 ----------
def region_mask(img, pts):
    h, w = img.shape[:2]
    lab = cv2.cvtColor(cv2.GaussianBlur(img, (5, 5), 0), cv2.COLOR_BGR2LAB)

    def grow(x, y, tol):
        m = np.zeros((h + 2, w + 2), np.uint8)
        cv2.floodFill(
            lab.copy(), m, (int(x), int(y)), 0, (tol,) * 3, (tol,) * 3,
            4 | cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE | (255 << 8),
        )
        return m[1:-1, 1:-1] > 0

    pos = [p for p in pts if p[2] == 1]
    neg = [p for p in pts if p[2] == 0]
    best = None
    for tol in range(6, 70, 6):  # 容差逐步放大，区域"爆开"(>画面20%)就取上一档
        reg = np.zeros((h, w), bool)
        for x, y, _ in pos:
            reg |= grow(x, y, tol)
        if reg.sum() > 0.2 * h * w:
            break
        best, best_tol = reg, tol
    if best is None:
        best, best_tol = reg, 6
    for x, y, _ in neg:  # 负点（Shift+点背景）剔除
        best &= ~grow(x, y, best_tol)
    return best


# ---------- SAM2 / YOLO / CSRT：lazy import，缺失即 503 ----------
def sam_mask(img, pts):
    from ultralytics.models.sam import SAM2Predictor
    if "sam" not in M:
        M["sam"] = SAM2Predictor(overrides=dict(
            task="segment", mode="predict", imgsz=1024, save=False, verbose=False,
            model=os.getenv("SAM_WEIGHTS", "sam2.1_b.pt")))
        M["sam_key"] = None
    key = hashlib.md5(img.tobytes()).hexdigest()
    if M["sam_key"] != key:  # 同一张图只编码一次，连续点选很快
        M["sam"].set_image(img)
        M["sam_key"] = key
    res = M["sam"](points=[[[x, y] for x, y, _ in pts]], labels=[[l for *_, l in pts]])
    return res[0].masks.data[0].cpu().numpy() > 0.5


def _yoloe_set_classes(model, prompt):
    """YOLOE 文本提示：必须用 set_classes（mobileclip 编码器），predict(prompt=...) 在 seg 变体上是非法参数（会 500）。
    文本集与上次相同则跳过，避免每帧重载编码器。"""
    if not prompt or not prompt.strip():
        return
    texts = [t.strip() for t in prompt.split(",") if t.strip()]
    if getattr(model, "_yoloe_texts", None) != texts:
        model.set_classes(texts)  # 首次会触发 mobileclip 文本编码（CPU 即可）
        model._yoloe_texts = texts


@app.post("/detect")
async def detect(req: Request, view: str = "L", engine: str = "yolo", prompt: str = "", imgsz: int = 640):
    try:
        from ultralytics import YOLO
    except Exception as e:  # noqa
        return JSONResponse({"error": "YOLO/ultralytics 未安装", "detail": str(e)}, status_code=503)
    key = "yoloe" if engine == "yoloe" else "yolo"  # 两引擎分别缓存，切换不重载
    if key not in M:
        w = os.getenv("YOLOE_WEIGHTS", "yoloe-11s-seg.pt") if key == "yoloe" else os.getenv("YOLO_WEIGHTS", "yolo11n.pt")
        M[key] = YOLO(w)
    if key == "yoloe" and prompt and prompt.strip():  # 文本提示（逗号分隔多类）；留空=prompt-free 默认大词表
        try:
            _yoloe_set_classes(M[key], prompt)
        except Exception as e:  # noqa
            return JSONResponse({"error": "YOLOE 文本提示失败：文本编码器(clip)不可用，改用 engine=yolo 或提示词留空",
                                 "detail": str(e), "engine": key}, status_code=503)
    raw = await req.body()
    if not raw:
        return JSONResponse({"error": "请求体为空：画面尚未加载（视频未解码或图片未就绪，先播放/步进一帧再点 M）",
                             "view": view, "engine": key}, status_code=400)
    img = dec(raw)
    if img is None:
        return JSONResponse({"error": "图片解码失败（不是有效的 JPEG/PNG 数据）", "view": view, "engine": key}, status_code=400)
    r = M[key](img, verbose=False, imgsz=max(320, min(int(imgsz), 2048)))[0]
    return [{"class": r.names[int(c)], "score": round(float(s), 3),
            "bbox": [round(v, 1) for v in b]}
            for b, s, c in zip(r.boxes.xyxy.tolist(), r.boxes.conf.tolist(), r.boxes.cls.tolist())]


@app.post("/detect_batch")
async def detect_batch(req: Request):
    """批量检测：一次收一组图片（multipart 多文件），服务端一次性前向（GPU 下接近线性加速）。
    前端 autoAll 把多帧×多视角攒成一批发来，往返从 N*视角 次降到 ~几 次。
    返回 {"results": [ [ {bbox,score,class,view}, ... ], ... ]}，顺序与 images 一致。"""
    try:
        from ultralytics import YOLO
    except Exception as e:  # noqa
        return JSONResponse({"error": "YOLO/ultralytics 未安装", "detail": str(e)}, status_code=503)
    form = await req.form()
    engine = (form.get("engine") or "yolo")
    prompt = (form.get("prompt") or "").strip()
    views = (form.get("views") or "").split(",")
    try:
        imgsz = max(320, min(int(form.get("imgsz") or 640), 2048))
    except Exception:  # noqa
        imgsz = 640
    files = form.getlist("images")
    if not files:
        return JSONResponse({"error": "未收到任何图片", "engine": engine}, status_code=400)
    try:
        imgs = [dec(f.file.read()) for f in files]
    except Exception as e:  # noqa
        import traceback
        tb = traceback.format_exc()
        print("[detect_batch] 解码失败：\n" + tb, flush=True)
        return JSONResponse({"error": "图片解码失败", "detail": (str(e) or tb).strip()}, status_code=400)
    key = "yoloe" if engine == "yoloe" else "yolo"
    if key not in M:
        w = os.getenv("YOLOE_WEIGHTS", "yoloe-11s-seg.pt") if key == "yoloe" else os.getenv("YOLO_WEIGHTS", "yolo11n.pt")
        M[key] = YOLO(w)
    model, kw = M[key], {}
    if key == "yoloe" and prompt:
        try:
            _yoloe_set_classes(model, prompt)
        except Exception as e:  # noqa
            return JSONResponse({"error": "YOLOE 文本提示失败：文本编码器(clip)不可用，改用 engine=yolo 或提示词留空",
                                 "detail": str(e), "engine": key}, status_code=503)
    try:
        results = model(imgs, verbose=False, imgsz=imgsz, **kw)  # 批量前向：list[img] -> list[Results]；imgsz 调大利于小目标
    except Exception as e:  # noqa
        return JSONResponse({"error": "批量检测失败", "detail": str(e)}, status_code=503)
    out = []
    for i, res in enumerate(results):
        v = views[i] if i < len(views) else ""
        out.append([{"class": res.names[int(c)], "score": round(float(s), 3),
                     "bbox": [round(x, 1) for x in b], "view": v}
                    for b, s, c in zip(res.boxes.xyxy.tolist(), res.boxes.conf.tolist(), res.boxes.cls.tolist())])
    return {"results": out}


@app.post("/segment")
async def segment(req: Request, pts: str):  # pts="x,y,1;x,y,0" (1=物体, 0=背景)
    img = dec(await req.body())
    P = [tuple(float(v) for v in s.split(",")) for s in pts.split(";")]
    engine = "region"
    if os.getenv("USE_SAM", "1") != "0":
        try:
            m = sam_mask(img, P)
            engine = "sam"
        except Exception as e:  # noqa
            print("SAM 不可用，回退颜色生长：", e, flush=True)
            m = region_mask(img, P)
    else:
        m = region_mask(img, P)
    return {"bbox": mask_box(m), "engine": engine}


def _csrt_maker():
    if hasattr(cv2, "TrackerCSRT_create"):
        return cv2.TrackerCSRT_create
    if hasattr(cv2, "legacy") and hasattr(cv2.legacy, "TrackerCSRT_create"):
        return cv2.legacy.TrackerCSRT_create
    raise RuntimeError("cv2 无 TrackerCSRT（需 opencv-contrib-python-headless）")


def track_csrt(fr, box):
    mk = _csrt_maker()
    x1, y1, x2, y2 = box
    a0 = (x2 - x1) * (y2 - y1)
    h, w = fr[0].shape[:2]
    t = mk()
    t.init(fr[0], (int(x1), int(y1), int(x2 - x1), int(y2 - y1)))
    out = [box]
    for f in fr[1:]:
        ok, (x, y, bw, bh) = t.update(f)
        if not ok or not (0.4 * a0 < bw * bh < 2.5 * a0):  # 跟丢：停止，之后全为 None
            break
        out.append([max(0, x), max(0, y), min(w, x + bw), min(h, y + bh)])
    return out + [None] * (len(fr) - len(out))


def track_bytetrack(fr, box, engine="yolo", prompt=""):
    """逐帧检测 + ByteTrack 关联（检测驱动）：用户框在第 0 帧成为 track_id=1，后续帧沿该轨道传播。

    只需 ultralytics+torch（+lap），不需要 GPU、不需要官方 sam2 包。
    依赖检测器每帧都能看到该物体（YOLO11n 只认 COCO 80 类；YOLOE 开放词汇最稳）。
    """
    import numpy as np
    from types import SimpleNamespace
    from ultralytics import YOLO
    from ultralytics.engine.results import Boxes  # 8.x 唯一正确路径（result.boxes 的类型）；.cpu().numpy() 后即 update() 要的 numpy-backed 形态
    from ultralytics.trackers import BYTETracker
    key = "yoloe" if engine == "yoloe" else "yolo"
    if key not in M:
        w = os.getenv("YOLOE_WEIGHTS", "yoloe-11s-seg.pt") if key == "yoloe" else os.getenv("YOLO_WEIGHTS", "yolo11n.pt")
        M[key] = YOLO(w)
    model, kw = M[key], {}
    if key == "yoloe" and prompt and prompt.strip():
        try:
            _yoloe_set_classes(model, prompt)
        except Exception as e:  # noqa
            raise RuntimeError(f"YOLOE 文本提示失败：可能未装 mobileclip（pip install --user mobileclip）：{e}")
    trk = BYTETracker(SimpleNamespace(
        track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
        track_buffer=30, match_thresh=0.8, fuse_score=False))
    shape = fr[0].shape[:2]
    out = [list(box)]
    for i, f in enumerate(fr):
        if i == 0:  # 第 0 帧：用户框作为唯一高置信检测喂入 → 激活为 track_id=1
            dets = Boxes(np.array([[box[0], box[1], box[2], box[3], 1.0, 0.0]], dtype=np.float32), shape)
        else:
            dets = model(f, verbose=False, **kw)[0].boxes.cpu().numpy()
        res = trk.update(dets, f)
        if i == 0:
            continue
        rows = res[res[:, 4] == 1] if len(res) else res
        if len(rows):
            b = rows[0, :4]
            out.append([float(b[0]), float(b[1]), float(b[2]), float(b[3])])
        else:
            out.append(None)  # 跟丢：前端停止插值
    return out


def track_sam2(fr, box):  # 需要官方 sam2 包 + GPU，抗遮挡/形变效果最好
    import torch
    from sam2.build_sam import build_sam2_video_predictor
    if "sam2v" not in M:
        M["sam2v"] = build_sam2_video_predictor(os.environ["SAM2_CFG"], os.environ["SAM2_CKPT"])
    p = M["sam2v"]
    out = [None] * len(fr)
    with tempfile.TemporaryDirectory() as d, torch.inference_mode():
        for i, f in enumerate(fr):
            cv2.imwrite(f"{d}/{i:05d}.jpg", f)
        st = p.init_state(video_path=d)
        p.add_new_points_or_box(st, frame_idx=0, obj_id=1, box=np.array(box, np.float32))
        for i, _, logits in p.propagate_in_video(st):
            out[i] = mask_box((logits[0, 0] > 0).cpu().numpy())
    return out


class TrackReq(BaseModel):
    frames: list[str]   # base64 JPEG，frames[0] 是已标注的那一帧
    box: list[float]    # frames[0] 上的 [x1,y1,x2,y2]
    algo: str = "csrt"  # csrt | sam2 | bytetrack
    engine: str = "yolo"  # bytetrack 用哪个检测器：yolo | yoloe
    prompt: str = ""      # engine=yoloe 时的文本提示（逗号分隔多类）


@app.post("/track")
def track(r: TrackReq):
    try:
        fr = [dec(base64.b64decode(s)) for s in r.frames]
    except Exception as e:  # noqa
        import traceback
        tb = traceback.format_exc()
        print("[track] 帧解码失败：\n" + tb, flush=True)
        # str(e) 有时为空（例如 bare Exception），用 traceback 兜底，确保前端 detail 不空
        return JSONResponse({"error": "帧解码失败", "detail": (str(e) or tb).strip()}, status_code=400)
    if r.algo == "bytetrack":
        try:
            return {"boxes": track_bytetrack(fr, r.box, engine=r.engine, prompt=r.prompt)}
        except Exception as e:  # noqa
            return JSONResponse({"error": "ByteTrack 不可用", "detail": str(e)}, status_code=503)
    if r.algo == "sam2":
        try:
            return {"boxes": track_sam2(fr, r.box)}
        except Exception as e:  # noqa
            return JSONResponse({"error": "SAM2 不可用（需官方 sam2 包 + GPU + SAM2_CFG/SAM2_CKPT）", "detail": str(e)}, status_code=503)
    try:
        return {"boxes": track_csrt(fr, r.box)}
    except Exception as e:  # noqa
        return JSONResponse({"error": "CSRT 不可用（cv2 5.x 基础包无 TrackerCSRT，需 opencv-contrib）", "detail": str(e)}, status_code=503)


# ---------- 前端页面同源托管：根路由返回 annotator.html（与 API 同端口，无跨域问题） ----------
FRONTEND_HTML = os.getenv("FRONTEND_HTML", str(Path(__file__).resolve().parent.parent / "static" / "annotator.html"))

@app.get("/", include_in_schema=False)
@app.get("/annotator.html", include_in_schema=False)
async def index():
    p = Path(FRONTEND_HTML)
    if not p.is_file():
        return {"error": "前端页面不存在", "path": str(p),
                "hint": "用 FRONTEND_HTML 环境变量指向 annotator.html 的实际路径"}
    return FileResponse(p)


@app.get("/health")
def health():
    engines = {"region_mask": True, "opencv": cv2.__version__}
    try:
        import ultralytics  # noqa
        engines["yolo_sam"] = True
    except Exception:  # noqa
        engines["yolo_sam"] = False
    try:
        import torch  # noqa
        engines["torch"] = True
    except Exception:  # noqa
        engines["torch"] = False
    return {"ok": True, "engines": engines}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8100)))
