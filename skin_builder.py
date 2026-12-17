# -*- coding: utf-8 -*-
"""
酒鬼女神的酒诡 —— 丢图片自动生成皮肤

用法（把图片拖到 生成皮肤.bat 上，或命令行）：
    python 皮肤生成器.py 生成 <图片> [整套|仅角色|仅贴图]
    python 皮肤生成器.py 卸载
    python 皮肤生成器.py 状态

逻辑：
    主界面那个粉发女主是绿幕视频（Content/Bacchus/Movie/Fam/*.mp4），
    其余立绘/结局图是贴图（Character/Fam，183 张）。
    视频：把图片填进她的剪影（保留绿幕），重编码后写回游戏自己的 .pak。
    贴图：图片填进每张贴图的 alpha 轮廓，打成 zzzz_Skin_P.utoc/.ucas 补丁包。
"""
import os
import sys
import json
import struct
import shutil
import subprocess
import tempfile
import time
import threading
import hashlib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from PIL import Image

if getattr(sys, "frozen", False):
    ROOT = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE = getattr(sys, "_MEIPASS", ROOT)
else:
    ROOT = os.path.dirname(os.path.abspath(__file__))
    BUNDLE = ROOT

WORK = os.path.join(ROOT, "_工作区")
RAW = os.path.join(WORK, "raw", "chunks")
MOVIE = os.path.join(WORK, "movie_src")
TOOLS = os.path.join(BUNDLE, "tools")
if not os.path.isdir(TOOLS):
    TOOLS = os.path.join(WORK, "tools")
TEXCONV = os.path.join(TOOLS, "texconv.exe")
RETOC = os.path.join(TOOLS, "retoc.exe")
REPAK = os.path.join(TOOLS, "repak.exe")
FFMPEG = os.path.join(TOOLS, "ffmpeg.exe")
INDEX = os.path.join(WORK, "tex_index.json")
MANIFEST = os.path.join(WORK, "raw", "manifest.json")
BACKUP = os.path.join(WORK, "backup_pak")
STATE = os.path.join(WORK, "state.json")
PREP = os.path.join(WORK, "prepared")
PREP_MOVIE = os.path.join(PREP, "movie")
SKIN_DIR = os.path.join(ROOT, "皮肤包")
TUNE_PATH = os.path.join(WORK, "tune.json")
TAIL = 28
MOD = "zzzz_Skin_P"
MOUNT = "../../../"
GREEN = (0, 255, 0)
VIDEO_SIZE = (2560, 1440)

TUNE_DEFAULT = {"zoom": 1.0, "ox": 0.0, "oy": 0.0, "mirror": False,
                "hue": 0.0, "sat": 1.0, "bri": 1.0, "con": 1.0, "art": ""}
TUNE = None      # 当前生效的现场调整参数；None 表示原样铺满


def load_tune():
    global TUNE
    try:
        with open(TUNE_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        TUNE = None
        return None
    p = dict(TUNE_DEFAULT)
    for k in TUNE_DEFAULT:
        if k in d:
            p[k] = d[k]
    TUNE = p
    return p


def save_tune(p, md5=""):
    global TUNE
    p = dict(TUNE_DEFAULT, **{k: p.get(k, v) for k, v in TUNE_DEFAULT.items()})
    p["art"] = md5
    os.makedirs(WORK, exist_ok=True)
    with open(TUNE_PATH, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=1)
    TUNE = p
    return p


def _art_key(art):
    return hashlib.md5(art.convert("RGB").resize((64, 64)).tobytes()).hexdigest()


def tune_ok_for(art):
    """调整参数是否属于这张图（换图后自动失效，避免错位）"""
    p = TUNE or load_tune()
    if not p:
        return None
    if p.get("art") and p["art"] != _art_key(art):
        return None
    return p


def _adjust_color(im, p):
    im = im.convert("RGB")
    if p.get("mirror"):
        im = im.transpose(Image.FLIP_LEFT_RIGHT)
    hue, sat = float(p.get("hue", 0)), float(p.get("sat", 1))
    bri, con = float(p.get("bri", 1)), float(p.get("con", 1))
    if abs(hue) > 0.5 or abs(sat - 1) > 0.01:
        import numpy as np
        hsv = np.asarray(im.convert("HSV"), dtype="float32")
        hsv[..., 0] = (hsv[..., 0] + hue / 360.0 * 255.0) % 255.0
        hsv[..., 1] = np.clip(hsv[..., 1] * sat, 0, 255)
        im = Image.fromarray(hsv.astype("uint8"), "HSV").convert("RGB")
    if abs(bri - 1) > 0.01:
        from PIL import ImageEnhance
        im = ImageEnhance.Brightness(im).enhance(bri)
    if abs(con - 1) > 0.01:
        from PIL import ImageEnhance
        im = ImageEnhance.Contrast(im).enhance(con)
    return im


def _fit(im, bw, bh, p, W=None, H=None, cx=None, cy=None):
    """把图按 bw×bh 这个框算缩放，横向居中、**头顶对齐框顶部**；
    实际画在 W×H 画布上（图比框大时会自然溢出，不会出现色块接缝）"""
    W = bw if W is None else W
    H = bh if H is None else H
    cx = bw / 2 if cx is None else cx
    cy = 0 if cy is None else cy
    iw, ih = im.size
    sc = max(bw / iw, bh / ih) * max(0.2, float(p.get("zoom", 1)))
    nw, nh = max(1, int(iw * sc + .5)), max(1, int(ih * sc + .5))
    big = im.resize((nw, nh), Image.LANCZOS)
    bg = im.resize((1, 1), Image.LANCZOS).getpixel((0, 0))
    canvas = Image.new("RGB", (W, H), bg)
    x = int(round(cx - nw / 2 + float(p.get("ox", 0)) * bw))
    oy = float(p.get("oy", 0)) * bh
    y = int(round(cy + oy)) if nh >= bh else int(round(cy + (bh - nh) / 2 + oy))
    canvas.paste(big, (x, y))
    return canvas


def tune_apply(art, w, h, p=None, box=None):
    """把图铺到目标画布；给了 box（剪影外框）就按那个框定缩放和头顶位置"""
    if p is None:
        p = TUNE or {}
    im = _adjust_color(art, p)
    if not box:
        return _fit(im, w, h, p)
    x0, y0, bw, bh = [int(v) for v in box]
    return _fit(im, max(1, bw), max(1, bh), p, W=w, H=h, cx=x0 + bw / 2, cy=y0)

GAME_CANDIDATES = [
    r"C:\steam1.6 2026\steamapps\common\PUKEY_GODDESS_SHOT_TRICK\PUKEY_GODDESS_SHOT_TRICK",
    r"C:\Program Files (x86)\Steam\steamapps\common\PUKEY_GODDESS_SHOT_TRICK\PUKEY_GODDESS_SHOT_TRICK",
    r"C:\Users\15520\Desktop\web\PUKEY_GODDESS_SHOT_TRICK\PUKEY_GODDESS_SHOT_TRICK",
]

FMT2TC = {
    "PF_BC7": ("BC7_UNORM", 16),
    "PF_DXT5": ("BC3_UNORM", 16),
    "PF_DXT1": ("BC1_UNORM", 8),
    "PF_BC5": ("BC5_UNORM", 8),
}


def say(msg=""):
    print(msg, flush=True)


def steam_libraries():
    """从 Steam 的库列表里找所有 steamapps/common"""
    out = []
    vdfs = [
        r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf",
        r"C:\Program Files\Steam\steamapps\libraryfolders.vdf",
        r"D:\Steam\steamapps\libraryfolders.vdf",
        r"D:\SteamLibrary\steamapps\libraryfolders.vdf",
        r"E:\SteamLibrary\steamapps\libraryfolders.vdf",
    ]
    try:
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    p = winreg.QueryValueEx(k, "SteamPath")[0]
                    vdfs.insert(0, os.path.join(p, "steamapps", "libraryfolders.vdf"))
            except OSError:
                pass
    except Exception:
        pass
    for v in vdfs:
        if not os.path.exists(v):
            continue
        try:
            import re
            with open(v, encoding="utf-8", errors="ignore") as f:
                raw = f.read()
            for m in re.finditer(r'"path"\s+"([^"]+)"', raw):
                p = m.group(1).replace("\\\\", "\\")
                g = os.path.join(p, "steamapps", "common",
                                 "PUKEY_GODDESS_SHOT_TRICK", "PUKEY_GODDESS_SHOT_TRICK")
                if os.path.isdir(g) and g not in out:
                    out.append(g)
        except Exception:
            continue
    return out


def find_game():
    st = load_state()
    g = st.get("game")
    if g and os.path.isdir(os.path.join(g, "Content", "Paks")):
        return g
    for cand in steam_libraries() + GAME_CANDIDATES:
        if os.path.isdir(os.path.join(cand, "Content", "Paks")):
            st["game"] = cand
            save_state(st)
            return cand
    say("没有自动找到游戏目录。")
    say("请输入游戏根目录（里面能看到 Content、Binaries 这两个文件夹），直接回车放弃：")
    try:
        p = input("游戏路径：").strip().strip('"')
    except EOFError:
        p = ""
    if p and os.path.isdir(os.path.join(p, "Content", "Paks")):
        st["game"] = p
        save_state(st)
        return p
    say("路径不对，找不到 Content\\Paks。")
    sys.exit(1)


def pak_path(game):
    for f in os.listdir(os.path.join(game, "Content", "Paks")):
        if f.endswith("-Windows.pak"):
            return os.path.join(game, "Content", "Paks", f)
    say("找不到游戏主 .pak")
    sys.exit(1)


def load_json(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def ensure_tools():
    miss = [p for p in (TEXCONV, RETOC, REPAK, FFMPEG) if not os.path.exists(p)]
    if miss:
        say("缺少工具，请确认 _工作区\\tools 目录完整：")
        for m in miss:
            say("  " + m)
        sys.exit(1)


def ensure_cache(game):
    """首次运行时解包，之后走缓存"""
    global MOVIE
    st = load_state()
    cur = pak_sig(pak_path(game))
    if st.get("cache_from") and st["cache_from"] != cur:
        say("游戏 pak 变了（可能是游戏更新），重新解包缓存…")
        shutil.rmtree(os.path.join(WORK, "raw"), ignore_errors=True)
        shutil.rmtree(MOVIE, ignore_errors=True)
        if os.path.exists(INDEX):
            os.remove(INDEX)
        st.pop("cache_from", None)
        save_state(st)
        st = load_state()

    if not os.path.isdir(RAW) or len(os.listdir(RAW)) < 100:
        say("解包游戏贴图（约 1 分钟，只需一次）…")
        paks = os.path.join(game, "Content", "Paks")
        utoc = next((os.path.join(paks, f) for f in os.listdir(paks)
                     if f.endswith("-Windows.utoc")), None)
        shutil.rmtree(os.path.join(WORK, "raw"), ignore_errors=True)
        os.makedirs(WORK, exist_ok=True)
        r = subprocess.run([RETOC, "unpack-raw", "--mount-folder", paks, utoc,
                            os.path.join(WORK, "raw")], capture_output=True, text=True)
        if r.returncode != 0:
            say(r.stderr[-400:])
            sys.exit(1)
    if not os.path.exists(INDEX):
        build_index()

    if not os.path.isdir(MOVIE) or not os.path.isdir(
            os.path.join(MOVIE, "PUKEY_GODDESS_SHOT_TRICK")):
        say("解包游戏视频（约 30 秒）…")
        src = pak_path(game)
        bak = os.path.join(BACKUP, os.path.basename(src))
        if st.get("patched") == cur and os.path.exists(bak):
            src = bak
        shutil.rmtree(MOVIE, ignore_errors=True)
        r = subprocess.run([REPAK, "unpack", "-q", "-o", MOVIE, src],
                           capture_output=True, text=True)
        if r.returncode != 0:
            say(r.stderr[-400:])
            sys.exit(1)

    st = load_state()
    if not st.get("cache_from"):
        st["cache_from"] = cur if cur != load_state().get("patched") else None
        save_state(st)


def pak_sig(p):
    s = os.stat(p)
    return [s.st_size, int(s.st_mtime)]


def load_state():
    if os.path.exists(STATE):
        try:
            return load_json(STATE)
        except Exception:
            return {}
    return {}


def save_state(d):
    os.makedirs(WORK, exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)


def build_index():
    say("正在建立贴图索引…")
    man = load_json(MANIFEST)
    idx = {}
    for cid, rel in man["chunk_paths"].items():
        p = os.path.join(RAW, cid)
        if not os.path.exists(p):
            continue
        n = os.path.getsize(p)
        if n < 600:
            continue
        with open(p, "rb") as f:
            head = f.read(256)
            f.seek(n - 28)
            tail = f.read(28)
        if tail[-4:] != bytes.fromhex("c1832a9e"):
            continue
        w, h, one = struct.unpack("<iii", tail[:12])
        if not (0 < w <= 8192 and 0 < h <= 8192) or one != 1:
            continue
        fmt = next((k for k in FMT2TC if k.encode() in head), None)
        if not fmt:
            continue
        if n - TAIL - need_of(w, h, fmt) < 0:
            continue
        idx[cid] = {"path": rel, "w": w, "h": h, "fmt": fmt}
    with open(INDEX, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False)
    say(f"索引完成：{len(idx)} 张贴图")


# ---------------- 贴图部分 ----------------

def need_of(w, h, fmt):
    return ((w + 3) // 4) * ((h + 3) // 4) * FMT2TC[fmt][1]


def cover_plain(im, w, h):
    iw, ih = im.size
    sc = max(w / iw, h / ih)
    nw, nh = max(1, int(iw * sc + .5)), max(1, int(ih * sc + .5))
    im = im.resize((nw, nh), Image.LANCZOS)
    x, y = (nw - w) // 2, (nh - h) // 2
    return im.crop((x, y, x + w, y + h))


def cover(im, w, h):
    return tune_apply(im, w, h)


def decode_alpha(cid, v):
    w, h, fmt = v["w"], v["h"], v["fmt"]
    if fmt not in ("PF_DXT5", "PF_BC7"):
        return None
    need = need_of(w, h, fmt)
    data = open(os.path.join(RAW, cid), "rb").read()
    st = len(data) - TAIL - need
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<I", hdr, 8, 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000)
    struct.pack_into("<I", hdr, 12, h)
    struct.pack_into("<I", hdr, 16, w)
    struct.pack_into("<I", hdr, 20, need)
    struct.pack_into("<I", hdr, 28, 1)
    struct.pack_into("<I", hdr, 76, 32)
    struct.pack_into("<I", hdr, 80, 0x4)
    hdr[84:88] = b"DX10"
    struct.pack_into("<I", hdr, 88, 0x1000)
    dxgi = 77 if fmt == "PF_DXT5" else 98
    fd, tmp = tempfile.mkstemp(suffix=".dds", prefix="skA_")
    os.close(fd)
    try:
        with open(tmp, "wb") as f:
            f.write(bytes(hdr) + struct.pack("<IIIII", dxgi, 3, 0, 1, 0) + data[st:st + need])
        with Image.open(tmp) as im:
            im.load()
            return im.split()[-1].copy()
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def encode(im, w, h, fmt, tmpdir):
    src = os.path.join(tmpdir, "src.png")
    im.save(src)
    out = os.path.join(tmpdir, "enc")
    os.makedirs(out, exist_ok=True)
    r = subprocess.run([TEXCONV, "-f", FMT2TC[fmt][0], "-m", "1", "-y", "-o", out, src],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-200:])
    blob = open(os.path.join(out, "src.dds"), "rb").read()
    px = blob[148 if blob[84:88] == b"DX10" else 128:]
    if len(px) != need_of(w, h, fmt):
        raise RuntimeError("编码尺寸不符")
    return px


def make_chunk(cid, v, art):
    w, h, fmt = v["w"], v["h"], v["fmt"]
    need = need_of(w, h, fmt)
    orig = open(os.path.join(RAW, cid), "rb").read()
    st = len(orig) - TAIL - need
    tmp = tempfile.mkdtemp(prefix="sk_", dir=WORK)
    try:
        a = decode_alpha(cid, v) if fmt in ("PF_DXT5", "PF_BC7") else None
        box = a.getbbox() if a is not None else None
        body = tune_apply(art, w, h, None, box).convert("RGBA")
        if a is not None:
            body.putalpha(a)
        px = encode(body, w, h, fmt, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    new = bytearray(orig)
    new[st:st + need] = px
    return bytes(new)


def pick_textures():
    idx = load_json(INDEX)
    return {c: v for c, v in idx.items() if "/Character/Fam/" in v["path"]}


def build_textures(art, game, progress=True):
    fam = pick_textures()
    man = load_json(MANIFEST)
    pkg = tempfile.mkdtemp(prefix="skinpkg_", dir=WORK)
    os.makedirs(os.path.join(pkg, "chunks"))
    chunks = {}
    done = [0]
    t0 = time.time()

    def job(it):
        cid, v = it
        try:
            chunks[cid] = make_chunk(cid, v, art)
        except Exception:
            pass
        done[0] += 1
        if progress:
            print(f"\r  贴图 {done[0]}/{len(fam)}  {time.time() - t0:5.0f}s", end="", flush=True)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(job, list(fam.items())))
    if progress:
        print()

    for cid, data in chunks.items():
        with open(os.path.join(pkg, "chunks", cid), "wb") as f:
            f.write(data)
    with open(os.path.join(pkg, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"version": man["version"], "mount_point": man["mount_point"],
                   "chunk_paths": {c: man["chunk_paths"][c] for c in chunks}},
                  f, ensure_ascii=False)

    out = tempfile.mkdtemp(prefix="skinout_", dir=WORK)
    utoc = os.path.join(out, MOD + ".utoc")
    r = subprocess.run([RETOC, "pack-raw", pkg, utoc], capture_output=True, text=True)
    shutil.rmtree(pkg, ignore_errors=True)
    if r.returncode != 0:
        raise RuntimeError("打包失败：" + r.stderr[-300:])
    ucas = os.path.join(out, MOD + ".ucas")

    pakdir = os.path.join(out, "pak")
    os.makedirs(pakdir, exist_ok=True)
    open(os.path.join(pakdir, "marker.txt"), "w").write("skin mod")
    pak = os.path.join(out, MOD + ".pak")
    r = subprocess.run([REPAK, "pack", "--version", "V11", "-m", MOUNT, pakdir, pak],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("pak 生成失败：" + r.stderr[-300:])

    paks = os.path.join(game, "Content", "Paks")
    for ext, src in (("utoc", utoc), ("ucas", ucas), ("pak", pak)):
        shutil.copy(src, os.path.join(paks, f"{MOD}.{ext}"))
    shutil.rmtree(out, ignore_errors=True)
    return len(chunks)


# ---------------- 视频部分 ----------------

def probe(f):
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", f], capture_output=True, text=True)
    dur, fps, w, h = 2.0, 24, VIDEO_SIZE[0], VIDEO_SIZE[1]
    for line in r.stderr.splitlines():
        if "Duration:" in line:
            hh, mm, ss = line.split("Duration:")[1].split(",")[0].strip().split(":")
            dur = int(hh) * 3600 + int(mm) * 60 + float(ss)
        elif "Video:" in line:
            import re
            m = re.search(r"(\d{3,4})x(\d{3,4})", line)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
            m = re.search(r"([\d.]+) fps", line)
            if m:
                fps = float(m.group(1))
    return dur, max(1, int(round(fps))), w, h


def subject_box(src, w, h, samples=5):
    """采样若干帧，取她本人（非绿）外框的中位数 —— 每段动画都用同一个框，头就不会乱跑"""
    import numpy as np
    sw = 320
    sh = max(2, int(round(h * sw / w / 2)) * 2)
    dur = probe(src)[0]
    boxes = []
    for i in range(samples):
        t = dur * (0.15 + 0.7 * i / max(1, samples - 1))
        r = subprocess.run([FFMPEG, "-v", "error", "-ss", f"{t:.2f}", "-i", src,
                            "-vframes", "1", "-vf", f"scale={sw}:{sh}", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], capture_output=True)
        if len(r.stdout) < sw * sh * 3:
            continue
        fr = np.frombuffer(r.stdout, dtype="uint8").reshape(sh, sw, 3).astype("int16")
        # 绿幕是背景，主体是“不怎么绿”的那块
        m = (fr[..., 1] - np.maximum(fr[..., 0], fr[..., 2])) < 15
        if m.mean() < 0.01 or m.mean() > 0.985:
            continue
        # 用行/列投影去掉零星噪点（字幕、火花、脏角），只留主体那一块
        cs = m.sum(0).astype("float32")
        rs = m.sum(1).astype("float32")
        if cs.max() < 2 or rs.max() < 2:
            continue
        xs = np.where(cs > cs.max() * 0.12)[0]
        ys = np.where(rs > rs.max() * 0.12)[0]
        if not len(xs) or not len(ys):
            continue
        boxes.append((xs.min(), ys.min(), xs.max() + 1, ys.max() + 1))
    if len(boxes) < 2:
        return None
    arr = np.array(boxes, dtype="float32")
    med = np.median(arr, axis=0)
    uni = np.array([arr[:, 0].min(), arr[:, 1].min(), arr[:, 2].max(), arr[:, 3].max()],
                   dtype="float32")
    # 用并集兜住所有帧（避免有人伸手/跳起时露边），但别让镜头乱移把框撑成整屏
    mw, mh = med[2] - med[0], med[3] - med[1]
    lim_w, lim_h = max(mw * 1.8, 8), max(mh * 1.8, 8)
    ucx, ucy = (uni[0] + uni[2]) / 2, (uni[1] + uni[3]) / 2
    fin = np.array([max(uni[0], ucx - lim_w / 2), max(uni[1], ucy - lim_h / 2),
                    min(uni[2], ucx + lim_w / 2), min(uni[3], ucy + lim_h / 2)], dtype="float32")
    fin = np.array([min(fin[0], med[0]), min(fin[1], med[1]),
                    max(fin[2], med[2]), max(fin[3], med[3])], dtype="float32")
    arr = fin
    sx, sy = w / sw, h / sh
    x0, y0, x1, y1 = arr[0] * sx, arr[1] * sy, arr[2] * sx, arr[3] * sy
    pad = 0.01 * w
    x0, x1 = max(0, x0 - pad), min(w, x1 + pad)
    y0 = max(0, y0 - pad)
    return (int(x0), int(y0), int(x1 - x0), int(min(h, y1 + pad) - y0))


def fill_video(src, dst, art):
    """把图片填进角色剪影，背景保持纯绿（游戏靠绿幕抠像）"""
    dur, fps, w, h = probe(src)
    n = max(1, int(round(dur * fps)))
    import numpy as np
    box = subject_box(src, w, h)
    arr = np.asarray(tune_apply(art, w, h, None, box).convert("RGB"), dtype="float32")
    green = np.array(GREEN, dtype="float32")
    frame_bytes = w * h * 3
    dec = subprocess.Popen([FFMPEG, "-v", "error", "-i", src, "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
    enc = subprocess.Popen([FFMPEG, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
                            "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                            "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-an", dst],
                           stdin=subprocess.PIPE)
    cnt = 0
    while cnt < n:
        raw = dec.stdout.read(frame_bytes)
        if len(raw) < frame_bytes:
            break
        fr = np.frombuffer(raw, dtype="uint8").reshape(h, w, 3).astype("float32")
        g = fr[..., 1]
        mx = fr[..., 0]
        b = fr[..., 2]
        np.maximum(mx, b, out=mx)
        a = np.clip((g - mx - 15.0) / 50.0, 0.0, 1.0)[..., None]
        out = arr * (1 - a) + green * a
        enc.stdin.write(out.astype("uint8").tobytes())
        cnt += 1
    dec.stdout.close()
    dec.wait()
    enc.stdin.close()
    enc.wait()
    return cnt


def fam_movies(root_movie):
    fam = os.path.join(root_movie, "PUKEY_GODDESS_SHOT_TRICK", "Content", "Bacchus", "Movie", "Fam")
    out = []
    for base, _, files in os.walk(fam):
        for f in files:
            if f.lower().endswith(".mp4"):
                out.append(os.path.join(base, f))
    return sorted(out)


def prep_videos(art, force=False):
    """把 54 段视频编码成换皮版本，存到 _工作区/prepared/movie（可复用、可打包分享）"""
    movies = fam_movies(MOVIE)
    if not movies:
        raise RuntimeError("缓存里没有视频，请删除 _工作区\\movie_src 后重跑")
    art_rgba = None
    stamp = os.path.join(PREP, "art.md5")
    key = hashlib.md5(art.convert("RGB").resize((128, 128)).tobytes() +
                      json.dumps({k: v for k, v in (TUNE or {}).items() if k != "art"},
                                 sort_keys=True).encode()).hexdigest()
    h = key
    old = ""
    if os.path.exists(stamp):
        try:
            old = open(stamp, encoding="utf-8").read().strip()
        except OSError:
            old = ""
    if old and old != h:
        shutil.rmtree(PREP_MOVIE, ignore_errors=True)
    os.makedirs(PREP, exist_ok=True)
    with open(stamp, "w", encoding="utf-8") as f:
        f.write(h)

    t0 = time.time()
    done = [0]
    lock = threading.Lock()

    def job(src):
        rel = os.path.relpath(src, MOVIE)
        dst = os.path.join(PREP_MOVIE, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            if force or not (os.path.exists(dst) and os.path.getsize(dst) > 1000):
                fill_video(src, dst, art)
        except Exception as e:
            with lock:
                print(f"\n  跳过 {os.path.basename(src)}: {e}")
        with lock:
            done[0] += 1
            print(f"\r  视频 {done[0]}/{len(movies)}  {time.time() - t0:5.0f}s",
                  end="", flush=True)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(job, movies))
    print()
    return len(movies)


def install_videos(game, src_dir=None):
    """用换皮后的视频重建游戏自己的 pak（mod pak 对视频不生效，只能补丁本体）"""
    src_dir = src_dir or PREP_MOVIE
    if not os.path.isdir(src_dir):
        raise RuntimeError("没有可用的视频成品，请先生成一次")
    say("  正在重建游戏 pak（约 1 分钟，这一步最慢）…")
    tree_root = tempfile.mkdtemp(prefix="skinpatch_", dir=WORK)
    tree = os.path.join(tree_root, "root")
    bak = os.path.join(BACKUP, os.path.basename(pak_path(game)))
    r = subprocess.run([REPAK, "unpack", "-q", "-o", tree, bak], capture_output=True, text=True)
    if r.returncode != 0:
        shutil.rmtree(tree_root, ignore_errors=True)
        raise RuntimeError("解包备份 pak 失败：" + r.stderr[-200:])
    n = 0
    for base, _, files in os.walk(src_dir):
        for f in files:
            s = os.path.join(base, f)
            d = os.path.join(tree, os.path.relpath(s, src_dir))
            os.makedirs(os.path.dirname(d), exist_ok=True)
            shutil.copy(s, d)
            n += 1
    target = pak_path(game)
    r = subprocess.run([REPAK, "pack", "--version", "V11", "-m", MOUNT, tree, target],
                       capture_output=True, text=True)
    shutil.rmtree(tree_root, ignore_errors=True)
    if r.returncode != 0:
        raise RuntimeError("重建 pak 失败：" + r.stderr[-300:])
    st = load_state()
    st["patched"] = pak_sig(target)
    save_state(st)
    return n


def build_videos(art, game):
    n = prep_videos(art)
    install_videos(game)
    return n


def backup_pak(game):
    """当前 pak 若不是我们打的补丁，就当作原版重新备份（游戏更新后会自动重置）"""
    os.makedirs(BACKUP, exist_ok=True)
    src = pak_path(game)
    dst = os.path.join(BACKUP, os.path.basename(src))
    st = load_state()
    cur = pak_sig(src)
    if st.get("patched") == cur:
        return dst if os.path.exists(dst) else None
    say("  备份原版 pak（约 565MB，只需一次）…")
    shutil.copy(src, dst)
    st["patched"] = None
    st["cache_from"] = cur
    save_state(st)
    return dst


# ---------------- 命令 ----------------

def cmd_generate(img, scope="整套"):
    if not os.path.isfile(img):
        say("图片不存在：" + img)
        sys.exit(1)
    game = find_game()
    ensure_tools()
    ensure_cache(game)
    art = Image.open(img)
    art.load()
    global TUNE
    TUNE = tune_ok_for(art)
    if load_tune() and TUNE is None:
        say("（检测到调整参数属于另一张图，本次按原样铺满；想用请先跑一次「调整」）")
    say(f"游戏：{game}")
    say(f"素材：{art.size[0]}x{art.size[1]}  {os.path.basename(img)}   范围：{scope}")
    ok = backup_pak(game)
    if not ok:
        say("没有原版备份，继续执行")
    size0 = os.path.getsize(pak_path(game))

    # 记下原图，导出皮肤包时要用
    os.makedirs(WORK, exist_ok=True)
    st = load_state()
    st["art"] = os.path.join(WORK, "art.png")
    st["art_name"] = os.path.basename(img)
    save_state(st)
    art.save(st["art"])

    if scope in ("整套", "仅角色"):
        say("\n[1/2] 主角视频（主界面/对局中的粉发女主）")
        n = build_videos(art, game)
        say(f"  完成：{n} 个视频")
    if scope in ("整套", "仅贴图"):
        if scope == "整套":
            say("\n[2/2] 角色贴图（183 张：对话、结局、特写）")
        else:
            say("\n[1/1] 角色贴图")
        n = build_textures(art, game)
        say(f"  完成：{n} 张贴图")

    say(f"\n皮肤已安装（游戏 pak {size0 / 1048576:.0f}MB → "
        f"{os.path.getsize(pak_path(game)) / 1048576:.0f}MB）")
    say("重启游戏即可看到效果。想还原就再打开本程序选 2。")


# ---------------- 预览 ----------------

def _grab(mp4, dst, t=0.6, scale=None):
    cmd = [FFMPEG, "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", mp4]
    if scale:
        cmd += ["-vf", f"scale={scale}:-1"]
    cmd += ["-vframes", "1", dst]
    subprocess.run(cmd, capture_output=True)
    return os.path.exists(dst)


def _subject_ratio(png):
    import numpy as np
    a = np.asarray(Image.open(png).convert("RGB")).astype("int16")
    m = (np.abs(a[..., 1] - 255) + np.abs(a[..., 0]) + np.abs(a[..., 2])) > 60
    return float(m.mean())


def _chunk_png(cid, v):
    """把某个贴图 chunk 解成 PIL 图（用于预览）"""
    need = need_of(v["w"], v["h"], v["fmt"])
    n = os.path.getsize(os.path.join(RAW, cid))
    with open(os.path.join(RAW, cid), "rb") as f:
        f.seek(n - 28 - need)
        px = f.read(need)
    hdr = bytearray(128)
    hdr[0:4] = b"DDS "
    struct.pack_into("<I", hdr, 4, 124)
    struct.pack_into("<I", hdr, 8, 0x1 | 0x2 | 0x4 | 0x1000 | 0x80000)
    struct.pack_into("<I", hdr, 12, v["h"])
    struct.pack_into("<I", hdr, 16, v["w"])
    struct.pack_into("<I", hdr, 20, len(px))
    struct.pack_into("<I", hdr, 28, 1)
    struct.pack_into("<I", hdr, 76, 32)
    struct.pack_into("<I", hdr, 80, 4)
    hdr[84:88] = b"BC7\x00" if v["fmt"] == "PF_BC7" else b"DXT5"
    import io
    return Image.open(io.BytesIO(bytes(hdr) + px)).convert("RGBA")


TUNE_HTML = r"""<!doctype html>
<html lang="zh"><meta charset="utf-8"><title>现场调整 · 换皮肤</title>
<style>
:root{--pink:#ff4fa3;--bg:#16161c;--fg:#e8e8f0;--dim:#8d8d9c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 "Microsoft YaHei",system-ui,sans-serif}
header{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:10px 18px;background:rgba(22,22,28,.97);border-bottom:1px solid #26262f}
header .t{font-weight:700;font-size:15px}
header .sub{color:var(--dim);font-size:12px}
header #code{margin-left:auto;background:#101016;color:#7ef7c0;border:1px solid #2a2a34;border-radius:8px;padding:6px 10px;font:12px Consolas,monospace;min-width:290px}
main{display:flex;align-items:flex-start;gap:20px;padding:16px 18px;flex-wrap:wrap}
#stage{display:flex;flex-direction:column;gap:8px;flex:1 1 340px;min-width:0;align-items:flex-start}
canvas{#1b1b22}
#cv{display:block;align-self:flex-start;background:#1b1b22;border-radius:10px}
h1{font-size:16px;margin:0 0 2px}
.sub{color:var(--dim);font-size:12px}
#panel{width:300px;flex:0 0 300px;display:flex;flex-direction:column;gap:2px;position:sticky;top:74px}
.row{display:flex;align-items:center;gap:8px}
.row label{width:52px;color:#c8c8d4;font-size:13px}
.row .v{width:56px;text-align:right;color:var(--pink);font:12px Consolas,monospace}
input[type=range]{flex:1;accent-color:var(--pink);height:22px}
.chk{display:flex;align-items:center;gap:8px;margin:8px 0 4px;color:#c8c8d4;font-size:13px}
button{margin-top:8px;padding:9px 12px;border:0;border-radius:9px;font:600 13px "Microsoft YaHei";cursor:pointer;color:#fff}
#copy{background:var(--pink)} #snap{background:#3a3a48} #reset{background:#3a3a48}
.tip{margin-top:12px;color:var(--dim);font-size:12px;border-top:1px solid #26262f;padding-top:10px}
.tip b{color:#ffd166}
</style>
<h1 style="position:absolute;left:-9999px">现场调整</h1>
<header>
  <span class="t">她在游戏里的样子（拖动滑块实时变）</span>
  <span class="sub">调好点「复制参数」，粘到 换皮肤.exe 里</span>
  <input id="code" readonly value="">
</header>
<main>
<div id="stage">
  <canvas id="cv"></canvas>
</div>
<div id="panel">
  <div class="row"><label>大小</label><input id="zoom" type="range" min="0.5" max="3" step="0.01" value="1"><span class="v" id="vzoom">1.00×</span></div>
  <div class="row"><label>左右</label><input id="ox" type="range" min="-1" max="1" step="0.005" value="0"><span class="v" id="vox">+0.00</span></div>
  <div class="row"><label>上下</label><input id="oy" type="range" min="-1" max="1" step="0.005" value="0"><span class="v" id="voy">+0.00</span></div>
  <div class="row"><label>色相</label><input id="hue" type="range" min="-180" max="180" step="1" value="0"><span class="v" id="vhue">+0°</span></div>
  <div class="row"><label>饱和</label><input id="sat" type="range" min="0" max="2.5" step="0.01" value="1"><span class="v" id="vsat">1.00</span></div>
  <div class="row"><label>亮度</label><input id="bri" type="range" min="0.3" max="2" step="0.01" value="1"><span class="v" id="vbri">1.00</span></div>
  <div class="row"><label>对比</label><input id="con" type="range" min="0.3" max="2" step="0.01" value="1"><span class="v" id="vcon">1.00</span></div>
  <label class="chk"><input id="mirror" type="checkbox"> 左右镜像</label>
  <button id="copy">复制参数</button>
  <button id="snap">存一张预览图</button>
  <button id="reset">恢复默认</button>
  <div class="tip">
    头上那条<b>粉色虚线</b>就是头顶对齐线：你的图顶部永远贴在这条线上，所以每段动画、每张立绘，她的头都对得上。<br>
    玩法：<b>大小</b>调占多大、<b>左右/上下</b>挪位置、<b>色相</b>换色调。<br>
    参数粘进 exe 后，生成整套皮肤、预览图、导出皮肤包都用这套调整。
  </div>
</div>
</main>
<script>
const ART=@@ART@@, SIL=@@SIL@@, TW=@@W@@, TH=@@H@@, BOX=@@BOX@@;
const art=new Image(), sil=new Image();
let ready=0, O=document.createElement('canvas'), A=O.getContext('2d');
const cv=document.getElementById('cv'), ctx=cv.getContext('2d');
cv.width=TW; cv.height=TH; O.width=TW; O.height=TH;
const el=id=>document.getElementById(id);
const ids=['zoom','ox','oy','hue','sat','bri','con'];
function val(){const o={};ids.forEach(k=>o[k]=parseFloat(el(k).value));o.mirror=el('mirror').checked?1:0;return o}
function code(){const v=val();return [v.zoom.toFixed(2),v.ox.toFixed(3),v.oy.toFixed(3),v.hue.toFixed(0),v.sat.toFixed(2),v.bri.toFixed(2),v.con.toFixed(2),v.mirror].join(',')}
function colorize(d,hue,sat,bri,con){
  let p=d.data, n=p.length, i, r,g,b,mx,mn,df,h,s;
  for(i=0;i<n;i+=4){
    r=p[i]/255;g=p[i+1]/255;b=p[i+2]/255;
    mx=Math.max(r,g,b);mn=Math.min(r,g,b);df=mx-mn;
    if(df>0){
      if(mx===r)h=((g-b)/df)%6; else if(mx===g)h=(b-r)/df+2; else h=(r-g)/df+4;
      h*=60; if(h<0)h+=360;
      h=(h+hue)%360; if(h<0)h+=360;
      s=mx>0?df/mx:0; s=Math.min(1,s*sat);
      const c=mx*s, x2=c*(1-Math.abs((h/60)%2-1)), m=mx-c;
      if(h<60){r=c;g=x2;b=0}else if(h<120){r=x2;g=c;b=0}else if(h<180){r=0;g=c;b=x2}
      else if(h<240){r=0;g=x2;b=c}else if(h<300){r=x2;g=0;b=c}else{r=c;g=0;b=x2}
      r+=m;g+=m;b+=m;
    }
    p[i]=r*255*bri; p[i+1]=g*255*bri; p[i+2]=b*255*bri;
  }
  if(con!==1){
    let sum=0; for(i=0;i<n;i+=4)sum+=p[i]+p[i+1]+p[i+2];
    const mean=sum/(n/4*3);
    for(i=0;i<n;i+=4){p[i]=mean+(p[i]-mean)*con;p[i+1]=mean+(p[i+1]-mean)*con;p[i+2]=mean+(p[i+2]-mean)*con}
  }
  for(i=0;i<n;i+=4){
    p[i]=Math.max(0,Math.min(255,p[i]));p[i+1]=Math.max(0,Math.min(255,p[i+1]));p[i+2]=Math.max(0,Math.min(255,p[i+2]));
  }
}
function draw(){
  if(ready<2)return;
  const v=val(), W=TW, H=TH;
  const bx=BOX[0], by=BOX[1], bw=BOX[2], bh=BOX[3];
  // 1) 铺图：贴进她本人的外框，横向居中、头顶对齐框顶
  A.setTransform(1,0,0,1,0,0); A.clearRect(0,0,W,H);
  A.save();
  const iw=art.width, ih=art.height;
  const sc=Math.max(bw/iw,bh/ih)*v.zoom;
  const nw=iw*sc, nh=ih*sc;
  let x=bx+bw/2-nw/2+v.ox*bw;
  let y=by+(nh>=bh ? v.oy*bh : (bh-nh)/2+v.oy*bh);
  if(v.mirror){A.translate(W,0);A.scale(-1,1);x=W-x-nw;}
  A.drawImage(art,x,y,nw,nh);
  A.restore();
  // 2) 颜色（与 python 端 tune_apply 同序：HSV → 亮度 → 对比）
  if(v.hue||v.sat!==1||v.bri!==1||v.con!==1){
    const d=A.getImageData(0,0,W,H); colorize(d,v.hue,v.sat,v.bri,v.con); A.putImageData(d,0,0);
  }
  // 3) 套剪影
  A.globalCompositeOperation='destination-in';
  A.drawImage(sil,0,0,W,H);
  A.globalCompositeOperation='source-over';
  // 4) 棋盘底 + 贴上去
  const st=40;
  ctx.clearRect(0,0,W,H);
  for(let yy=0;yy<H;yy+=st)for(let xx=0;xx<W;xx+=st){
    ctx.fillStyle=((xx/st+yy/st)%2)?'#212129':'#1b1b22';
    ctx.fillRect(xx,yy,st,st);
  }
  ctx.drawImage(O,0,0);
  // 头顶对齐线：每段动画/每张立绘都以这条线为准
  ctx.save();
  ctx.setLineDash([9,7]); ctx.lineWidth=1.5; ctx.strokeStyle='rgba(255,79,163,.85)';
  ctx.beginPath(); ctx.moveTo(0,by+.5); ctx.lineTo(W,by+.5); ctx.stroke();
  ctx.restore();
  el('vzoom').textContent=v.zoom.toFixed(2)+'×';
  el('vox').textContent=(v.ox>=0?'+':'')+v.ox.toFixed(2);
  el('voy').textContent=(v.oy>=0?'+':'')+v.oy.toFixed(2);
  el('vhue').textContent=(v.hue>=0?'+':'')+v.hue.toFixed(0)+'°';
  el('vsat').textContent=v.sat.toFixed(2);
  el('vbri').textContent=v.bri.toFixed(2);
  el('vcon').textContent=v.con.toFixed(2);
  el('code').value=code();
}
let pend=0;
function kick(){ if(pend)return; pend=requestAnimationFrame(()=>{pend=0;draw()}) }
// 按比例铺满可用空间（画布不能被拉伸，否则人物就变形了）
function fitCanvas(){
  const stage=document.getElementById('stage');
  const availW=Math.max(160, stage.clientWidth);
  const availH=Math.max(240, Math.min(760, window.innerHeight-170));
  const r=Math.min(availW/TW, availH/TH);
  cv.style.width=Math.round(TW*r)+'px';
  cv.style.height=Math.round(TH*r)+'px';
  draw();
}
window.addEventListener('resize', fitCanvas);
ids.forEach(k=>el(k).addEventListener('input',kick));
el('mirror').addEventListener('change',kick);
el('copy').onclick=async()=>{
  const t=code(); el('code').value=t;
  try{await navigator.clipboard.writeText(t); el('copy').textContent='已复制 ✓';}
  catch(e){el('code').select(); document.execCommand('copy'); el('copy').textContent='已选中，按 Ctrl+C';}
  setTimeout(()=>el('copy').textContent='复制参数',1600);
};
el('snap').onclick=()=>{
  const a=document.createElement('a');
  a.download='调好的预览.png'; a.href=cv.toDataURL('image/png'); a.click();
};
el('reset').onclick=()=>{
  el('zoom').value=1;el('ox').value=0;el('oy').value=0;el('hue').value=0;
  el('sat').value=1;el('bri').value=1;el('con').value=1;el('mirror').checked=false; draw();
};
art.onload=()=>{ready++;cv.width=TW;cv.height=TH;O.width=TW;O.height=TH;fitCanvas()};
sil.onload=()=>{ready++;fitCanvas()};
art.src=ART; sil.src=SIL;
</script></html>
"""


def _data_uri(im, fmt="PNG"):
    import base64
    import io
    buf = io.BytesIO()
    im.save(buf, fmt)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def parse_tune_code(txt):
    nums = []
    for part in str(txt).replace("，", ",").split(","):
        part = part.strip()
        try:
            nums.append(float(part))
        except ValueError:
            nums.append(None)
    if not nums or nums[0] is None:
        return None
    keys = ["zoom", "ox", "oy", "hue", "sat", "bri", "con", "mirror"]
    p = dict(TUNE_DEFAULT)
    for k, v in zip(keys, nums):
        if v is None:
            continue
        p[k] = bool(v) if k == "mirror" else v
    p["zoom"] = max(0.2, min(4.0, p["zoom"]))
    return p


def cmd_tune(img, ask=True):
    """现场调整：弹出网页调位置/颜色，把参数粘贴回来，再生成"""
    if not img or not os.path.isfile(img):
        st = load_state()
        img = st.get("art") if os.path.exists(st.get("art") or "") else ""
    if not img or not os.path.isfile(img):
        say("没拿到图片，先给一张：换皮肤.exe 调整 图片.png")
        sys.exit(1)
    game = find_game()
    ensure_tools()
    ensure_cache(game)
    art = Image.open(img)
    art.load()

    say("读取角色剪影…")
    fam = pick_textures()
    cid, v = max(fam.items(), key=lambda kv: kv[1]["w"] * kv[1]["h"])
    alpha = decode_alpha(cid, v)
    if alpha is None:
        say("这张资源没有 alpha，做不了剪影预览。")
        sys.exit(1)
    alpha = alpha.convert("L")
    th = 760
    tw = max(1, int(alpha.width * th / alpha.height))
    alpha = alpha.resize((tw, th), Image.LANCZOS)
    box = alpha.getbbox() or (0, 0, tw, th)
    sil = Image.new("RGBA", (tw, th), (255, 255, 255, 0))
    sil.putalpha(alpha)

    small = art.convert("RGB")
    if max(small.size) > 1400:
        r = 1400 / max(small.size)
        small = small.resize((max(1, int(small.width * r)), max(1, int(small.height * r))), Image.LANCZOS)

    out_dir = os.path.join(ROOT, "调整器")
    os.makedirs(out_dir, exist_ok=True)
    html = TUNE_HTML.replace("@@ART@@", json.dumps(_data_uri(small)))
    html = html.replace("@@SIL@@", json.dumps(_data_uri(sil)))
    html = html.replace("@@W@@", str(tw)).replace("@@H@@", str(th))
    html = html.replace("@@BOX@@", json.dumps([int(x) for x in box]))
    page = os.path.join(out_dir, "调整.html")
    with open(page, "w", encoding="utf-8") as f:
        f.write(html)
    try:
        if not os.environ.get("SKINTUNE_NOOPEN"):
            os.startfile(page)
    except Exception:
        say("浏览器没打开，请手动打开：" + page)
    say("")
    say("已经打开调整窗口（浏览器）：拖滑块调大小/位置/颜色。")
    say("调好点「复制参数」，把那串数字粘到下面。")
    say("")
    cur = tune_ok_for(art)
    if cur:
        say("  当前参数：" + ",".join(
            [f"{cur['zoom']:.2f}", f"{cur['ox']:.3f}", f"{cur['oy']:.3f}", f"{cur['hue']:.0f}",
             f"{cur['sat']:.2f}", f"{cur['bri']:.2f}", f"{cur['con']:.2f}", str(int(cur['mirror']))]))
    try:
        ans = input("参数（直接回车=不改，q=取消）：").strip().strip('"').strip("'")
    except EOFError:
        ans = ""
    if ans.lower() in ("q", "quit", "退出"):
        say("已取消。")
        return
    if ans:
        p = parse_tune_code(ans)
        if not p:
            say("这串看不懂，什么都没改。")
            return
        save_tune(p, _art_key(art))
        say("参数已保存：" + ans)
        say("以后生成、预览、导出皮肤包都会用这套调整。")
    if not ask:
        return
    try:
        go = input("现在就装进游戏？（y=生成整套，回车=先不装）：").strip().lower()
    except EOFError:
        go = ""
    if go in ("y", "yes", "是"):
        cmd_generate(img, "整套")

def cmd_preview(img):
    """不装进游戏，先渲染一张效果预览图（原版 vs 换皮 vs 贴图样例）"""
    if not os.path.isfile(img):
        say("图片不存在：" + img)
        sys.exit(1)
    game = find_game()
    ensure_tools()
    ensure_cache(game)
    art = Image.open(img)
    art.load()
    global TUNE
    TUNE = tune_ok_for(art)
    movies = fam_movies(MOVIE)
    if not movies:
        say("视频缓存空的，先跑一次生成或删掉 _工作区\\movie_src 重试")
        sys.exit(1)

    say("挑一段主体最大的动画…")
    tmp = tempfile.mkdtemp(prefix="prev_", dir=WORK)
    best, best_r = movies[0], -1.0
    c = os.path.join(tmp, "c.png")
    for f in sorted(movies, key=os.path.getsize, reverse=True)[:6]:
        if _grab(f, c, 0.7, 320):
            r = _subject_ratio(c)
            if r > best_r:
                best_r, best = r, f
    say(f"用这段：{os.path.basename(best)}")

    a_png = os.path.join(tmp, "a.png")
    _grab(best, a_png, 0.7)
    say("合成换皮帧（约 10 秒）…")
    filled = os.path.join(tmp, "f.mp4")
    fill_video(best, filled, art)
    b_png = os.path.join(tmp, "b.png")
    _grab(filled, b_png, 0.7)

    tex = None
    try:
        fam = pick_textures()
        cid, v = max(fam.items(), key=lambda kv: kv[1]["w"] * kv[1]["h"])
        al = decode_alpha(cid, v)
        box = al.getbbox() if al is not None else None
        body = tune_apply(art, v["w"], v["h"], None, box).convert("RGBA")
        if al is not None:
            body.putalpha(al)
        tex = body
    except Exception:
        tex = None

    from PIL import ImageDraw, ImageFont
    panels = [("原版", Image.open(a_png).convert("RGB")),
              ("换皮后", Image.open(b_png).convert("RGB"))]
    if tex is not None:
        bg = Image.new("RGB", tex.size, (24, 24, 28))
        bg.paste(tex, (0, 0), tex)
        panels.append(("贴图样例", bg))

    pw = 620
    ims = []
    for name, im in panels:
        h = int(im.height * pw / im.width)
        ims.append((name, im.resize((pw, h), Image.LANCZOS)))
    ph = max(i.height for _, i in ims)
    gap = 14
    W = pw * len(ims) + gap * (len(ims) + 1)
    H = ph + 92
    canvas = Image.new("RGB", (W, H), (16, 16, 19))
    d = ImageDraw.Draw(canvas)
    try:
        f_big = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 26)
        f_sm = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 18)
    except Exception:
        f_big = f_sm = None
    title = f"皮肤预览 · {os.path.basename(img)} · {art.size[0]}x{art.size[1]}"
    d.text((gap + 4, 16), title, font=f_big, fill=(240, 240, 245))
    d.text((gap + 4, 52), "左：游戏原版动画　中：换皮后（她本人剪影 + 你的图）　右：角色贴图样例",
           font=f_sm, fill=(160, 160, 170))
    for i, (name, im) in enumerate(ims):
        x = gap + i * (pw + gap)
        canvas.paste(im, (x, 86))
        d.text((x + 8, 88), name, font=f_sm, fill=(255, 120, 190))

    os.makedirs(os.path.join(ROOT, "预览"), exist_ok=True)
    base = os.path.splitext(os.path.basename(img))[0]
    out = os.path.join(ROOT, "预览", f"预览_{base}.jpg")
    canvas.save(out, quality=90)
    shutil.rmtree(tmp, ignore_errors=True)
    say(f"预览图：{out}")
    try:
        os.startfile(out)
    except Exception:
        pass
    return out


def cmd_uninstall():
    game = find_game()
    paks = os.path.join(game, "Content", "Paks")
    n = 0
    for ext in ("pak", "utoc", "ucas"):
        p = os.path.join(paks, f"{MOD}.{ext}")
        if os.path.exists(p):
            try:
                os.remove(p)
                n += 1
            except OSError as e:
                say(f"删除失败 {p}：{e}（请先关掉游戏）")
    bak = os.path.join(BACKUP, os.path.basename(pak_path(game)))
    st = load_state()
    if os.path.exists(bak):
        try:
            shutil.copy(bak, pak_path(game))
            st["patched"] = None
            save_state(st)
            say("已从备份恢复游戏原版 pak")
        except OSError as e:
            say(f"恢复 pak 失败：{e}（请先关掉游戏）")
    else:
        say("没有找到备份，无法恢复 pak")
    say(f"已移除 {n} 个贴图补丁文件" if n else "没有贴图补丁需要移除")
    say("游戏已恢复原版皮肤。")


def cmd_status():
    game = find_game()
    paks = os.path.join(game, "Content", "Paks")
    st = load_state()
    cur = pak_sig(pak_path(game))
    bak = os.path.join(BACKUP, os.path.basename(pak_path(game)))
    mods = [f for f in os.listdir(paks) if f.startswith(MOD)]
    say(f"游戏 pak：{cur[0] / 1048576:.0f}MB")
    say("游戏 pak 状态：" + ("已打皮肤补丁" if st.get("patched") == cur else "原版（未修改）"))
    say("原版备份：" + ("有，可还原" if os.path.exists(bak) else "无"))
    say("贴图补丁：" + ("、".join(mods) if mods else "无"))
    n = 0
    if os.path.isdir(PREP_MOVIE):
        for base, _, files in os.walk(PREP_MOVIE):
            n += len([f for f in files if f.lower().endswith(".mp4")])
    say(f"当前皮肤：{st.get('current_skin') or st.get('art_name') or '未生成'}")
    say(f"成品视频：{n} 个（在 _工作区\\prepared\\movie，可直接导出皮肤包）")


# ---------------- 皮肤包（分享用） ----------------

def _zip_add_tree(zf, src_dir, prefix):
    for base, _, files in os.walk(src_dir):
        for f in files:
            s = os.path.join(base, f)
            rel = os.path.relpath(s, src_dir).replace("\\", "/")
            zf.write(s, prefix + "/" + rel)


def cmd_export(name="", full=True):
    """把当前换皮成品打包成 .skin.zip，别人拖进 exe 就能装"""
    game = find_game()
    st = load_state()
    movies = []
    if os.path.isdir(PREP_MOVIE):
        for base, _, files in os.walk(PREP_MOVIE):
            movies += [os.path.join(base, f) for f in files if f.lower().endswith(".mp4")]
    if not movies:
        say("还没有生成过换皮视频，先运行一次生成（拖张图进来）再导出。")
        sys.exit(1)
    art = st.get("art")
    if not (art and os.path.exists(art)):
        say("找不到生成时用的原图，无法导出（贴图部分要靠它在对方机器上重建）。")
        sys.exit(1)

    if not name:
        name = time.strftime("%m%d") + "_" + (st.get("art_name") or "皮肤")
        name = os.path.splitext(name)[0]
    bad = '\\/:*?"<>|'
    name = "".join("_" if c in bad else c for c in name).strip() or "皮肤"
    os.makedirs(SKIN_DIR, exist_ok=True)
    out = os.path.join(SKIN_DIR, (name if name.lower().endswith(".zip") else name + ".zip"))

    meta = {
        "format": "pukey-skin/1",
        "app": "4150720",
        "name": os.path.splitext(os.path.basename(out))[0],
        "created": time.strftime("%Y-%m-%d %H:%M"),
        "movies": len(movies),
        "game_pak_size": pak_sig(pak_path(game))[0],
        "art_size": Image.open(art).size,
        "tune": {k: v for k, v in (tune_ok_for(Image.open(art)) or {}).items() if k != "art"},
        "note": "视频是成品；贴图会在目标机器上用 art.png 本地重建",
    }
    say(f"正在打包：{os.path.basename(out)}")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        zf.writestr("skin.json", json.dumps(meta, ensure_ascii=False, indent=2))
        zf.write(art, "art.png")
        if full:
            _zip_add_tree(zf, PREP_MOVIE, "movie")
        # 预览图：取一段视频的中间帧
        try:
            prev = os.path.join(PREP, "preview.jpg")
            dur = probe(movies[0])[0]
            subprocess.run([FFMPEG, "-y", "-v", "error", "-ss", f"{dur / 2:.1f}",
                            "-i", movies[0], "-vframes", "1", "-q:v", "4", prev],
                           capture_output=True)
            if os.path.exists(prev):
                zf.write(prev, "preview.jpg")
        except Exception:
            pass
    mb = os.path.getsize(out) / 1048576
    st["current_skin"] = meta["name"]
    save_state(st)
    say(f"完成：{out}  （{mb:.0f}MB，含 {len(movies)} 段成品视频）")
    say("把这个 zip 发给别人，对方拖到 换皮肤.exe 上就能装（不用重新转视频）。")


def cmd_import(zpath):
    """导入别人分享的皮肤包"""
    if not os.path.isfile(zpath):
        say("文件不存在：" + zpath)
        sys.exit(1)
    game = find_game()
    ensure_tools()
    ensure_cache(game)
    tmp = tempfile.mkdtemp(prefix="skinimp_", dir=WORK)
    with zipfile.ZipFile(zpath) as zf:
        zf.extractall(tmp)
    meta = {}
    if os.path.exists(os.path.join(tmp, "skin.json")):
        meta = load_json(os.path.join(tmp, "skin.json"))
    art_p = os.path.join(tmp, "art.png")
    if not os.path.exists(art_p):
        say("这个包里没有 art.png，不是有效的皮肤包。")
        sys.exit(1)
    art = Image.open(art_p)
    art.load()
    global TUNE
    tp = meta.get("tune")
    if isinstance(tp, dict) and tp:
        save_tune(tp, _art_key(art))
        TUNE = tune_ok_for(art)
        say("  带着作者的调整参数（位置/颜色）")
    else:
        TUNE = None
    say(f"皮肤：{meta.get('name', os.path.basename(zpath))}   {art.size[0]}x{art.size[1]}")
    backup_pak(game)

    movie_dir = os.path.join(tmp, "movie")
    has_movies = os.path.isdir(movie_dir) and any(
        f.lower().endswith(".mp4") for _, _, fs in os.walk(movie_dir) for f in fs)
    size0 = os.path.getsize(pak_path(game))
    if has_movies:
        say("\n[1/2] 视频（包里自带成品，直接装）")
        shutil.rmtree(PREP_MOVIE, ignore_errors=True)
        os.makedirs(PREP_MOVIE, exist_ok=True)
        for base, _, files in os.walk(movie_dir):
            for f in files:
                s = os.path.join(base, f)
                d = os.path.join(PREP_MOVIE, os.path.relpath(s, movie_dir))
                os.makedirs(os.path.dirname(d), exist_ok=True)
                shutil.copy(s, d)
        n = install_videos(game)
        say(f"  完成：{n} 个视频")
        # 视频是包里带的，贴图仍按 art.png 重建；顺手刷掉 md5 让下次生成不会误判复用
        try:
            os.remove(os.path.join(PREP, "art.md5"))
        except OSError:
            pass
    else:
        say("\n[1/2] 视频（包里没带成品，需要现场转，约 3 分钟）")
        n = prep_videos(art, force=True)
        install_videos(game)
        say(f"  完成：{n} 个视频")

    say("\n[2/2] 角色贴图")
    st = load_state()
    st["art"] = os.path.join(WORK, "art.png")
    st["art_name"] = os.path.basename(zpath)
    save_state(st)
    art.save(st["art"])
    n = build_textures(art, game)
    say(f"  完成：{n} 张贴图")

    st["current_skin"] = meta.get("name", "")
    save_state(st)
    shutil.rmtree(tmp, ignore_errors=True)
    say(f"\n皮肤已安装（游戏 pak {size0 / 1048576:.0f}MB → "
        f"{os.path.getsize(pak_path(game)) / 1048576:.0f}MB）")
    say("重启游戏即可看到效果。")


if __name__ == "__main__":
    FROZEN = getattr(sys, "frozen", False)

    def finish():
        if FROZEN:
            try:
                input("\n按回车退出…")
            except EOFError:
                pass
        sys.exit(0)

    if len(sys.argv) < 2:
        say("=" * 56)
        say("  酒鬼女神的酒诡 —— 换皮肤工具")
        say("  把一张图片拖到本 exe 上，直接生成整套皮肤")
        say("=" * 56)
        say("")
        say("  1  生成皮肤（输入图片路径）")
        say("  2  还原成原版")
        say("  3  查看当前状态")
        say("  4  导入皮肤包（把 .zip 拖到本 exe 上也可以）")
        say("  5  导出当前皮肤为皮肤包（分享给别人用）")
        say("  6  预览效果（只出图，不改游戏）")
        say("  7  现场调整（拖滑块实时调位置/大小/颜色，满意再装）")
        say("")
        try:
            p = input("请选择 1~7（也可以直接粘贴图片路径）：").strip()
        except EOFError:
            p = ""
        p = p.strip().strip('"').strip("'")
        if p == "7":
            try:
                q = input("图片路径：").strip().strip('"').strip("'")
            except EOFError:
                q = ""
            cmd_tune(q)
            finish()
        if p == "6":
            try:
                q = input("图片路径：").strip().strip('"').strip("'")
            except EOFError:
                q = ""
            cmd_preview(q)
            finish()
        if p == "2":
            cmd_uninstall()
            finish()
        if p == "3":
            cmd_status()
            finish()
        if p in ("4", "5"):
            try:
                q = input("皮肤包路径（导出时作为名字，可留空）：").strip().strip('"').strip("'")
            except EOFError:
                q = ""
            if p == "4":
                cmd_import(q)
            else:
                cmd_export(q)
            finish()
        if p in ("", "1"):
            try:
                p = input("图片路径：").strip().strip('"').strip("'")
            except EOFError:
                p = ""
        if not p:
            say("没有拿到图片路径，什么也没做。")
            finish()
        if p.lower().endswith(".zip"):
            cmd_import(p)
            finish()
        cmd_generate(p, "整套")
        finish()

    args = sys.argv[1:]
    os.makedirs(WORK, exist_ok=True)
    cmd = {"generate": "生成", "uninstall": "卸载", "status": "状态",
           "export": "导出", "import": "导入", "preview": "预览", "tune": "调整"}.get(args[0], args[0])
    if cmd == "生成":
        cmd_generate(args[1], args[2] if len(args) > 2 else "整套")
    elif cmd == "调整":
        if len(args) < 2:
            say("用法：换皮肤.exe 调整 图片.png")
            sys.exit(1)
        cmd_tune(args[1])
    elif cmd == "预览":
        if len(args) < 2:
            say("用法：换皮肤.exe 预览 图片.png")
            sys.exit(1)
        cmd_preview(args[1])
    elif cmd == "卸载":
        cmd_uninstall()
    elif cmd == "状态":
        cmd_status()
    elif cmd == "导出":
        cmd_export(args[1] if len(args) > 1 else "")
    elif cmd == "导入":
        if len(args) < 2:
            say("用法：换皮肤.exe 导入 皮肤包.zip")
            sys.exit(1)
        cmd_import(args[1])
    elif args[0].lower().endswith(".zip"):
        # 拖皮肤包到 exe 上
        cmd_import(args[0])
    else:
        # 直接传了图片路径（拖图到 exe/bat 上就是这种）
        scope = args[1] if len(args) > 1 and args[1] in ("整套", "仅视频", "仅贴图") else "整套"
        cmd_generate(args[0], scope)
    if FROZEN:
        try:
            input("\n按回车退出…")
        except EOFError:
            pass