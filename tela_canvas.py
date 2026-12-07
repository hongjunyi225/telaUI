# -*- coding: utf-8 -*-
"""
TELA 画布 —— 本地网页版 tela 引擎出片台
拖入图片/视频 -> 填提示词 -> 点生成 -> 直接调用 tela.exe render 出片
零第三方依赖（纯标准库），默认 127.0.0.1:8900
"""
import json, mimetypes, os, re, subprocess, sys, threading, time, traceback, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime

BASE       = os.environ.get("TELA_UI_BASE") or r"E:\tela"
UI_DIR     = os.path.join(BASE, "ui")
MEDIA_DIR  = os.path.join(UI_DIR, "media")
JOBS_DIR   = os.path.join(UI_DIR, "jobs")
OUT_DIR    = os.environ.get("TELA_OUT") or os.path.join(BASE, "out")
TELA_EXE   = os.environ.get("TELA_BIN") or r"E:\tela\v047\bin\tela.exe"
MODELS_DIR = os.environ.get("TELA_MODELS") or r"H:\ComfyUI-aki-v3.2\ComfyUI\models"
COMFY_URL  = os.environ.get("COMFY_URL") or "http://127.0.0.1:8188"
FFMPEG     = os.environ.get("FFMPEG") or r"D:\Tools\ffmpeg\ffmpeg-9.0.2-essentials_build\bin\ffmpeg.exe"
HOST = os.environ.get("TELA_UI_HOST") or "127.0.0.1"
PORT = int(os.environ.get("TELA_UI_PORT") or 8900)

CKPT_DEFAULT = "minimax-h3-ref2va-int4.safetensors"
CKPT_INT8    = "minimax_h3_hybrid_fl2va_ref2va_b25-49-int8.safetensors"
LORA_MYSTIC  = "MysticXXX_MMH3-V1.safetensors"
LORA_TURBO   = "minimax_h3_turbo_v4_step600_ema_pruned_comfyui.safetensors"
LORA_PIKA    = "pika_h3_flex_ref2va_v1_bf16.safetensors"   # 参考替换专用 6 步 LoRA，脸更贴参考图
JOBS_INDEX   = os.path.join(JOBS_DIR, "index.json")
SHEET_DIR    = os.path.join(BASE, "_sheet")
SHEET_PROMPT = os.path.join(SHEET_DIR, "prompt_sheet_4view_v2.txt")   # 四视图设定片提示词模板（缺省）

for d in (MEDIA_DIR, JOBS_DIR, OUT_DIR):
    os.makedirs(d, exist_ok=True)

JOB = {
    "id": None, "status": "idle", "cmd": "", "started": None, "ended": None,
    "out": None, "code": None, "logfile": None, "lines": [], "media": [],
    "frames": None, "size": None, "mp": None, "label": "", "upscale": True, "sheet": False,
}
LOCK = threading.Lock()


def ts():
    return datetime.now().strftime("%H:%M:%S")


def logline(s, to_file=True):
    with LOCK:
        JOB["lines"].append(s)
        if len(JOB["lines"]) > 4000:
            JOB["lines"] = JOB["lines"][-2500:]
        lf = JOB.get("logfile")
        if lf and to_file:
            try:
                with open(lf, "a", encoding="utf-8", errors="replace") as f:
                    f.write(s + "\n")
            except Exception:
                pass


# ---------------- 任务索引 ----------------
def load_index():
    try:
        with open(JOBS_INDEX, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_index(items):
    try:
        with open(JOBS_INDEX, "w", encoding="utf-8") as f:
            json.dump(items[-60:], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def index_upsert(rec):
    items = load_index()
    for i, it in enumerate(items):
        if it.get("id") == rec.get("id"):
            items[i] = rec
            save_index(items)
            return
    items.append(rec)
    save_index(items)


def index_update(jid, **kw):
    items = load_index()
    changed = False
    for it in items:
        if it.get("id") == jid:
            it.update(kw)
            changed = True
            break
    if changed:
        save_index(items)
    # 同步内存里的当前任务，否则进度卡会一直往上涨（ended 一直为空）
    with LOCK:
        if JOB.get("id") == jid:
            for k in ("status", "ended", "code", "out"):
                if k in kw:
                    JOB[k] = kw[k]


def reconcile_index(items):
    """把早就死掉、却还挂着的 loading 旧任务标成中断，别一直显示装载中"""
    now = time.time()
    tela = tela_running()
    with LOCK:
        tracked = JOB.get("id")
        active = JOB.get("status") in ("loading", "running")
    changed = False
    for it in items:
        if it.get("status") not in ("loading", "running"):
            continue
        if active and tracked and it.get("id") == tracked:
            continue
        outp = it.get("out") or ""
        if outp and os.path.exists(outp):
            it.update(status="done", ended=os.path.getmtime(outp), code=it.get("code") or 0)
            changed = True
            continue
        logf = it.get("log") or ""
        lm = os.path.getmtime(logf) if logf and os.path.exists(logf) else 0
        idle_for = now - (lm or now)
        # tela 还在跑、日志刚动过：可能正是这条在跑，先不动
        if tela and idle_for < 900:
            continue
        it.update(status="error", ended=lm or now, note="进程中断，没有成片")
        changed = True
    if changed:
        save_index(items)
    return items


def tela_running():
    """是否还有 tela.exe 在跑（含被遗弃的旧进程）"""
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tela.exe", "/NH"],
                           capture_output=True, text=True, creationflags=0x08000000)
        return "tela.exe" in (r.stdout or "")
    except Exception:
        return False


def sync_index_from_disk():
    """把磁盘上已有的任务日志补进任务列表（服务重启/被别人跑过的任务也能看到）"""
    items = load_index()
    known = set(it.get("id") for it in items)
    changed = False
    try:
        for fn in os.listdir(JOBS_DIR):
            if not fn.endswith(".log") or fn in known:
                continue
            jid = fn[:-4]
            fp = os.path.join(JOBS_DIR, fn)
            st = os.stat(fp)
            m = re.match(r"(\d{8}_\d{6})(?:_\d+)?$", jid)
            tag = m.group(1) if m else jid
            outp = os.path.join(OUT_DIR, "ui_" + tag + ".mp4")
            frames, mp, sec = None, None, None
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
                r2 = re.search(r"([\d.]+)\s*s at ([\d.]+) MP[^\n]*?·\s*([\d.]+)\s*s", txt)
                if r2:
                    frames = max(1, round(float(r2.group(1)) * 24))
                    mp = float(r2.group(2))
                    sec = float(r2.group(3))
            except Exception:
                pass
            done = os.path.exists(outp)
            label = ""
            if frames:
                label = "%d 帧 · %.2fMP" % (frames, mp)
            other = [it for it in items if it.get("log") == fp]
            if other:
                continue
            items.append({"id": jid, "started": st.st_ctime, "ended": st.st_mtime,
                          "status": "done" if done else "error",
                          "label": (label + " · 历史记录").strip(" ·") or "历史任务",
                          "frames": frames, "mp": mp, "out": outp if done else None,
                          "log": fp, "code": 0 if done else None, "sec": sec})
            changed = True
    except Exception:
        pass
    if changed:
        save_index(items)
    return items


# ---------------- 历史耗时参考 ----------------
def history_stats():
    """扫描 E:\\tela 下日志，抓 'X s at Y MP ... · Z s' 汇总成参考表"""
    recs = []
    try:
        for fn in os.listdir(BASE):
            if not fn.lower().endswith(".log"):
                continue
            fp = os.path.join(BASE, fn)
            if not os.path.isfile(fp):
                continue
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
            except Exception:
                continue
            for m in re.finditer(r"([\d.]+)\s*s at ([\d.]+) MP[^\n]*?·\s*([\d.]+)\s*s", txt):
                dur = float(m.group(1))
                mp = float(m.group(2))
                sec = float(m.group(3))
                if 5 < sec < 3000 and 0.05 < mp < 3:
                    recs.append({"frames": max(1, round(dur * 24)), "mp": mp, "sec": sec})
    except Exception:
        pass
    return recs


def estimate_seconds(frames, mp):
    """按历史同规格估算总时长，返回 (est, lo, hi)"""
    recs = history_stats()
    if not recs:
        return None
    if mp:
        cand = [r for r in recs if abs(r["mp"] - mp) <= 0.12]
    else:
        cand = []
    if not cand:
        cand = sorted(recs, key=lambda r: abs(r["mp"] - (mp or 0.56)))[:6]
    secs = sorted(r["sec"] for r in cand)
    base = secs[len(secs) // 2]
    fref = sorted(r["frames"] for r in cand)[len(cand) // 2]
    factor = 1.0
    if frames and fref:
        factor = 1.0 + max(0.0, (frames - fref) / float(fref)) * 0.9
    return [int(base * factor), int(min(secs) * factor), int(max(secs) * factor)]


# ---------------- 显存 ----------------
def gpu_stat():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6, creationflags=0x08000000)
        line = (out.stdout or "").strip().splitlines()[0]
        u, t, g = [x.strip() for x in line.split(",")]
        return {"used": int(float(u)), "total": int(float(t)), "util": int(float(g))}
    except Exception as e:
        return {"err": str(e)[:120]}


def free_vram():
    msgs = []
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq tela.exe", "/NH"],
                           capture_output=True, text=True, creationflags=0x08000000)
        if "tela.exe" in (r.stdout or ""):
            subprocess.run(["taskkill", "/F", "/T", "/IM", "tela.exe"],
                           capture_output=True, creationflags=0x08000000)
            msgs.append("已结束残留的 tela 进程")
        else:
            msgs.append("没有残留的 tela 进程")
    except Exception as e:
        msgs.append("结束 tela 失败: %s" % type(e).__name__)
    try:
        import urllib.request
        req = urllib.request.Request(
            COMFY_URL + "/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=8).read()
        msgs.append("已让 ComfyUI 卸载模型并释放显存")
    except Exception as e:
        msgs.append("ComfyUI 释放请求未成功（可能没开）: %s" % type(e).__name__)
    time.sleep(1.2)
    return msgs


# ---------------- 命令构造 ----------------
def ascii_path(p):
    """tela 走命令行，中文文件名会变成乱码导致“找不到文件”，这里转成一个 ASCII 副本"""
    if not p or all(ord(c) < 128 for c in p):
        return p
    import hashlib, shutil
    base = os.path.basename(p)
    ext = os.path.splitext(base)[1].lower() or ".bin"
    try:
        with open(p, "rb") as f:
            digest = hashlib.md5(f.read()).hexdigest()[:8]
    except Exception:
        return p
    cp = os.path.join(MEDIA_DIR, "ref_" + digest + ext)
    if not os.path.exists(cp):
        try:
            shutil.copy2(p, cp)
        except Exception:
            return p
    return cp


def build_cmd(req):
    prompt = (req.get("prompt") or "").strip()
    refs   = req.get("refs") or []
    size   = (req.get("size") or "").strip()
    frames = str(req.get("frames") or "").strip()
    seed   = str(req.get("seed") or "42").strip()
    audio  = (req.get("audio") or "none").strip()
    ckpt   = (req.get("ckpt") or CKPT_DEFAULT).strip()
    if not ckpt.endswith(".safetensors"):
        ckpt += ".safetensors"
    lora_mode = (req.get("lora_mode") or "pika").strip().lower()
    if lora_mode not in ("pika", "mystic", "both"):
        lora_mode = "pika"
    mystic = str(req.get("mystic") if req.get("mystic") is not None else 0.35)
    turbo  = str(req.get("turbo") if req.get("turbo") is not None else 1.0)
    extra  = (req.get("extra") or "").strip()

    # INT4 预量化权重（minimax-h3-ref2va-int4）：dit 必须走 w4a8，LoRA 只能 :branch 挂载；
    # 它是纯 Ref2VA 血统，首尾帧（FL2VA）任务自动退回 int8 混合权重。
    is_int4 = "int4" in ckpt.lower()
    _ff = (req.get("first_frame") or "").strip()
    _lf = (req.get("last_frame") or "").strip()
    if is_int4 and (_ff or _lf):
        ckpt = CKPT_INT8
        is_int4 = False
    lora_tail = ":branch" if is_int4 else ""

    tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    jid = tag + "_" + str(int(time.time() * 1000) % 100000)
    prompt_file = os.path.join(JOBS_DIR, jid + "_prompt.txt")
    with open(prompt_file, "w", encoding="utf-8") as f:
        f.write(prompt + "\n")

    outp = os.path.join(OUT_DIR, "ui_" + tag + ".mp4")

    lora_args = []
    if lora_mode in ("mystic", "both"):
        lora_args += ["--lora", LORA_MYSTIC + ":" + mystic + lora_tail,
                      "--lora", LORA_TURBO + ":" + turbo + lora_tail]
    if lora_mode in ("pika", "both"):
        lora_args = ["--lora", LORA_PIKA + ":1.0" + lora_tail] + lora_args

    a = [TELA_EXE, "render",
         "--models", MODELS_DIR,
         "--checkpoint", ckpt,
         "--quant", ("dit=w4a8" if is_int4 else "dit=int8"),
         "--quant", "vae-video-dec=int8",
         "--quant", "vae-video-enc=int8",
         "--quant", "text=int8",
         "--spark", "on",
         "--preview", "off",
         "--lora", "none"] + lora_args

    # 首尾帧（FL2VA）：与 --ref 图片/视频互斥，音频参考仍然保留
    ff = (req.get("first_frame") or "").strip()
    lf = (req.get("last_frame") or "").strip()
    if ff and not os.path.exists(ff):
        ff = ""
    if lf and not os.path.exists(lf):
        lf = ""
    fl_mode = bool(ff or lf)

    # 换人模式单独走「换人专区」的引导视频 + 人物图，不跟普通素材区混
    adv = (req.get("adv_mode") or "normal").strip().lower()
    guide = (req.get("adv_guide") or "").strip()
    face = (req.get("adv_face") or "").strip()

    audio_refs = []
    for r in refs:
        p = r.get("path") or ""
        if not p or not os.path.exists(p):
            continue
        p = ascii_path(p)
        kind = r.get("kind")
        if adv == "remake" and kind != "audio":
            continue  # 换人只用专区两路，素材区图片/视频不参与
        if kind == "video":
            if fl_mode:
                continue
            a += ["--ref", p]
        elif kind == "audio":
            a += ["--ref", p]
            audio_refs.append(p)
        else:
            if fl_mode:
                continue
            a += ["--ref", p + ":" + (r.get("size") or "0.92mp").strip()]

    if ff:
        a += ["--first-frame", ascii_path(ff)]
    if lf:
        a += ["--last-frame", ascii_path(lf)]

    if size and size != "auto":
        a += ["--size", size]
    if frames and frames != "auto":
        a += ["--frames", frames]
    if audio == "ref":
        audio = audio_refs[0] if audio_refs else "generate"
    a += ["--audio", audio, "--seed", seed, "--prompt", "@" + prompt_file, "-o", outp]

    # ---- 0.4.35 进阶能力：换人改编 / 局部重绘 / 小脸修复 / 显存节流 / refmod ----
    # 口径按 0.4.35 实测：
    #   remake 必须有 --ref 视频（引导片），且不能与首尾帧同用
    #   inpaint 的 --canvas 必须是视频，帧数 = 本次出片帧数（单图会报 canvas frames 不足）
    #   --facefix 只能挂在 --canvas 上，且优先于 --mask（引擎日志 inpaint mode=facefix）
    cv = (req.get("canvas") or "").strip()
    mk = (req.get("mask") or "").strip()
    VID_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif")
    _allrefs = req.get("refs") or []
    if adv == "remake":
        # 换人专区优先；专区空时才退回素材区的第一条视频
        if not (guide and os.path.exists(guide)):
            guide = next((r.get("path") for r in _allrefs
                          if isinstance(r, dict) and r.get("kind") == "video"
                          and os.path.exists(r.get("path") or "")), "")
        if not (guide and os.path.exists(guide) and guide.lower().endswith(VID_EXT)):
            raise ValueError("换人改编要一段引导视频：在「换人专区」选原片视频（图片不行，只放素材区也不行）")
        a += ["--ref", ascii_path(guide)]
        if face and os.path.exists(face):
            a += ["--ref", ascii_path(face) + ":0.92mp"]
        preset = (req.get("preset") or "viggle-remake").strip()
        a += ["--preset", preset, "--remake", "on"]
        pins = (req.get("pins") or "").strip()
        if pins:
            a += ["--pins", pins]
        kfu = str(req.get("kf_until") or "").strip()
        if kfu and kfu.lower() not in ("off", "none"):
            a += ["--keyframe-until", kfu]
    elif adv == "inpaint":
        if not (cv and os.path.exists(cv) and cv.lower().endswith(VID_EXT)):
            raise ValueError("局部重绘的源必须是视频（帧数与本次出片一致，先出一版再拿这版当源）；单张图会报 canvas frames 不足")
        a += ["--canvas", ascii_path(cv)]
        if mk and os.path.exists(mk) and not req.get("facefix"):
            spec = ascii_path(mk)
            if str(req.get("mask_invert")).lower() in ("1", "true", "on", "yes"):
                spec += ":invert"
            g = str(req.get("mask_grow") or "").strip()
            f = str(req.get("mask_feather") or "").strip()
            if g:
                spec += ":grow=" + g
            if f:
                spec += ":feather=" + f
            a += ["--mask", spec]
        dn = str(req.get("denoise") or "").strip()
        if dn:
            a += ["--denoise", dn]
    # facefix 必须挂在 canvas 上；无 canvas 时静默忽略，避免加载 30s 后才报错
    if req.get("facefix") and cv and os.path.exists(cv):
        a += ["--facefix"]
    gl = str(req.get("gpu_limit") or "").strip()
    if gl and gl.lower() != "off":
        a += ["--gpu-limit", gl if gl.endswith("%") else gl + "%"]
    rm = (req.get("refmod") or "").strip()
    if rm:
        a += ["--refmod", rm]

    if extra:
        for tok in re.findall(r'"[^"]*"|\S+', extra):
            a.append(tok.strip('"'))

    return a, jid, outp, prompt_file


def parse_mp(size):
    m = re.match(r"(\d+)x(\d+)", size or "")
    if not m:
        return None
    return int(m.group(1)) * int(m.group(2)) / (1024.0 * 1024.0)
def _frame_obj(p):
    """首帧/尾帧存进索引用的结构（供画布一键导回）"""
    p = (p or "").strip()
    if not p or not os.path.exists(p):
        return None
    fn = os.path.basename(p)
    return {"path": p, "name": fn, "url": "/media/" + urllib.parse.quote(fn)}


# ---------------- 复用参数（把老任务的参数导回画板） ----------------
def collect_params(req, prompt_file):
    """把一次提交的完整参数打包存进索引，供以后一键导回"""
    refs = []
    for r in (req.get("refs") or []):
        p = r.get("path") or ""
        if not p:
            continue
        refs.append({"path": p, "name": os.path.basename(p),
                     "kind": (r.get("kind") or "image"),
                     "size": (r.get("size") or "0.92mp").strip()})
    return {
        "size": (req.get("size") or "").strip(),
        "frames": str(req.get("frames") or "").strip(),
        "seed": str(req.get("seed") or "42"),
        "audio": (req.get("audio") or "none").strip(),
        "refsize": (req.get("refsize") or "").strip(),
        "ckpt": (req.get("ckpt") or CKPT_DEFAULT).strip(),
        "lora_mode": (req.get("lora_mode") or "pika").strip(),
        "mystic": str(req.get("mystic") if req.get("mystic") is not None else 0.35),
        "turbo": str(req.get("turbo") if req.get("turbo") is not None else 1.0),
        "extra": (req.get("extra") or "").strip(),
        "upscale": bool(req.get("upscale", True)),
        "adv_mode": (req.get("adv_mode") or "normal").strip(),
        "adv_guide": (req.get("adv_guide") or "").strip(),
        "adv_face": (req.get("adv_face") or "").strip(),
        "preset": (req.get("preset") or "").strip(),
        "pins": (req.get("pins") or "").strip(),
        "kf_until": str(req.get("kf_until") or "").strip(),
        "canvas": (req.get("canvas") or "").strip(),
        "mask": (req.get("mask") or "").strip(),
        "mask_grow": str(req.get("mask_grow") or "").strip(),
        "mask_feather": str(req.get("mask_feather") or "").strip(),
        "mask_invert": bool(req.get("mask_invert")),
        "denoise": str(req.get("denoise") or "").strip(),
        "facefix": bool(req.get("facefix")),
        "gpu_limit": str(req.get("gpu_limit") or "").strip(),
        "refmod": (req.get("refmod") or "").strip(),
        "prompt_file": prompt_file,
        "first_frame": _frame_obj(req.get("first_frame")),
        "last_frame": _frame_obj(req.get("last_frame")),
        "refs": refs,
    }


def _guess_refs_from_media(jid):
    """老任务没有存素材路径：按上传文件名里的 HHMMSS 猜同批素材"""
    m = re.match(r"(\d{8})_(\d{6})", jid or "")
    if not m:
        return []
    jsec = int(m.group(2)[:2]) * 3600 + int(m.group(2)[2:4]) * 60 + int(m.group(2)[4:6])
    cands = []
    try:
        for fn in os.listdir(MEDIA_DIR):
            mm = re.match(r"(\d{6})_", fn)
            if not mm:
                continue
            t = mm.group(1)
            fsec = int(t[:2]) * 3600 + int(t[2:4]) * 60 + int(t[4:6])
            d = jsec - fsec
            if -10 <= d <= 1800:
                cands.append((fsec, fn))
    except Exception:
        return []
    if not cands:
        return []
    newest = max(cands)[0]
    out = []
    for fsec, fn in sorted(cands, reverse=True):
        if newest - fsec > 240:
            continue
        fp = os.path.join(MEDIA_DIR, fn)
        low = fn.lower()
        if low.endswith((".mp4", ".mov", ".webm", ".mkv", ".avi")):
            kind = "video"
        elif low.endswith((".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma")):
            kind = "audio"
        else:
            kind = "image"
        out.append({"path": fp, "name": fn, "kind": kind,
                    "size": "0.92mp", "url": "/media/" + urllib.parse.quote(fn)})
    return out


def _read_text(path, limit=40000):
    try:
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()[:limit]
    except Exception:
        pass
    return ""


def recall_job(jid):
    """返回一条任务可复用的参数与素材；新任务走索引，老任务从日志+素材名推断"""
    items = load_index()
    it = next((x for x in items if x.get("id") == jid), None)
    logf = (it or {}).get("log") or os.path.join(JOBS_DIR, jid + ".log")
    if logf and not os.path.exists(logf) and not (it or {}).get("out"):
        return {"err": "找不到这条任务的记录"}

    params = dict((it or {}).get("params") or {})
    guess = False
    txt = _read_text(logf, 200000)

    if not params:
        guess = True
        label = (it or {}).get("label") or ""
        size = (it or {}).get("size") or ""
        frames = str((it or {}).get("frames") or "")
        seed = "42"
        m = re.search(r"(\d+|auto)\s*帧\s*·\s*(\d+x\d+|auto)\s*·\s*seed\s*(\d+)", label)
        if m:
            frames, size, seed = m.group(1), m.group(2), m.group(3)
        ck = re.search(r"weights\s+([^\s|]+)\s*\|", txt)
        myst = re.search(r"MysticXXX_MMH3-V1\s+([\d.]+)", txt)
        turb = re.search(r"minimax_h3_turbo_v4_step600_ema_pruned_comfyui\s+([\d.]+)", txt)
        snd = re.search(r"sound_ms=([\d.]+)", txt)
        params = {
            "size": "" if size in ("", "auto") else size,
            "frames": "" if frames in ("", "auto") else frames,
            "seed": seed,
            "audio": "generate" if (snd and float(snd.group(1)) > 0) else "none",
            "refsize": "0.92mp",
            "ckpt": ck.group(1) if ck else CKPT_DEFAULT,
            "lora_mode": ("both" if ("pika_h3_flex_ref2va" in txt and "MysticXXX" in txt)
                          else "pika" if "pika_h3_flex_ref2va" in txt else "mystic"),
            "mystic": myst.group(1) if myst else "0.35",
            "turbo": turb.group(1) if turb else "1.0",
            "extra": "",
            "upscale": bool((it or {}).get("upscale", True)),
            "prompt_file": os.path.join(JOBS_DIR, jid + "_prompt.txt"),
            "refs": [],
        }

    pfile = params.get("prompt_file") or os.path.join(JOBS_DIR, jid + "_prompt.txt")
    prompt = _read_text(pfile)

    refs = params.get("refs") or []
    if not refs:
        refs = _guess_refs_from_media(jid)
        if refs:
            guess = True

    for r in refs:
        if not r.get("url"):
            r["url"] = "/media/" + urllib.parse.quote(os.path.basename(r.get("path") or r.get("name") or ""))

    return {
        "id": jid,
        "prompt": prompt,
        "size": params.get("size", ""),
        "frames": params.get("frames", ""),
        "seed": params.get("seed", "42"),
        "audio": params.get("audio", "none"),
        "refsize": params.get("refsize", "0.92mp"),
        "ckpt": params.get("ckpt", CKPT_DEFAULT),
        "lora_mode": params.get("lora_mode") or "mystic",
        "mystic": params.get("mystic", "0.35"),
        "turbo": params.get("turbo", "1.0"),
        "extra": params.get("extra", ""),
        "upscale": bool(params.get("upscale", True)),
        "adv_mode": params.get("adv_mode") or "normal",
        "adv_guide": _frame_obj(params.get("adv_guide")),
        "adv_face": _frame_obj(params.get("adv_face")),
        "preset": params.get("preset") or "",
        "pins": params.get("pins") or "",
        "kf_until": params.get("kf_until") or "",
        "canvas": _frame_obj(params.get("canvas")),
        "mask": _frame_obj(params.get("mask")),
        "mask_grow": params.get("mask_grow") or "",
        "mask_feather": params.get("mask_feather") or "",
        "mask_invert": bool(params.get("mask_invert")),
        "denoise": params.get("denoise") or "",
        "facefix": bool(params.get("facefix")),
        "gpu_limit": params.get("gpu_limit") or "",
        "refmod": params.get("refmod") or "",
        "first_frame": params.get("first_frame") or None,
        "last_frame": params.get("last_frame") or None,
        "refs": refs,
        "guess": guess,
    }


def sheet_prompt_path():
    """最新一版四视图模板：prompt_sheet_4view_v<N>.txt 里 N 最大的那个"""
    try:
        best, bn = None, -1
        for f in os.listdir(SHEET_DIR):
            m = re.match(r"prompt_sheet_4view_v(\d+)\.txt$", f)
            if m and int(m.group(1)) > bn:
                bn, best = int(m.group(1)), os.path.join(SHEET_DIR, f)
        if best:
            return best
    except Exception:
        pass
    return SHEET_PROMPT


def make_sheet(mp4, out_png):
    """四视图设定片 -> 抽四镜中间帧 -> 2x2 拼成人物设定表"""
    fp = os.path.join(os.path.dirname(FFMPEG), "ffprobe.exe")
    try:
        r = subprocess.run([fp, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", mp4],
                           capture_output=True, creationflags=0x08000000)
        dur = float((r.stdout or b"0").decode().strip() or 0)
    except Exception:
        dur = 0
    if dur <= 0:
        return None
    frames = []
    for i in range(4):
        t = dur * (2 * i + 1) / 8.0
        f = os.path.splitext(out_png)[0] + "_f%d.png" % i
        r = subprocess.run([FFMPEG, "-y", "-v", "error", "-ss", "%.3f" % t, "-i", mp4,
                            "-frames:v", "1", f], capture_output=True, creationflags=0x08000000)
        if r.returncode != 0 or not os.path.exists(f):
            return None
        frames.append(f)
    r = subprocess.run([FFMPEG, "-y", "-v", "error",
                        "-i", frames[0], "-i", frames[1], "-i", frames[2], "-i", frames[3],
                        "-filter_complex",
                        "[0:v][1:v]hstack=inputs=2[a];[2:v][3:v]hstack=inputs=2[b];[a][b]vstack=inputs=2",
                        out_png], capture_output=True, creationflags=0x08000000)
    return out_png if (r.returncode == 0 and os.path.exists(out_png)) else None


def run_job(cmd, jid, outp):
    logf = JOB.get("logfile") or os.path.join(JOBS_DIR, jid + ".log")
    JOB.update(status="loading", started=JOB.get("started") or time.time(),
               cmd=" ".join(cmd), out=outp)
    logline("[%s] 启动 tela render，任务 %s" % (ts(), jid), to_file=False)
    logline("[%s] 输出目标: %s" % (ts(), outp), to_file=False)
    try:
        # 输出直接写日志文件：画布服务重启也不影响正在跑的任务
        lf = open(logf, "w", encoding="utf-8", errors="replace")
        p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, cwd=BASE, creationflags=0x08000000)
    except Exception as e:
        logline("[%s] 启动失败: %r" % (ts(), e))
        JOB.update(status="error", code=-1, ended=time.time())
        index_update(jid, status="error", ended=time.time(), code=-1)
        return

    with LOCK:
        JOB["pid"] = p.pid

    def tail():
        pos = 0
        rest = b""
        while True:
            alive = p.poll() is None
            data = b""
            try:
                with open(logf, "rb") as f:
                    f.seek(pos)
                    data = f.read()
                    pos += len(data)
            except Exception:
                pass
            rest += data
            if b"\n" in rest:
                parts = rest.split(b"\n")
                rest = parts.pop()
                for raw in parts:
                    s = raw.decode("utf-8", "replace").rstrip()
                    if not s:
                        continue
                    logline(s, to_file=False)
                    low = s.lower()
                    if ("dit_stream" in low or "stages prompt_ms" in low or "sample" in low) and JOB["status"] == "loading":
                        JOB["status"] = "running"
            if not alive and not data:
                break
            time.sleep(0.4)

        if rest:
            for raw in rest.split(b"\n"):
                s = raw.decode("utf-8", "replace").rstrip()
                if s:
                    logline(s, to_file=False)

        try:
            lf.flush()
            lf.close()
        except Exception:
            pass
        code = p.wait()
        with LOCK:
            JOB.update(status="done" if code == 0 else "error", code=code, ended=time.time())
            JOB.pop("pid", None)
        logline("[%s] 进程结束，返回码 %s" % (ts(), code))
        index_update(jid, status=("done" if code == 0 else "error"), ended=time.time(), code=code)
        if os.path.exists(outp):
            sz = os.path.getsize(outp)
            with LOCK:
                JOB["media"] = [{"url": "/out/" + urllib.parse.quote(os.path.basename(outp)),
                                 "name": os.path.basename(outp), "size": sz}]
            logline("[%s] 成片已生成: %s (%.1f MB)" % (ts(), outp, sz / 1048576.0))
            if JOB.get("upscale"):
                up = os.path.splitext(outp)[0] + "_2x.mp4"
                logline("[%s] 2x 超分中（lanczos 纯插值）…" % ts(), to_file=False)
                try:
                    r2 = subprocess.run([FFMPEG, "-y", "-i", outp,
                                         "-vf", "scale=iw*2:ih*2:flags=lanczos",
                                         "-c:v", "libx264", "-crf", "16", "-preset", "medium",
                                         "-pix_fmt", "yuv420p", "-movflags", "+faststart", up],
                                        capture_output=True, creationflags=0x08000000)
                    if r2.returncode == 0 and os.path.exists(up):
                        uz = os.path.getsize(up)
                        with LOCK:
                            JOB["media"].append({"url": "/out/" + urllib.parse.quote(os.path.basename(up)),
                                                 "name": os.path.basename(up), "size": uz})
                        logline("[%s] 2x 成片: %s (%.1f MB)" % (ts(), up, uz / 1048576.0), to_file=False)
                        index_update(jid, out2x=up)
                    else:
                        tail = (r2.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
                        logline("[%s] 2x 超分失败: %s" % (ts(), " / ".join(tail)), to_file=False)
                except Exception as e:
                    logline("[%s] 2x 超分异常: %r" % (ts(), e), to_file=False)
            if JOB.get("sheet"):
                sp = os.path.join(OUT_DIR, os.path.basename(outp)[:-4] + "_sheet.png")
                logline("[%s] 拼四视图：抽四镜中间帧 → 2x2 …" % ts(), to_file=False)
                got = make_sheet(outp, sp)
                if got:
                    sz2 = os.path.getsize(got)
                    with LOCK:
                        JOB["media"].append({"url": "/out/" + urllib.parse.quote(os.path.basename(got)),
                                             "name": os.path.basename(got), "size": sz2})
                    logline("[%s] 四视图: %s (%.1f MB)" % (ts(), got, sz2 / 1048576.0), to_file=False)
                    index_update(jid, sheet=got)
                else:
                    logline("[%s] 四视图拼图失败" % ts(), to_file=False)
        else:
            logline("[%s] 未找到输出文件，见上方报错" % ts())

    threading.Thread(target=tail, daemon=True).start()


def cancel_job():
    with LOCK:
        pid = JOB.get("pid")
    if pid:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, creationflags=0x08000000)
        logline("[%s] 已发送中断命令 (PID %s)" % (ts(), pid))
        return "已中断（PID %s）" % pid
    if tela_running():
        subprocess.run(["taskkill", "/F", "/T", "/IM", "tela.exe"],
                       capture_output=True, creationflags=0x08000000)
        logline("[%s] 已结束外部 tela 进程" % ts())
        return "已结束外部 tela 进程"
    return "没有正在运行的任务"


PAGE_PATH = os.path.join(UI_DIR, "page.html")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _file(self, path):
        if not os.path.exists(path):
            return self._send(404, json.dumps({"err": "not found"}))
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        total = os.path.getsize(path)
        start, end, code = 0, total - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), total - 1)
                code = 206
        ln = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(ln))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = ln
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except Exception:
                    return
                left -= len(chunk)

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            p, q = u.path, urllib.parse.parse_qs(u.query)
            if p == "/":
                with open(PAGE_PATH, "r", encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if p == "/api/status":
                with LOCK:
                    d = dict(JOB)
                    d["lines"] = JOB["lines"][-260:]
                    d["elapsed"] = ((JOB.get("ended") or time.time()) - JOB["started"]) if JOB.get("started") else 0
                    d.pop("pid", None)
                d["est"] = estimate_seconds(JOB.get("frames"), JOB.get("mp"))
                if d["status"] == "idle" and tela_running():
                    d["status"] = "running"
                    d["label"] = "检测到 tela.exe 在跑（本页未跟踪的任务）"
                    d["external"] = True
                return self._send(200, json.dumps(d, ensure_ascii=False))
            if p == "/api/gpu":
                return self._send(200, json.dumps(gpu_stat(), ensure_ascii=False))
            if p == "/api/sheetprompt":
                txt = ""
                src = sheet_prompt_path()
                if os.path.exists(src):
                    with open(src, "r", encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                return self._send(200, json.dumps({"prompt": txt, "file": src,
                                                   "frames": "56", "size": "736x1312"},
                                                  ensure_ascii=False))
            if p == "/api/jobs":
                items = reconcile_index(sync_index_from_disk())
                return self._send(200, json.dumps({"items": list(reversed(items))}, ensure_ascii=False))
            if p == "/api/recall":
                jid = (q.get("id") or [""])[0]
                if not jid:
                    return self._send(400, json.dumps({"err": "缺少任务 id"}, ensure_ascii=False))
                return self._send(200, json.dumps(recall_job(jid), ensure_ascii=False))
            if p == "/api/log":
                jid = (q.get("id") or [""])[0]
                fp = os.path.join(JOBS_DIR, jid + ".log")
                txt = ""
                if os.path.exists(fp):
                    with open(fp, "r", encoding="utf-8", errors="replace") as f:
                        txt = f.read()[-400000:]
                return self._send(200, json.dumps({"log": txt}, ensure_ascii=False))
            if p == "/api/outputs":
                items = []
                cand = []
                for root, dirs, files in os.walk(OUT_DIR):
                    dirs[:] = [d for d in dirs if d != "_archive"]
                    for f in files:
                        if f.lower().endswith((".mp4", ".png")):
                            fp = os.path.join(root, f)
                            cand.append((os.path.getmtime(fp), fp, f))
                cand.sort(key=lambda t: -t[0])
                for mt, fp, f in cand:
                    rel = os.path.relpath(fp, OUT_DIR).replace("\\", "/")
                    items.append({"name": rel, "url": "/out/" + urllib.parse.quote(rel),
                                  "kind": ("image" if f.lower().endswith(".png") else "video"),
                                  "size": os.path.getsize(fp), "mtime": mt})
                    if len(items) >= 40:
                        break
                return self._send(200, json.dumps({"items": items}, ensure_ascii=False))
            if p.startswith("/media/"):
                return self._file(os.path.join(MEDIA_DIR, os.path.basename(urllib.parse.unquote(p[7:]))))
            if p.startswith("/out/"):
                rel = urllib.parse.unquote(p[5:]).replace("\\", "/")
                if ".." in rel or rel.startswith("/"):
                    return self._send(404, json.dumps({"err": "bad path"}))
                parts = [x for x in rel.split("/") if x]
                return self._file(os.path.join(OUT_DIR, *parts))
            return self._send(404, json.dumps({"err": "no route"}))
        except Exception:
            return self._send(500, json.dumps({"err": traceback.format_exc()}))

    def do_POST(self):
        try:
            u = urllib.parse.urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8") or "{}")

            if u.path == "/api/upload":
                import base64
                name = os.path.basename(req.get("name") or "ref.bin")
                safe = re.sub(r"[^\w.\-]+", "_", name)
                data = base64.b64decode(req.get("data") or "")
                ext = os.path.splitext(safe)[1].lower()
                if not re.fullmatch(r"\.[a-z0-9]{1,6}", ext):
                    ext = ".bin"
                # 磁盘文件名只用 ASCII：tela 传中文路径会找不到文件
                import hashlib
                fn = datetime.now().strftime("%H%M%S_") + hashlib.md5(data).hexdigest()[:8] + ext
                fp = os.path.join(MEDIA_DIR, fn)
                with open(fp, "wb") as f:
                    f.write(data)
                low = safe.lower()
                if low.endswith((".mp4", ".mov", ".webm", ".mkv", ".avi", ".gif")):
                    kind = "video"
                elif low.endswith((".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma")):
                    kind = "audio"
                else:
                    kind = "image"
                return self._send(200, json.dumps({"path": fp, "name": safe, "kind": kind,
                                                   "url": "/media/" + urllib.parse.quote(fn),
                                                   "size": os.path.getsize(fp)}, ensure_ascii=False))

            if u.path == "/api/run":
                with LOCK:
                    busy = JOB["status"] in ("loading", "running")
                if busy or tela_running():
                    return self._send(409, json.dumps({"err": "已有任务在跑（GPU 被占用），先停止或等它结束"}, ensure_ascii=False))
                if not (req.get("prompt") or "").strip():
                    return self._send(400, json.dumps({"err": "提示词不能为空"}, ensure_ascii=False))
                cmd, jid, outp, pf = build_cmd(req)
                size = (req.get("size") or "").strip()
                frames = (req.get("frames") or "").strip()
                mp = parse_mp(size) if size and size != "auto" else None
                _lm = (req.get("lora_mode") or "pika").strip().lower()
                _ltag = {"pika": "pika", "mystic": "Mystic", "both": "pika+Mystic"}.get(_lm, "pika")
                label = "%s 帧 · %s · seed %s · %s" % (frames or "auto", size or "auto",
                                                       req.get("seed") or 42, _ltag)
                logf = os.path.join(JOBS_DIR, jid + ".log")
                with LOCK:
                    JOB.clear()
                    JOB.update(id=jid, status="loading", started=time.time(), ended=None, out=outp,
                               code=None, logfile=logf, lines=[], media=[],
                               frames=int(frames) if frames.isdigit() else None,
                               size=size, mp=mp, label=label,
                               upscale=bool(req.get("upscale", True)),
                               sheet=bool(req.get("sheet", False)))
                    jframes, jmp = JOB["frames"], JOB["mp"]
                index_upsert({"id": jid, "started": time.time(), "ended": None, "status": "loading",
                              "label": label, "frames": jframes, "size": size, "mp": jmp,
                              "out": outp, "log": logf, "code": None,
                              "refs": len(req.get("refs") or []),
                              "upscale": bool(req.get("upscale", True)),
                              "sheet": bool(req.get("sheet", False)),
                              "params": collect_params(req, pf)})
                threading.Thread(target=run_job, args=(cmd, jid, outp), daemon=True).start()
                return self._send(200, json.dumps({"ok": True, "job": jid, "cmd": " ".join(cmd),
                                                   "est": estimate_seconds(jframes, jmp)},
                                                  ensure_ascii=False))

            if u.path == "/api/cancel":
                return self._send(200, json.dumps({"msg": cancel_job()}, ensure_ascii=False))

            if u.path == "/api/freevram":
                return self._send(200, json.dumps({"msgs": free_vram(), "gpu": gpu_stat()}, ensure_ascii=False))

            return self._send(404, json.dumps({"err": "no route"}))
        except ValueError as e:
            return self._send(400, json.dumps({"err": str(e)}, ensure_ascii=False))
        except Exception:
            return self._send(500, json.dumps({"err": traceback.format_exc()}, ensure_ascii=False))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        sync_index_from_disk()
    except Exception:
        pass
    print("TELA 画布: http://%s:%d" % (HOST, PORT))
    srv = ThreadingHTTPServer((HOST, PORT), H)
    threading.Timer(1.2, lambda: webbrowser.open("http://%s:%d" % (HOST, PORT))).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
