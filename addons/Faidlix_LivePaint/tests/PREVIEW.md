## 0.1.1 修改器預覽

- Blender 5.2.2 LTS 的 test_preview.py 使用三級細分 Suzanne、2048 圖片、Smooth Remesh、Scale 0.9。深度 4 的 412 面及深度 5 的 1744 面中心均通過單色取樣。已驗證背景同步、關閉預覽、套用 Remesh 及原始工作圖在套用前維持不變。
- test_preview_window.py 用獨立測試視窗的 GPUOffScreen 取得 512 × 512 實色顯示結果。開啟前、開啟後、關閉後分別量到 65229、52877、65229 個紅色像素。此項測試檢查顯示，未涵蓋任意花紋與全部修改器組合。
- 套件 SHA-256 為 ee49492d691d95a25418a68416b9c584f8184bc4f7eccc78c62a8c0618c863fa。
