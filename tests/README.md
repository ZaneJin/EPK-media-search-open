# 测试

## 跑法

```bash
# 全部
./.venv/bin/python -I tests/run_all.py

# 只跑不需要浏览器的
./.venv/bin/python -I tests/run_all.py --no-ui

# 只跑某一个
./.venv/bin/python -I tests/run_all.py test_crash.py
```

**从任何目录跑都行** —— 路径全部从 `__file__` 推导，
不依赖 `cwd`（之前所有脚本都写死 `sys.path.insert(0, os.getcwd())`，
换个目录就 ModuleNotFoundError）。

## 套件

| 文件 | 测什么 | 需要 |
|---|---|---|
| `test_regress.py` | 图片缩略图、阶段5.4 拍摄日期、版本号机制 | 真照片 |
| `test_video_frame.py` | 视频抽帧的机械层、批量抽帧、失败隔离 | 真视频 |
| `test_codecs.py` | 10 种编码的兼容性（ffmpeg 现造素材） | ffmpeg |
| `test_crash.py` | 崩溃恢复：已抽的帧会不会被白抽一遍 | 真视频 |
| `test_ui_video.py` | 前端 UI 正常路径 | Playwright |
| `test_ui_broken.py` | 前端 UI 抽帧失败时的表现 | Playwright |

## 素材从哪来

测试不依赖预先准备的素材 —— 能现造的就现造：

- **多编码视频**：`make_test_videos()` 用 ffmpeg 的 `testsrc2` 现场造。
  H.264 / HEVC / ProRes / 10-bit / VFR / 4K / MPEG-4 / 无音轨 / 120fps / 灰度。
  （约 13MB，10 秒）
- **真照片**：从项目根目录下的 `测试图片/` 复制（这个目录默认不存在，缺了就跳过）。
- **真视频**：从 `测试视频素材/手机素材/` 复制（同样是可选的）。
  用环境变量 `MM_REAL_VIDEO_DIR` 可以改路径。**找不到就跳过**，不算失败 ——
  不该因为「没装测试素材」就整个套件失败。
  ⚠️ **仓库里不含任何真实素材** —— CI 上这两个目录都是空的，
  对应的套件会自动跳过，其余套件照跑。

## UI 测试要装 Playwright

PEP 668 挡住系统 `pip install`，所以得单独建 venv：

```bash
python3 -m venv ~/.cache/mini-media-pwvenv
~/.cache/mini-media-pwvenv/bin/pip install playwright pillow
~/.cache/mini-media-pwvenv/bin/python -m playwright install chromium
```

**装在 `~/.cache` 而不是 `/tmp`** —— macOS 会定期清理 `/tmp`
（实测清掉过一整个 venv）。`~/.cache` 不会被清，重建一次能用很久。

装好之后**不用配任何环境变量**，测试脚本自己会找到它
（`~/.cache/mini-media-pwvenv` 是默认查找位置之一）。

没装的话 UI 套件会**自动跳过**，其余套件照跑。

也可以显式指定：

```bash
MM_PW_PYTHON=~/.cache/mini-media-pwvenv/bin/python \
  ./.venv/bin/python -I tests/run_all.py
```

⚠️ **pillow 也要装**。之前漏了它，症状是「缩略图统计全是 0」——
`PIL_OK` 是 False，`ensure_thumbs` 直接返回空。

## UI 测试是自包含的

`TestServer` 自己起一个 uvicorn 子进程，用**独立的配置文件**
（通过 `MM_CONFIG` 环境变量指定），跑完就杀。

**用户的 `config.json` 一个字节都不动。**

之前是「备份 config.json → 改写 → 测 → 改回来」，
中途任何一步崩了（Ctrl-C、进程被杀），用户的配置就留在测试状态了 ——
下次启动指向一个不存在的测试目录，很难查。

## 踩过的坑（都写在代码注释里了）

1. **`cards-grid` 默认是 `hidden` 的** —— 隐藏容器里 `loading="lazy"` 的图片
   浏览器压根不发请求。必须调 `setUIState('results')` + 滚动。
2. **JS 里拼路径会炸** —— 路径里有斜杠，拼进模板字符串就成了正则表达式的 flag。
   用 `page.evaluate(arg)` 传参。
3. **`window.open` 会被 Playwright 的注入脚本调一次**（无参数）。
   只统计「第一个参数是字符串」的调用。
4. **`python3 -I` 把 cwd 从 sys.path 里踢掉** —— 脚本必须自己
   `sys.path.insert(0, ...)`。
5. **控制台报错消息里只有状态码没有 URL** —— 想过滤某个特定的 404 做不到。
   改成「重新加载一个干净页面，看全程有没有报错」。
