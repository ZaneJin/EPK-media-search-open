# EPK数据库

> **本地素材检索**：扫文件夹 → 建库 → 中文搜**画面** / **台词** / **人物**
>
> 素材**不上传任何服务器** —— 全部在你自己的盘上，索引存在本地的 SQLite 里。

给影视 / 广告 / 品牌制作团队用的素材检索工具。
你有一个装满素材的外接盘，想找「之前拍过的那条雨夜街道」或者
「某句台词出现在哪个素材里」——这个就是干这个的。

```
┌────────────────────────────────────────────────────────────┐
│  看画面    找「雨夜的街道」「逆光的产品特写」                 │
│            → SigLIP 语义检索（中文）                         │
├────────────────────────────────────────────────────────────┤
│  搜台词    找「他说过的那句话」                              │
│            → Whisper 转写 + 中文全文搜索                     │
├────────────────────────────────────────────────────────────┤
│  搜人物    找「某个演员出现在哪些素材里」                    │
│            → InsightFace 人脸检测 + 聚类                    │
└────────────────────────────────────────────────────────────┘
```

---

## 目录

- [快速开始](#快速开始)
- [环境要求](#环境要求)
- [模型权重（先看这个）](#模型权重先看这个)
- [三个板块怎么用](#三个板块怎么用)
- [常用命令](#常用命令)
- [配置文件](#配置文件)
- [数据存在哪](#数据存在哪)
- [开发](#开发)
- [已知局限](#已知局限)
- [许可](#许可)

---

## 快速开始

```bash
git clone https://github.com/ZaneJin/EPK-media-search-open.git
cd EPK-media-search-open

# 1. 装主程序依赖（建 venv + 装 fastapi/uvicorn/pywebview 等）
./setup.sh

# 2. 装机器学习环境 + 下载模型（约 2.8 GB，第一次比较久）
./setup.sh --ml --models

# 3. 跑起来
./run_desktop.sh
```

`setup.sh` 做四件事，每一件都可以单独跑：

| 命令 | 干什么 |
|---|---|
| `./setup.sh` | 建主 venv + 装 `requirements/main.txt` |
| `./setup.sh --ml` | 建三套 ML venv（视觉 / 语音 / 人脸）并装依赖 |
| `./setup.sh --models` | 从各官方源下载模型权重到 `~/Library/Application Support/MiniMedia/models/` |
| `./setup.sh --all` | 以上全做 |

> ⚠️ **ML venv 必须用 Python 3.12**（MLX 生态没有 3.13+ 的轮子，
> `onnxruntime` 也只到 cp314）。主程序用 3.12 ~ 3.15 都行。
> `setup.sh` 会自己找 3.12。

跑起来之后：

- `./run_desktop.sh` —— 原生窗口（推荐，像个 app）
- `./run_api.sh` —— 起服务 + 浏览器打开 `http://127.0.0.1:8848`

---

## 环境要求

| | |
|---|---|
| 系统 | **macOS**（用到 Finder 对话框、`open -R`、QuickTime 预览） |
| Python | 主程序 3.12 ~ 3.15；ML 环境固定 3.12 |
| 磁盘 | 程序 ~200 MB；模型 ~2.8 GB；索引按素材量算 |
| 硬件 | CPU 能跑；**Apple Silicon（MPS）** 下视觉向量快很多 |
| 额外 | 视频预览需要 `ffmpeg`（`brew install ffmpeg`），没装只是没有视频帧 |

---

## 模型权重（先看这个）

⚠️ **模型不会跟着仓库走** —— 2.8 GB，`./setup.sh --models` 从官方源下载。

| 权重 | 用途 | 许可 | 商用 |
|---|---|---|---|
| SigLIP `ViT-SO400M-16-SigLIP-i18n-256` | 视觉向量 | Apache-2.0 | ✅ |
| YOLOE `26l-seg` | 目标检测 / 空镜判定 | AGPL-3.0 | ✅ |
| Whisper `large-v3-turbo` | 语音转写 | MIT | ✅ |
| silero-vad | 语音活动检测 | MIT | ✅ |
| **InsightFace `buffalo_l`** | 人脸检测 + 聚类 | **上游声明：仅限非商业研究用途** | ⚠️ **商用要另行授权** |

**关于 `buffalo_l`**：人脸管线用的是本项目自己写的 `onnxruntime` 推理代码，
没有依赖 InsightFace 的 Python 包；但**权重本身**仍然受上游的许可声明约束。
个人学习 / 研究 / 非商业项目可以直接用；**公司项目或商业交付**，
请先跟 InsightFace 确认授权，或者把「设置 → 模型目录」指到别的权重。

**完整清单见 [MODEL_LICENSES.md](MODEL_LICENSES.md)** —— 里面每一条的许可
都是从本地已装包的元数据和模型自带的模型卡读出来的，不是凭印象写的。

---

## 三个板块怎么用

### 看画面

给素材抽帧、算视觉向量，然后用**中文描述**检索。

1. 打开「看画面」→「开始检测」
2. 等它跑完（进度条会显示抽到多少帧）
3. 在搜索框里写你记得的画面，比如「雨夜的街道」「逆光的特写」
4. 结果按相似度排序，点开能看缩略图和原文件

> **为什么用 SigLIP 而不是 OpenCLIP**：实测（本机真实素材 42 帧、人工逐帧写描述）
> 中文查询 top1 准确率 SigLIP **67%** vs OpenCLIP **7%**（≈随机）——
> OpenCLIP ViT-B/32 是纯英文模型，界面是中文的所以必须换。

### 搜台词

把视频里的语音转成文字，然后全文搜。

1. 打开「搜台词」→「开始转写」
2. 第一次要加载 1.5 GB 模型，慢一点
3. 搜一句你记得的话，比如「我马上就到」
4. 结果给出「在第几秒」，点缩略图能跳到**那句话的开头**

> ⚠️ **转写只认中文**（`language="zh"` 写死了）。素材里有英文的话会被转成中文谐音。

### 搜人物

检测人脸、聚类，然后按「人」筛素材。

1. 打开「搜人物」→「识别人脸」
2. 跑完之后会出现聚好类的人物列表
3. 可以给每个人**起名**
4. 进到某个人的簇里，可以**勾选单个素材**归到这个人名下

---

## 常用命令

```bash
# ── 起服务 ────────────────────────────────────────────
./run_desktop.sh                 # 原生窗口
./run_api.sh                     # 浏览器版（默认 8848 端口）
PORT=8849 ./run_api.sh          # 换端口
./run_desktop.sh --no-window     # 只起服务不起窗口（远程/调试用）

# ── 命令行版 ──────────────────────────────────────────
python -I mini_media_db.py init                        # 建空库
python -I mini_media_db.py scan --root <目录>          # 扫文件夹入库
python -I mini_media_db.py search --q "海边"            # 搜
python -I mini_media_db.py search --q 落日 --dir 旅行   # 搜 + 筛选
python -I mini_media_db.py facets                       # 看能按什么筛
python -I mini_media_db.py health                      # 索引状况
python -I mini_media_db.py rebuild                      # 只重建索引
python -I mini_media_db.py rebuild --retag --root <目录>  # 连标签一起重算
python -I mini_media_db.py dups                         # 查重复文件
python -I mini_media_db.py marked                       # 列人工标签
python -I mini_media_db.py people                       # 人脸聚类结果

# ── 打包成 .app（可选）────────────────────────────────
./build_app.sh                   # 产物在 dist/
# ⚠️ 装的时候用 ditto，别用 cp（exFAT 会带进 AppleDouble 文件）
ditto "dist/EPK数据库.app" "/Applications/EPK数据库.app"
xattr -dr com.apple.quarantine "/Applications/EPK数据库.app"
```

---

## 配置文件

位置：`~/Library/Application Support/MiniMedia/config.json`

```json
{
  "root": "/Users/你的名字/Movies/项目素材",
  "data_dir": "/Users/你的名字/Movies/项目素材/.素材库",
  "model_siglip": "~/Library/Application Support/MiniMedia/models/siglip",
  "model_yoloe": "~/Library/Application Support/MiniMedia/models/yoloe26-l-seg",
  "model_face": "~/Library/Application Support/MiniMedia/models/insightface/buffalo_l",
  "model_asr": "~/Library/Application Support/MiniMedia/models/whisper-large-v3-turbo"
}
```

- `root` —— 要扫描的素材目录
- `data_dir` —— 索引数据库放在哪（默认在 `root` 下面的 `.素材库/`）
- `model_*` —— 模型目录，**界面上「设置」里也能改**，改了要重启服务

也可以用环境变量临时覆盖：

```bash
export MINIMEDIA_SIGLIP_DIR=/path/to/siglip
export MINIMEDIA_YOLOE_DIR=/path/to/yoloe
export MINIMEDIA_FACE_DIR=/path/to/buffalo_l
```

---

## 数据存在哪

| 东西 | 位置 |
|---|---|
| 索引数据库 | `<素材目录>/.素材库/mini_media.db` |
| 缩略图 / 抽出的帧 | `<素材目录>/.素材库/` |
| 配置与日志 | `~/Library/Application Support/MiniMedia/` |
| 模型 | `~/Library/Application Support/MiniMedia/models/` |

**素材本身一个字节都不会被复制或修改** —— 只读，只在 `.素材库/` 里写索引。

---

## 开发

```bash
# 建测试环境（playwright 装在独立的 venv 里）
python3 -m venv ~/.cache/mini-media-pwvenv
~/.cache/mini-media-pwvenv/bin/python -m pip install -r requirements/dev.txt
~/.cache/mini-media-pwvenv/bin/python -m playwright install chromium

# 跑测试
.venv/bin/python tests/run_all.py            # 全部
.venv/bin/python tests/run_all.py --no-ui    # 只跑后端（快很多）
.venv/bin/python tests/test_phase57.py       # 跑单个套件
```

⚠️ **测试不需要真实素材** —— 能现造的现造（`ffmpeg testsrc2` 造多编码视频、
Pillow 造假 JPEG），真素材找不到就**跳过**，不算失败。
仓库里也不含任何真实素材。

改了前端样式之后要重建 CSS：

```bash
./build_css.sh
```

---

## 已知局限

诚实列出来，免得你踩：

- **转写慢在短视频上** —— whisper 每次都补齐成 30 秒窗口，
  所以 6 秒的片段要花 30 秒窗口的代价（实测 2.2× 实时）
- **转写只认中文** —— 见上面
- **没有说话人分离** —— 分不出「谁在说」
- **内容搜索的缩略图可能不准** —— 缩略图是「时间最接近那句话的**已有帧**」，
  不是「那句话那一刻的精确画面」。帧是按视频长度均匀铺的，短片可能差十几秒
- **反向命中的精度代价** —— 搜「海上」会命中「上海」
  （这是中文 2-gram 倒排索引的固有代价，靠权重压后）
- **视频只抽一帧，没有多帧预览** —— 列表里是一张静态图，不能像相册那样左右翻
- **稀疏档下「空镜」的判定不可靠** —— 15 秒以下的片子只抽 2 帧，
  阈值退化成「只要有 1 帧里有人就不算空镜」。要准就点「同步素材」换「密集」重跑
- **拍摄日期只到天**，而且**先看目录名再看文件名** —— 目录名是人写的（「2025-4-19（演员丙示例场次）」），
  文件名里的是相机时钟，跨夜的戏相机会进第二天。两边对不上时按目录名算，
  不一致的个数会在 `facets.shot.conflicts` 里报出来，不静悄悄地挑一个。
  文件名和目录名里都没日期就认不出（比如「自然风景-白桦林-04-全景.jpg」这种人工命名）
- **改了日期规则要跑一次「修复搜索索引」** —— `shot_date` 是存下来的，规则改了不会自动重算
- **数据库在 exFAT 卷上** —— SQLite 在 exFAT 上没有真正的文件锁，
  掉电 / 拔盘可能损坏库文件（开了 WAL 缓解，根治要搬到内置 APFS 盘）
- **重复文件只能按内容完全相同来判** —— 重新压缩过的「同一张照片」查不出来
  （那需要感知哈希 pHash，成本高一个量级）
- **重复文件视图只看不删** —— 列出重复是为了让你自己决定删哪一份，工具不自动删
- **拍摄日期不读 EXIF** —— 这批素材的 EXIF 存的是导出时间不是拍摄时间，
  核心模块要保持纯标准库
- **视频的拍摄时间没从容器元数据读** —— MP4 里有真实的 `creation_time`，
  比文件名可靠得多，现在没读，所以视频的 `shot_date` 常常是空
- **目录筛选是前缀匹配，标签是叶子目录名** —— 选目录「旅行」会含子目录，
  选标签「旅行」只含直接在这一层的文件。两者语义不同是有意的
- **重建索引期间搜索会短暂变慢** —— 整个重建在一个写事务里
  （必须如此，否则读者会撞上「表建好但没数据」的空窗，静默返回 0 条）

---

## 许可

本项目采用 **[AGPL-3.0](LICENSE)**。

> AGPL 比 MIT 严格：拿这个软件改了以后**公开提供使用**，就必须也公开你的源码。
> 内部用不传播不受影响；对外分发时把本仓库的源码一起给出去即可。

第三方组件和模型的许可逐条列在 **[MODEL_LICENSES.md](MODEL_LICENSES.md)**，
归属声明在 **[third_party/NOTICE](third_party/NOTICE)**。

⚠️ 有一条例外要注意：**InsightFace `buffalo_l` 权重仅限非商业研究用途**，
跟本项目的代码许可无关 —— 商用前请自行确认授权。

---

## 致谢

- [SigLIP](https://ai.google.dev/edge/mediapipe/solutions/vision/image_classifier) / [open_clip](https://github.com/mlfoundations/open_clip)
- [Ultralytics YOLOE](https://docs.ultralytics.com/models/yoloe/)
- [InsightFace](https://github.com/deepinsight/insightface)
- [Whisper](https://github.com/openai/whisper) / [mlx-whisper](https://github.com/mlx-community/mlx-whisper)
- [silero-vad](https://github.com/snakers4/silero-vad)
- [FastAPI](https://fastapi.tiangolo.com/) / [uvicorn](https://www.uvicorn.org/) / [pywebview](https://pywebview.flowrl.com/)
