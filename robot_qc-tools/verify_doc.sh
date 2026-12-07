#!/bin/bash
# ============================================================
# 一键核验 —— 裁剪后数据一致性 + 标签对齐
# 用法：
#   bash verify_pushdoor.sh
#   bash verify_pushdoor.sh <其它doc_id>
# 三道检查：
#   A) verify_doc_complete.py : L0结构 / L1四数 / L2逐ep对应 / L3 HDF5真值 / L4集合一致
#   B) verify_doc_labels.py   : C1解析 / C2帧号 / C3★label⊆valid_segment / C4关键词 / C5旧格式
#   C) 四数对账               : 源HDF5 == json标注 == Keyframes == 索引（与 A 的 L1 重叠，冗余双保险）
# 注：L3 对 >184.8MB 单 HDF5 经 gvfs 会被截断报 EXC:OSError，属工具 artifact 非数据问题；
#    此类以 mp4 帧数≈关节帧数 自证即可，不必纠结 L3 FAIL。
# ============================================================
DOC=${1:-20260905_26AF3B060004_pazhou_pushdoor}
cd ~/robot_qc/robot_qc-tools || exit 1
conda deactivate 2>/dev/null || true

echo "========== A) verify_doc_complete =========="
python3 verify_doc_complete.py --doc "$DOC"

echo "========== B) verify_doc_labels（标签对齐）=========="
python3 verify_doc_labels.py --doc "$DOC"

echo "========== C) 四数对账（源==json==Keyframes==索引）=========="
python3 run_doc_pipeline.py --doc "$DOC" --no-survey --from 7   # 只跑第7步自动四数对账
