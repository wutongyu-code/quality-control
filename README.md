# D:\服务器 —— 服务器文件本地镜像（git 防丢失）

## 这是什么
`D:\服务器` 是从服务器（`192.168.20.62`）复制下来的文件在本地的汇总目录。
用 git 管理，防止像 2026-07-31 那样「三处版本不一致、互相覆盖」导致改过的代码丢失。

## 当前结构
- `robot_qc/`：从服务器 `~/robot_qc` 复制下来的内容（代码 + 数据 + 多套系统）。
  **注意：这是待验证的半成品，暂未完全复制完，也暂未纳入版本控制。**
  等复制完整、确认「哪些需要、哪些不需要」后，再调整 `.gitignore` 把要的部分纳进来。

## 纳入流程（验证后再提交）
1. 把 `robot_qc/` 里要保留的内容整理好（通常只留代码：`*.py` `*.html` `*.sh` `*.service` 等）。
2. 修改 `.gitignore`：把 `robot_qc/` 那行改成只排除数据，例如：
   ```
   /robot_qc/cloud_deploy/imports/
   /robot_qc/cloud_deploy/documents/
   /robot_qc/documents/
   /robot_qc/extracted_raw/
   *.h5
   *.db
   state.json
   *.bak*
   ```
3. 提交：
   ```bash
   cd /d/服务器
   git add -A
   git commit -m "整理：纳入 robot_qc 代码，排除数据"
   git push
   ```

## 铁律（防丢失）
> 代码只在这一份本地目录改 → commit → push → 服务器 `git pull` → 重启。
> 服务器上绝不手改、绝不用脚本直写代码文件。
> 数据文件（state.json / *.h5 / imports/ 等）不进 git，靠程序自身落盘 + 定期备份。
