# local_qc 视频翻转功能 — 部署验证清单

每次改完 `frontend/local_qc.html` 并部署后，**强刷浏览器（Ctrl+Shift+R）** 逐项点一遍。
任一项不符即回滚（服务器 `static/local_qc.html` 有上一版可 `cp` 回）。

## 部署闭环（每次必做）
1. [ ] 本地改完 → `git add frontend/local_qc.html && git commit && git push origin main`
2. [ ] `scp` 到服务器 `~/robot_qc/frontend/local_qc.html`（本地 MINGW64 执行，勿在服务器 SSH 里跑 scp）
3. [ ] 服务器 `cp ~/robot_qc/frontend/local_qc.html ~/robot_qc/multi_user_qc/static/local_qc.html`
4. [ ] **md5 闭环**：`md5sum ~/robot_qc/frontend/local_qc.html ~/robot_qc/multi_user_qc/static/local_qc.html` 两值一致
5. [ ] 浏览器强刷，确认功能（见下）

## 功能验证（翻转专项）
- [ ] **正常态**：原生控制条完整显示（播放/暂停/进度/音量/全屏都可用）
- [ ] **点「⇅ 倒转」**：画面 180° 旋转；原生控制条消失；底部出现自制控制条（播放/声音左、放大右）
- [ ] **翻转态播放/暂停**：点画面 或 点自制「▶」可切换播放暂停，图标同步 ⏸/▶
- [ ] **翻转态音量**：点 🔊 一键静音（变 🔇）/取消静音；音量条可微调，拖到 0 显示 🔇
- [ ] **翻转态全屏**：点 ⛶ 进入全屏，画面仍正立全屏（旋转在 fullscreen 下保持）
- [ ] **翻转态拖进度**：白色进度条 #prog 可拖拽定位，且不与播放进度错位
- [ ] **再点「⇅ 倒转」**：画面复原、原生控制条回来、按钮文字回「⇅ 倒转」
- [ ] **🔴 切下一集不残留**：在 A 视频倒转后，切换到 B 视频 → B **不能**被倒转、必须用原生控制条（验证 A1 修复）
- [ ] **控制台无报错**：F12 Console 无 ReferenceError / 白屏

## 已知边界（预期行为，非 bug）
- 翻转态强制用自制控制条（原生条上下翻转会甩到顶部且颠倒，无法推回）。
- 全屏时旋转 transform 仍生效（倒转态全屏画面保持正立倒转，符合预期）。
