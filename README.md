# xuexitong-helper

基于 Python + Playwright 的学习通后台自动连播与异常认证提醒助手：
- **一键双击启动**：运行 `一键启动学习通助手.bat`，自动打开独立 Microsoft Edge 窗口（打开学习通，**脚本停止或完成后 Edge 窗口保持不关闭**）；
- **先选课调倍速，再 `y/n` 确认接管**：你在 Edge 里自行完成登录、点进课程、调好倍速并点击播放，回到终端输入 `y`，程序自动扫描所有 Edge 标签页确认视频已开启后开始后台接管；
- **锁速连播 + 自动切节**：自动锁定你调好的倍速（如 2.0 倍速），播完当前节自动在同一课程页切换下一节并落盘断点；
- **除登录外认证提醒**：运行中遇到验证码、人脸识别、课堂弹窗测验、掉线二次认证等场景，立即暂停并发送 Windows 托盘气泡 + 提示音 + 终端提醒，等待你人工处理完成后自动恢复；
- **合规边界**：不绕过验证码/人脸/风控，不伪造学习时长，不自动答题。

## 一键使用（推荐）

1. 双击运行本目录下的 **`一键启动学习通助手.bat`**；
2. 在自动弹出的独立 **Edge** 窗口中：
   - 如尚未登录，先手动完成登录（登录态自动保存在 `./.browser-profile`，下次无需重登）；
   - 点进要看的课程和具体视频节，调好你想要的倍速（如 `2x`）并点击播放；
3. 切回黑色终端窗口，输入 **`y`** 并回车：
   - 程序会检查当前 Edge 所有标签页是否已有**已开启播放的视频**；
   - 若未检测到视频或尚未点击播放，会给出原因并让你重新输入 `y/n`（**不会关闭 Edge**）；
   - 检测通过后立即锁定当前倍速开始后台连播与非登录认证监测；
4. 输入 **`n`** 或按 `Ctrl + C` 可随时退出脚本，**Edge 窗口始终保持打开不关闭**。

## 进阶命令行用法

```powershell
# 测试 Windows 托盘通知与提示音
.\.venv\Scripts\python.exe -m xuexitong_helper --test-notify

# 默认一键交互模式（与双击 .bat 等效）
.\.venv\Scripts\python.exe -m xuexitong_helper

# 强制固定倍速（覆盖手动调速）或取消默认静音
.\.venv\Scripts\python.exe -m xuexitong_helper --speed 2.0 --unmute

# 非交互自动扫描模式（需传具体课程章节页 URL）
.\.venv\Scripts\python.exe -m xuexitong_helper --non-interactive --course-url "课程章节页完整URL"
```

## 运行测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
