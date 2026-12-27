# xuexitong-helper

基于 Python + Playwright 的学习通后台自动连播助手：
- 持久化浏览器 Profile，首次手动登录后自动复用会话；
- 自动静音播放、自动开启 **2 倍速**（支持原生倍速菜单 + `<video>` 倍速校验与防重置）、播完自动切换下一节并记录断点；
- **除首次登录外**，运行过程中遇到验证码、人脸识别、弹窗测验、掉线二次认证等需要认证的场景，立即暂停并发送 Windows 托盘气泡通知与提示音，待人工处理完成后自动恢复；
- 严格合规边界：不绕过验证码/人脸/风控，不伪造学习时长，不自动答题。

## 快速开始

在项目目录 `C:\Users\13608\Desktop\xuexitong-helper` 下执行：

```powershell
# 1. 先测试 Windows 本地认证提醒（桌面气泡 + 提示音）
.\.venv\Scripts\python.exe -m xuexitong_helper --test-notify

# 2. 启动连播助手（默认 2.0 倍速、静音、使用本机 Edge 浏览器）
.\.venv\Scripts\python.exe -m xuexitong_helper --course-url "https://i.chaoxing.com/"
```

首次运行会打开独立浏览器窗口，请手动完成登录并进入目标课程目录页（首次登录仅在终端提示，不弹认证告警）。之后可将窗口置于后台或副屏持续播放；若遇到非登录认证/验证码/人脸/弹题，程序会立即发桌面提醒与提示音并暂停等待你处理，完成后自动恢复 2 倍速继续播放。

## 常用参数

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--course-url` | `https://i.chaoxing.com/` | 课程目录或学习通首页 URL |
| `--speed` | `2.0` | 目标播放倍速（范围 `0.5 ~ 2.0`） |
| `--unmute` | 关闭（默认静音） | 取消视频静音 |
| `--browser` | `msedge` | 浏览器通道：`msedge` / `chrome` / `chromium` |
| `--profile-dir` | `./.browser-profile` | 持久化登录态目录 |
| `--state-file` | `./.xuexitong_state.json` | 断点进度文件 |
| `--selectors-file` | 无 | 自定义选择器覆盖 JSON（应对页面 DOM 变动） |
| `--alert-cooldown` | `30.0` | 同一认证提醒防重复弹窗冷却秒数 |
| `--no-toast` / `--no-sound` | 关闭 | 单独禁用桌面通知或提示音 |

## 运行测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
