import numpy as np
from ultralytics import YOLO

print("=== 开始加载 YOLOE 模型 ===")
m = YOLO("yoloe-11s-seg.pt")
print("模型加载成功！")

print("=== 正在设置文本提示类别 ===")
m.set_classes(["apple"])
print("类别设置成功: ['apple']")

print("=== 正在运行 predict 推理测试 ===")
img = np.zeros((480, 640, 3), np.uint8)
res = m.predict(img, verbose=False)[0]
print("OK classes:", list(res.names.values())[:12], "| boxes:", len(res.boxes))
print("YOLOE_TEXT_PROMPT_OK")
