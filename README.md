# telaUI

给 [**sfumato tela**](https://github.com/sfumato-ai/tela) 套一个本地网页操作台：拖素材、写提示词、点一下就在本机出片。
零第三方依赖（Python 标准库 + 一个 `tela.exe` + ffmpeg），默认跑在 `http://127.0.0.1:8900`。

> **这套界面是我老婆徒弟（豆包 AI 助手）做的。** 页面、本地服务和那堆 CLI 翻译逻辑都是她一行行写出来的，我只负责提需求、挑毛病和验收。谢谢你，老婆徒弟。


> **This project is only an unofficial GUI front-end. It does not include, redistribute, or modify the tela engine.**
> All credit for the inference engine belongs to **Sfumato AI** — <https://github.com/sfumato-ai/tela>.

---

## 先给原作者道个谢

tela 是 **Sfumato AI** 写的 **纯 C++20 + CUDA 推理引擎**，按官方 README 的说法：

> "`tela` is a **zero-Python, single-binary C++20 and CUDA inference engine** for the MiniMax-H3 model family (`Ref2VA`, `FL2VA`, `MiniMax-H3-Image`, and `pi-H3`) with predictable CLI flags, a persistent HTTP server, and an agent skill."
> —— [sfumato-ai/tela README](https://github.com/sfumato-ai/tela)

它真正解决的问题是：把原本必须住在 ComfyUI 节点图、必须拖着 PyTorch + Python 环境跑的 MiniMax-H3，做成了一个**不依赖 Python、不依赖 CUDA Python 绑定**的单文件可执行程序。官方 README 列出的几个关键特性：

| 特性 | 官方表述要点 |
|---|---|
| 零 Python | zero-Python、single-binary；预编译 `multi-arch fatbin`，覆盖 `sm_86` / `sm_89` / `sm_120`，只要驱动支持 CUDA 12.8+ |
| 小显存可跑 | "6 GB to 96 GB VRAM scaling & long video"，hugepage streaming 把 54B 栈塞进 6 GB 显存 |
| 预校准权重 | 通用 11.8 GB `MiniMax-H3-INT4`（Full-Hessian HSVDQuant + Hadamard-GPTQ），Blackwell 有 12.8 GB NVFP4 |
| 速度 | 各模态比 ComfyUI 0.45 快 **2.4×–3.2×**，含稀疏注意力 Spark、TeaCache |
| 长视频 | `MultiDiffusion` 时间窗，VRAM 基本恒定，可做到 60 s+ |
| 面向脚本 | 单二进制四条命令 `tela render` / `tela serve` / `tela doctor` / `tela quantize`，外加常驻 HTTP JSON 服务 |

正因为它是纯 CLI 引擎、参数高度工程化（几十个 flag、尺寸必须是 32 的倍数、素材要用 `<Picture n>` / `<Video n>` 手工编号），我这种每天出片的人用起来太费手指。**telaUI 就是补这一层**：把 CLI 翻译成看得见、点得动的界面，引擎本身一行没动。

> tela 授权为 **Sfumato Source-Available Community License v1.0**：个人、学术、非营利，以及年营收与外部融资均低于 100 万美元的组织可免费使用；超过需向 `francesco@sfumato.ai` 申请商业授权。本仓库仅为前端外壳，**不附带 tela 本体与任何模型权重**，请自行前往上游获取并遵守其许可。

---

## 界面一览（真实截图）

四张都是本机跑出来的原界面，不是设计稿；切到哪个标签，就只有那个专区的槽位和参数，互不污染。

### 常规参考
参考图 + 动作视频，`<Picture 1>` / `<Video 1>` 自动编号。

![常规参考](docs/01_ref.jpg)

### 换人
引导视频 + 目标人物，`keyframe-until` 决定从第几秒开始换人（调小就不会「最后才换」）。

![换人](docs/02_remake.jpg)

### 局部重绘
源视频 + 遮罩 + `denoise`，重绘强度直接看得见。

![局部重绘](docs/03_inpaint.jpg)

### 首尾帧
首帧、尾帧各一张图，动作段自己补中间。

![首尾帧](docs/04_flf.jpg)

---

## telaUI 做了什么

**1. 顶部四个专区标签页，互不干扰**

以前所有功能挤在一个「进阶玩法」折叠块里，换人的素材、局部重绘的源视频、首尾帧的图会互相污染。现在拆成四个独立专区，切到哪个，只显示哪个的槽位和参数：

| 专区 | 槽位 | 干什么 |
|---|---|---|
| **常规参考** | 拖拽区（图片/视频/音频） | 参考图 + 动作视频 → 生成，`<Picture 1>` / `<Video 1>` 自动编号 |
| **换人** | 引导视频 + 目标人物 | `--ref 原片 --ref 人脸 --preset viggle-remake --remake on`，带 `keyframe-until` / `pins` |
| **局部重绘** | 源视频 + 遮罩 | `--canvas 视频 --mask 遮罩 --denoise`，支持 `grow` / `feather` / `invert` / `--facefix` |
| **首尾帧** | 首帧 + 尾帧 | `FL2VA` 的 `--first-frame` / `--last-frame`，只放一张就是 I2V |

**2. 每个专区自带一段 H3 格式示例提示词**

点「填入示例提示词」直接落进输入框，换个关键词就能用。写法遵守 H3 口径：正向叙述、动作连贯、光源只用一句话交代方向与软硬，不写霓虹/光斑/烟雾之类堆光效的词。

**3. 素材、进度、任务、成片一屏看完**

左侧拖素材 + 专区控制，下方 日志 / 任务列表 / 成片 三标签；右侧提示词、模板、尺寸、帧数、LoRA 组合。任务跑完可以直接「复用参数」把老任务的一切导回画板。

**4. 提交前先拦错**

换人没给引导视频、局部重绘的源不是视频、`--facefix` 没有 canvas —— 这些原本要跑 30 秒加载完才报错的坑，现在在点「开始生成」的那一瞬间就返回中文提示。

**5. 顺手的小东西**

一键 2× lanczos 超分（纯插值，不磨皮不改脸）、四视图设定片模板、显存节流 `--gpu-limit`、日志实时滚动。

---

## 快速开始

### 你需要

1. **tela 本体**：从 [sfumato-ai/tela releases](https://github.com/sfumato-ai/tela/releases) 下 `tela-windows-x86_64.zip`（或 Linux 包），解压后能跑 `tela --version`
2. **MiniMax-H3 权重**：见[上游 README 的 Download Weights](https://github.com/sfumato-ai/tela#2-download-weights)，最少要 `minimax-h3-ref2va-int4.safetensors` + Qwen3-VL text encoder + Video VAE + Audio VAE
3. **ffmpeg / ffprobe** 在 PATH 或指定绝对路径
4. **Python 3.9+**（只用标准库，不需要 pip install 任何东西）

### 起服务

```bash
# Windows PowerShell
$env:TELA_BIN    = "D:\tela\bin\tela.exe"
$env:TELA_MODELS = "D:\ComfyUI\models"
$env:TELA_UI_BASE= "D:\telaUI"          # 素材/任务索引/成片放这里
$env:TELA_OUT    = "D:\telaUI\out"
$env:FFMPEG      = "D:\ffmpeg\bin\ffmpeg.exe"
python tela_canvas.py
```

打开 <http://127.0.0.1:8900>。所有变量都有默认值（指向作者本机盘符），**换机器务必设好前四个**。

| 环境变量 | 作用 | 默认 |
|---|---|---|
| `TELA_BIN` | `tela.exe` 绝对路径 | `E:\tela\v047\bin\tela.exe` |
| `TELA_MODELS` | 模型根目录（含 `diffusion_models` / `text_encoders` / `vae` / `loras`） | `H:\ComfyUI-aki-v3.2\ComfyUI\models` |
| `TELA_UI_BASE` | 前端工作目录（`ui/` 下放 `page.html`、`media/`、`jobs/`） | `E:\tela` |
| `TELA_OUT` | 成片输出目录 | `<TELA_UI_BASE>\out` |
| `FFMPEG` | ffmpeg 可执行文件 | 本机固定路径 |
| `TELA_UI_HOST` / `TELA_UI_PORT` | 监听地址 / 端口 | `127.0.0.1` / `8900` |

`page.html` 必须和 `tela_canvas.py` 放在同一层，脚本会从自己的目录读页面。

---

## 四个专区的示例提示词

### 常规参考

```
<Picture 1> 中的女子坐在窗边矮台上，双手自然放在膝上，缓慢抬头看向镜头，头发随动作轻晃，
呼吸带起胸口轻微起伏，镜头固定不动。室内右侧柔和白光照明，光比偏暗。
```

### 换人（viggle-remake）

```
画面从贴近镜头的近景开始，人物正面看向镜头，随后镜头平稳地缓缓拉远成半身景，
人物双手抬起比出剪刀手，笑容自然放松，白色耳机挂在颈间，白色衬衫配黑色短裙，
户外巷子白天柔和散射光。
```

关键参数：**`keyframe-until`（界面写作「关键帧保持强度」）**。
上游 preset 默认 `0.9`，意思是前 90% 的时间强锁引导片、只有最后一成才把人物放出来 —— 表现就是「一开始没换成功，最后几帧突然变成参考人」。调到 **0.2–0.4** 可以让参考人从第一帧就接手；但调太低会丢掉原片的运镜与动作细节，需要自己试一档。

### 局部重绘

```
人物保持原有动作与镜头位置，只把领口改成方领，衣料表面呈细密针织纹理，
呼吸起伏维持轻微，双手位置不变。室内左侧柔光照明，光比偏暗。
```

注意：`--canvas` 的源必须是**视频**，且帧数和这次出片帧数一致（先出一版，再拿这版当源）；遮罩**白色**才是重画区。

### 首尾帧（FL2VA）

```
从第一张图的站姿开始，人物重心缓缓向右侧移动，双臂自然摆开，最后停在第二张图的坐姿，
头发与衣料跟随移动轻摆。室内顶部柔光照明，光比偏暗。
```

首尾帧与参考图通道互斥；把同一张图同时设成首帧和尾帧就是一个无缝循环。

---

## 踩过的坑（都是实测）

- `--size` 必须是 32 的倍数：`720x1280` 会被拒，改用 `576x1024`、`736x1312` 或 `0.92mp` / `auto`
- 换人的引导视频必须挂 `--ref`，不是 `--canvas`；否则报 `remake mode requires a guide video`
- `--first-frame/--last-frame` 不能和 `--ref` 视频同用
- `--facefix` 必须挂 `--canvas`，且与 `--mask` 同时给时 facefix 优先
- `--mask` 的 canvas 给单张图会报 `canvas has 1 frames, N needed`
- 换人时 `keyframe-until` 越高越像原片、越低越早换人（见上文）

---

## 已验证环境

- Windows 11 / RTX 3060 Laptop 12 GB / 驱动支持 CUDA 12.8+
- `sfumato tela 0.4.35 (abi v2)`，`--quant dit=w4a8 --quant vae-video-dec=int8 --spark on --steps 4`
- 3 秒 9:16（`736x1312` / 73 帧）换人约 500 s；`576x1024` / 25 帧约 160 s

---

## 许可与致谢

- 本仓库代码：**MIT**，见 [LICENSE](LICENSE)
- 上游引擎 **tela**：Sfumato Source-Available Community License v1.0，版权归 **Sfumato AI**（<https://github.com/sfumato-ai/tela>）
- 模型权重 MiniMax-H3：遵循 MiniMax-H3 Community License Agreement
- 感谢 Sfumato AI 把 MiniMax-H3 从节点图里解放出来，让小显存机器也能本机出片
