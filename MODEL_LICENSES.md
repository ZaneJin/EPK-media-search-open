# 第三方组件与模型许可

本项目本身采用 **AGPL-3.0**（见 [LICENSE](LICENSE)）。下面列的是它用到的
第三方软件和模型权重 —— **每一条的许可都是从本地已安装的包元数据
（`*.dist-info/METADATA`、包内附带的 `LICENSE` 文件）和模型自带的模型卡
读出来的**，不是凭印象写的。

> ⚠️ **先看「模型权重」那一节** —— 那里有一条**商用限制**，
> 比软件许可更值得你在用之前确认。

---

## 一、模型权重（重要）

| 权重 | 用在哪 | 许可 | 能不能商用 |
|---|---|---|---|
| **InsightFace `buffalo_l`**（5 个 `.onnx`） | 「搜人物」板块的人脸检测与聚类 | 上游模型包**自带的许可声明**：**仅限非商业研究用途**（non-commercial research use only） | ⚠️ **商用要另行取得授权**。本项目**不分发**这些权重，`setup.sh` 只给下载指引 |
| SigLIP `ViT-SO400M-16-SigLIP-i18n-256` | 「看画面」板块的视觉向量 | **Apache-2.0**（模型卡 front-matter 里写明 `license: apache-2.0`） | ✅ 可以 |
| YOLOE `26l-seg`（`yoloe-26l-seg.pt`） | 「看画面」板块的目标检测 / 分割 | 随 **ultralytics** 分发，即 **AGPL-3.0** | ✅ 可以（AGPL 的义务见下） |
| Whisper `large-v3-turbo` | 「搜台词」板块的语音转写 | **MIT** | ✅ 可以 |
| silero-vad | 转写前的语音活动检测 | **MIT** | ✅ 可以 |

### ⚠️ 关于 `buffalo_l` 的商用限制

- InsightFace 官方模型仓库把它放在
  `buffalo_l`（`*.onnx`）下的模型，**许可声明是「仅供非商业研究用途」**。
- 这跟**代码**是两回事：人脸管线用的是本项目自己写的 `onnxruntime` 推理代码，
  **没有**依赖 InsightFace 的 Python 包；但**权重本身**仍然受上游声明约束。
- 所以：**个人学习、研究、非商业项目** → 可以用；
  **公司项目 / 商业交付** → 请先跟 InsightFace 确认授权，或改用别的
  人脸检测/识别权重（把 `MINIMEDIA_FACE_DIR` 指到别处即可，代码不用改）。
- 本仓库**不包含**这些权重文件，也不替你打包。

### ⚠️ 关于 AGPL 的传染性

主程序**没有** import `ultralytics` —— YOLOE 跑在**独立的 Python 环境**里，
两边用 JSON over socket 通信（见 `detect_worker.py` / `vision.py`）。
即便如此，**本项目整体按 AGPL-3.0 发布**（比技术上必要的更严格，
这样使用者不用担心边界问题）。

---

## 二、主程序依赖（装在主 venv）

| 包 | 版本 | 许可 |
|---|---|---|
| fastapi | 0.165.0 | MIT |
| starlette | 1.10.0 | BSD-3-Clause |
| uvicorn | 0.54.0 | BSD-3-Clause |
| pydantic | 2.14.4 | MIT |
| pillow | 13.0.0 | MIT-CMU |
| opencc-python-reimplemented | 0.1.7 | Apache-2.0 |
| pywebview | 6.2.1 | BSD-3-Clause |
| httptools | 0.9.0 | MIT |
| websockets | 17.4 | BSD-3-Clause |
| watchfiles | 1.3.0 | MIT |
| anyio | 4.16.0 | MIT |
| click | 8.5.1 | BSD-3-Clause |
| idna | 3.20 | BSD-3-Clause |
| uvloop | 0.23.0 | MIT |
| h11 / bottle / altgraph / macholib / proxy_tools / pyyaml / python-dotenv / typing-extensions / annotated-types | — | MIT |
| pyobjc-core / -cocoa / -webkit / -quartz / -security / -uniformtypeidentifiers | 13.1 | MIT |

## 三、机器学习环境（跑在**各自独立的 venv** 里）

### vision venv（视觉向量 + 目标检测）

| 包 | 许可 |
|---|---|
| ultralytics（YOLOE） | **AGPL-3.0** |
| torch | BSD-3-Clause |
| transformers | Apache-2.0 |
| open_clip_torch | MIT |
| numpy | BSD-3-Clause |

### ai venv（语音转写）

| 包 | 许可 |
|---|---|
| mlx | MIT |
| mlx-whisper | MIT |
| torch | BSD-3-Clause |
| numpy | BSD-3-Clause |

### face venv（人脸识别）

| 包 | 许可 |
|---|---|
| onnxruntime | MIT |
| numpy | BSD-3-Clause |

## 四、测试与打包（不随发行版分发）

| 包 | 许可 | 说明 |
|---|---|---|
| playwright | Apache-2.0 | 只在跑测试时装 |
| pillow | MIT-CMU | 同上 |
| PyInstaller | GPL-2.0-or-later **带例外** | 只在打包时用；生成的 `.app` 不含 PyInstaller 的运行时 |

---

## 五、怎么自己核对

上面每一条都可以在装了对应环境的机器上复查：

```bash
# 某个包的许可（从已装包的元数据读）
grep -m1 '^License:' \
  "$(python -c 'import sys; print(sys.prefix)')"/lib/python3.12/site-packages/fastapi-*.dist-info/METADATA

# 或者直接看它包内附带的 LICENSE 文件
cat "$(python -c 'import sys; print(sys.prefix)')"/lib/python3.12/site-packages/fastapi-*.dist-info/licenses/LICENSE
```

模型权重的许可看**模型自带的那份说明**（`README.md` / 模型卡的 front-matter），
不要凭包名猜。
