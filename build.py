#!/usr/bin/env python3
"""课件流水线：一个录音 + 一堆现场照片 -> HTML 课件 / FCPXML 时间线 / 视频渲染清单。

  ./build.py                    处理全部场次，两种产物都出
  ./build.py 第一天下午1        只处理这一场
  ./build.py --课件             只出 HTML 课件（跳过 4K 大图，快得多）
  ./build.py --视频             只出视频素材（4K 图 + concat 清单 + fcpxml）
  ./build.py 第一天下午3 --课件  两者可组合
  ./build.py --笔记             看看各场有多少笔记（笔记本身不需要构建）

对齐原理：照片 EXIF 拍摄时间 - 录音起始时间 = 该页在音频里的秒数。
录音起始时间取自 .qta 的 creation_time（语音备忘录原始文件才有，转码过的 m4a 会丢）。
只收录音窗口内的照片；开录前拍的一律不要。第一张往前延伸到 0:00 覆盖开场。
"""
import json, os, subprocess, sys, datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

BASE   = Path(__file__).resolve().parent
RAW    = BASE / "原始录音"              # .qta 原件（唯一带真实录制时间的东西）
MEDIA  = BASE / "图片和视频"            # 照片原件
BUILD  = BASE / "中间文件"              # 抽出的音轨、渲染用大图、concat 清单、fcpxml
OUT    = BASE / "成品"
COURSE = OUT / "课件"
VIDEO  = OUT / "视频"
LEDGER = BUILD / "assigned.json"        # 记录每张照片归属哪一场，避免跨场次重复

BJ   = datetime.timezone(datetime.timedelta(hours=8))
FPS  = 25
SLIDE_PX, SLIDE_Q = 1920, 80            # 网页大图
THUMB_PX, THUMB_Q = 400, 62             # 缩略图
REND_PX,  REND_Q  = 3840, 92            # 视频渲染用
IMG_EXT = {".heic", ".jpg", ".jpeg", ".png"}
VID_EXT = {".mp4", ".mov"}


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def probe(qta: Path):
    """从 .qta/.mov 读录音起始时刻与时长。"""
    r = sh(["ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", str(qta)])
    d = json.loads(r.stdout)
    ct = d["format"].get("tags", {}).get("creation_time")
    if not ct:
        for s in d["streams"]:
            ct = s.get("tags", {}).get("creation_time")
            if ct:
                break
    if not ct:
        sys.exit(f"✗ {qta.name} 没有 creation_time —— 多半是转码过的文件，"
                 f"请换成语音备忘录导出的原始 .qta/.m4a")
    start = datetime.datetime.fromisoformat(ct.replace("Z", "+00:00")).astimezone(BJ)
    dur = float(d["format"]["duration"])
    if start.year < 2000:
        sys.exit(f"✗ {qta.name} 的 creation_time 不合理：{start}")
    return start, dur


def shot_time(p: Path):
    """读素材的拍摄时刻，返回 (时间, 来源)。

    不能用 mdls：它读的是 Spotlight 索引，而 /tmp、外置硬盘、网络卷往往没被索引，
    这时它不会报错，而是拿文件系统时间冒充拍摄时间——照片会被静默排到错误的位置。
    所以图片走 sips 读 EXIF、视频走 ffprobe 读容器元数据，都直接读文件本身。
    """
    ext = p.suffix.lower()
    if ext in VID_EXT:
        s = sh(["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
                "-of", "csv=p=0", str(p)]).stdout.strip()
        if s:
            try:
                return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(BJ), "exif"
            except ValueError:
                pass
    else:
        for line in sh(["sips", "-g", "creation", str(p)]).stdout.splitlines():
            if "creation:" in line:
                v = line.split("creation:", 1)[1].strip()
                if v and v != "<nil>":
                    try:    # EXIF 记的是拍摄地当时的墙上时间，没有时区
                        return datetime.datetime.strptime(v, "%Y:%m:%d %H:%M:%S").replace(tzinfo=BJ), "exif"
                    except ValueError:
                        pass
    # 截图之类本来就没有拍摄时间，只能退回文件时间
    raw = sh(["mdls", "-name", "kMDItemContentCreationDate", "-raw", str(p)]).stdout.strip()
    if raw and raw != "(null)":
        try:
            return datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S %z").astimezone(BJ), "文件时间"
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(p.stat().st_mtime, BJ), "文件时间"


def scan_photos():
    """扫全部素材的拍摄时间。整个流程只调用一次。"""
    files = [p for p in sorted(MEDIA.iterdir())
             if not p.name.startswith(".") and p.suffix.lower() in IMG_EXT | VID_EXT]
    with ThreadPoolExecutor(max_workers=8) as ex:
        got = list(ex.map(shot_time, files))
    out, weak = [], 0
    for p, (t, src) in zip(files, got):
        if src != "exif":
            weak += 1
        out.append((t, p))
    out.sort(key=lambda x: (x[0], x[1].name))
    if weak:
        print(f"  ⚠︎ {weak} 个文件没有拍摄时间（截图之类），用的文件时间，位置可能不准")

    # 不同扩展名但同名的源文件会转成同一个 .jpg，互相覆盖
    seen = {}
    for _, p in out:
        seen.setdefault(p.stem, []).append(p.name)
    clash = {k: v for k, v in seen.items() if len(v) > 1}
    if clash:
        print(f"  ⚠︎ {len(clash)} 组同名不同格式的素材会互相覆盖，建议改名：")
        for k, v in list(clash.items())[:5]:
            print(f"      {' / '.join(v)}")
    print(f"  素材库 {len(out)} 个文件")
    return out


def load_ledger():
    if LEDGER.exists():
        return json.loads(LEDGER.read_text())
    return {}


def media_dur(p):
    r = sh(["ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", str(p)])
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def pick(photos, start, dur, session, ledger):
    """选出属于本场的素材：严格取录音窗口 [开录, 结束] 内的，剔除已归属别场的。

    视频和照片一视同仁按拍摄时刻排进时间轴；视频额外记下自己的时长，
    这样网页端才能把它和录音的进度对上。
    """
    end = start + datetime.timedelta(seconds=dur)
    taken = {n for s, names in ledger.items() if s != session for n in names}
    hit = []
    for t, p in photos:
        if not (start <= t <= end) or p.name in taken:
            continue
        it = {"t": t, "path": p, "off": (t - start).total_seconds()}
        if p.suffix.lower() in VID_EXT:
            it["vdur"] = media_dur(p)
        hit.append(it)
    return hit, end


def layout(hit, total):
    """拍摄时刻即时间轴位置。第一张往前延伸到 0，覆盖开录到首次拍照之间的开场。"""
    if not hit:
        sys.exit("✗ 录音窗口内一张照片都没有，检查时间是否对得上")
    seq = sorted(hit, key=lambda h: h["off"])
    seq[0]["pos"] = 0.0
    for h in seq[1:]:
        h["pos"] = h["off"]
    for i in range(1, len(seq)):                      # 严格递增，避免同秒重叠
        if seq[i]["pos"] <= seq[i - 1]["pos"]:
            seq[i]["pos"] = seq[i - 1]["pos"] + 0.04
    for i, h in enumerate(seq):
        h["f"] = round(h["pos"] * FPS)
    for i in range(1, len(seq)):
        if seq[i]["f"] <= seq[i - 1]["f"]:
            seq[i]["f"] = seq[i - 1]["f"] + 1
    tf = round(total * FPS)
    if len(seq) >= tf:
        sys.exit(f"✗ {len(seq)} 张照片挤不进 {tf} 帧的时间轴")
    # 上面的去重可能把末尾几张推过录音结束点，往回压，保证每张至少 1 帧
    for i in range(len(seq) - 1, -1, -1):
        cap = tf - (len(seq) - 1 - i) - 1
        if seq[i]["f"] > cap:
            seq[i]["f"] = cap
    for i, h in enumerate(seq):
        h["dur_f"] = (seq[i + 1]["f"] if i + 1 < len(seq) else tf) - h["f"]
    assert all(h["dur_f"] > 0 for h in seq), "时间轴出现非正时长"
    assert seq[-1]["f"] + seq[-1]["dur_f"] == tf, "时间轴末尾未对齐音频结束"
    return seq, tf


def dims(p):
    """读像素尺寸。"""
    w = h = None
    for line in sh(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(p)]).stdout.splitlines():
        if "pixelWidth" in line:
            w = int(line.split(":")[1])
        elif "pixelHeight" in line:
            h = int(line.split(":")[1])
    return w, h


def one(src, dst, px, q, box):
    """把一个素材转成 jpg。视频取一帧代表画面。

    box=(W,H) 时缩进该框并居中补黑边，输出尺寸恒为 W×H。视频渲染必须走这条路：
    concat 的输入尺寸一旦中途变化（比如混进一张竖拍），ffmpeg 的视频流会在切换点
    断裂——容器里还有音频，视频轨却提前结束，Quick Look 打开就只出声音没有画面。
    """
    if src.suffix.lower() in VID_EXT:
        if box:
            W, H = box
            vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
                  f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black")
        else:
            vf = f"scale='min({px},iw)':-2"
        return sh(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                   "-ss", "1", "-i", str(src), "-frames:v", "1",
                   "-vf", vf, "-q:v", "3", str(dst)])
    a = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(q)]
    if box:
        W, H = box
        w, h = dims(src)
        if w and h:
            a += ["--resampleWidth", str(W)] if w * H >= h * W else ["--resampleHeight", str(H)]
        a += ["--padToHeightWidth", str(H), str(W), "--padColor", "000000"]
    else:
        a += ["-Z", str(px)]
    return sh(a + [str(src), "--out", str(dst)])


def convert(seq, outdir, px, q, label, box=None):
    outdir.mkdir(parents=True, exist_ok=True)
    todo = [(h["path"], outdir / (h["path"].stem + ".jpg")) for h in seq]
    todo = [(s, d) for s, d in todo if not d.exists()]
    if todo:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(lambda sd: one(sd[0], sd[1], px, q, box), todo))
    want = {h["path"].stem + ".jpg" for h in seq}
    stale = [p for p in outdir.glob("*.jpg") if p.name not in want]
    for p in stale:                                   # 上一次构建留下的、这次不再入选的
        p.unlink()
    made = sum(1 for n in want if (outdir / n).exists())
    flag = "" if made == len(seq) else "  ⚠︎ 有转换失败"
    drop = f"  (清掉 {len(stale)} 张陈旧)" if stale else ""
    print(f"  {label:8s} {made:3d}/{len(seq)} 张 -> {outdir.relative_to(BASE)}{flag}{drop}")
    return made == len(seq)


def hardlink(src: Path, dst: Path):
    """硬链接，不占额外空间；跨卷时退回复制。"""
    if dst.exists():
        if dst.stat().st_ino == src.stat().st_ino:
            return
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        import shutil
        shutil.copy2(src, dst)


def extract_audio(qta: Path, out: Path):
    """抽第一条 AAC 立体声轨。.qta 里还有一条 ffmpeg 解不了的 APAC 空间音频轨。"""
    if out.exists() and out.stat().st_mtime > qta.stat().st_mtime:
        return
    r = sh(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(qta),
            "-map", "0:0", "-c:a", "copy", "-y", str(out)])
    if r.returncode:
        sys.exit(f"✗ 抽音频失败：{r.stderr[:300]}")


def write_concat(seq, rend, path, total):
    q = lambda p: "file '" + str(p).replace("'", r"'\''") + "'"   # 文件名里的单引号
    L = ["ffconcat version 1.0"]
    for h in seq:
        L.append(q(rend / (h["path"].stem + ".jpg")))
        L.append(f"duration {h['dur_f'] / FPS:.3f}")
    L.append(q(rend / (seq[-1]["path"].stem + ".jpg")))            # concat 需重复末帧
    path.write_text("\n".join(L) + "\n")


def write_fcpxml(seq, rend, audio, title, tf, path):
    T, TB = 100, 2500
    t = lambda f: f"{f * T}/{TB}s"
    u = lambda p: "file://" + quote(str(p))
    res = [f'  <format id="r0" frameDuration="{T}/{TB}s" width="{REND_PX}" '
           f'height="{REND_PX * 3 // 4}" colorSpace="1-1-1 (Rec. 709)"/>',
           f'  <format id="rp" name="FFVideoFormatRateUndefined" width="{REND_PX}" '
           f'height="{REND_PX * 3 // 4}" colorSpace="1-13-1"/>',
           f'  <asset id="a0" name="{escape(title)}" start="0s" duration="{t(tf)}" '
           f'hasAudio="1" audioSources="1" audioChannels="2" audioRate="48000">',
           f'    <media-rep kind="original-media" src="{escape(u(audio))}"/>', '  </asset>']
    sp = []
    for i, h in enumerate(seq):
        stem = h["path"].stem
        res += [f'  <asset id="i{i}" name="{escape(stem)}" start="0s" duration="0s" '
                f'hasVideo="1" videoSources="1" format="rp">',
                f'    <media-rep kind="original-media" '
                f'src="{escape(u(rend / (stem + ".jpg")))}"/>', '  </asset>']
        sp.append(f'    <video ref="i{i}" name="{escape(stem)}" offset="{t(h["f"])}" '
                  f'start="0s" duration="{t(h["dur_f"])}">')
        if i == 0:
            sp.append(f'      <asset-clip ref="a0" lane="-1" name="{escape(title)}" '
                      f'offset="0s" start="0s" duration="{t(tf)}" audioRole="dialogue"/>')
        sp.append(f'      <note>拍摄 {h["t"]:%H:%M:%S}</note>')
        sp.append('    </video>')
    nl = chr(10)
    path.write_text(f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.9">
 <resources>
{nl.join(res)}
 </resources>
 <library>
  <event name="{escape(title)}">
   <project name="{escape(title)}">
    <sequence format="r0" duration="{t(tf)}" tcStart="0s" tcFormat="NDF" \
audioLayout="stereo" audioRate="48k">
     <spine>
{nl.join(sp)}
     </spine>
    </sequence>
   </project>
  </event>
 </library>
</fcpxml>
''', encoding="utf-8")


def fmt_dur(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def write_html(seq, title, start, total, out):
    data = []
    for h in seq:
        d = {"f": h["path"].stem + ".jpg", "o": round(h["pos"], 2),
             "w": h["t"].strftime("%H:%M:%S"), "n": h["path"].stem}
        if h.get("vdur"):                       # 视频：带上文件名和时长，网页端好对进度
            d["v"] = h["path"].name
            d["d"] = round(h["vdur"], 2)
        data.append(d)
    tpl = (BASE / "player.html").read_text(encoding="utf-8")
    out.write_text(tpl
        .replace("__SESSION__", json.dumps(title, ensure_ascii=False))   # JS 字面量
        .replace("__TITLE__", escape(title))
        .replace("__META__", f"{fmt_dur(total)} · {len(seq)} 页 · {start:%Y-%m-%d %H:%M} 开录")
        .replace("__N__", str(len(seq)))
        .replace("__CLOCK0__", data[0]["w"])
        .replace("__TOTAL__", str(round(total, 2)))
        .replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":"))),
        encoding="utf-8")


def read_notes(p: Path):
    """读一份笔记，统一返回 [{author, items}]。

    文件名随便叫什么，NOTES_LOAD(...) 包着的和裸 JSON 都收，单人对象和多人数组都收。
    """
    try:
        raw = p.read_text(encoding="utf-8").strip()
        if "(" in raw and raw.rstrip(";").endswith(")"):
            raw = raw[raw.index("(") + 1:raw.rindex(")")]
        d = json.loads(raw)
        d = d if isinstance(d, list) else [d]
        return [x for x in d if isinstance(x, dict) and x.get("author")
                and isinstance(x.get("items"), list)]
    except Exception:
        return []


def ensure_notes(cdir, session=""):
    """笔记只用 notes/all.js 一个固定文件，页面直接读，不需要索引。

    顺手把别人发来的其它 .js 合并进 all.js（按 作者+时间+内容 去重），合并完删掉，
    这样收到谁的笔记都只要丢进 notes/ 再跑一次就行。
    """
    nd = cdir / "notes"
    nd.mkdir(exist_ok=True)
    old = nd / "index.js"
    if old.exists():
        old.unlink()                       # 早期版本的索引，现在用不上了

    allf = nd / "all.js"
    others = sorted(q for q in nd.iterdir()
                    if q.is_file() and q.name != "all.js"
                    and q.suffix.lower() in (".js", ".json"))
    merged, seen, extra = {}, set(), []
    for p in [allf] + others:
        if not p.exists():
            continue
        got = read_notes(p)
        if p is not allf:
            if not got:
                continue
            extra.append(p)
        for x in got:
            au = x["author"]
            for it in x["items"]:
                k = (au, it.get("at"), it.get("t"), it.get("text"))
                if k in seen:
                    continue
                seen.add(k)
                merged.setdefault(au, []).append(it)
    if extra:                              # 有新文件并进来，重写 all.js 并清掉零头
        payload = [{"session": session or cdir.name, "author": au,
                    "items": sorted(v, key=lambda i: i.get("t", 0))}
                   for au, v in merged.items()]
        allf.write_text("NOTES_LOAD(" + json.dumps(payload, ensure_ascii=False, indent=1)
                        + ");\n", encoding="utf-8")
        for p in extra:
            p.unlink()
    if not merged:
        return None
    return sum(len(v) for v in merged.values()), list(merged), [p.name for p in extra]


def write_index(sessions):
    """课件总目录。"""
    cards = []
    for s in sessions:
        cards.append(
            f'<a class="c" href="{quote(s["name"])}/index.html" '
            f'data-s="{escape(s["name"])}" data-d="{s["dur"]:.0f}">'
            f'<div class="ph">'
            f'<img src="{quote(s["name"])}/thumbs/{quote(s["cover"])}" loading="lazy" alt="">'
            f'<div class="pg"><i></i></div></div>'
            f'<div class="b"><h2>{escape(s["name"])}</h2>'
            f'<p>{fmt_dur(s["dur"])} · {s["n"]} 页<span class="seen"></span></p>'
            f'<p class="d">{s["date"]}</p></div></a>')
    (COURSE / "index.html").write_text('''<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>培训课件</title><style>
:root{--bg:#0e1013;--panel:#16191e;--line:#272c34;--fg:#e8eaed;--dim:#8b929e;--accent:#5b9dff}
@media(prefers-color-scheme:light){:root{--bg:#f4f5f7;--panel:#fff;--line:#dfe2e7;--fg:#1a1d21;--dim:#697180;--accent:#2563eb}}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;padding:32px 24px;max-width:1000px;margin:0 auto}
h1{font-size:20px;margin-bottom:4px}
.sub{color:var(--dim);font-size:13px;margin-bottom:24px}
.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(268px,1fr));gap:16px}
.c{display:block;background:var(--panel);border:1px solid var(--line);border-radius:9px;overflow:hidden;text-decoration:none;color:inherit;transition:border-color .15s,transform .15s}
.c:hover{border-color:var(--accent);transform:translateY(-2px)}
.ph{position:relative;line-height:0}
.c img{width:100%;aspect-ratio:4/3;object-fit:cover;display:block;background:#000}
.pg{position:absolute;left:0;right:0;bottom:0;height:3px;background:rgba(0,0,0,.4);opacity:0}
.pg.on{opacity:1}
.pg i{display:block;height:100%;width:0;background:var(--accent)}
.b{padding:11px 13px 13px}
h2{font-size:14px;font-weight:600;margin-bottom:3px}
.b p{color:var(--dim);font-size:12px;font-family:ui-monospace,monospace}
.b .d{margin-top:2px;opacity:.7}
.seen{color:var(--accent)}
</style></head><body>
<h1>培训课件</h1><div class="sub">''' + f"共 {len(sessions)} 场 · "
        + f"{fmt_dur(sum(s['dur'] for s in sessions))} · "
        + f"{sum(s['n'] for s in sessions)} 页" + '''</div>
<div class="g">''' + "".join(cards) + '''</div>
<script>
// 各场的播放进度存在 localStorage（播放页写入），这里读出来画在封面上
const fmt=s=>{s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;
  return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0')};
document.querySelectorAll('.c').forEach(c=>{
  const p=parseFloat(localStorage.getItem('pos:'+c.dataset.s)||'0'),d=+c.dataset.d;
  if(!(p>5&&d>0))return;
  c.querySelector('.pg').classList.add('on');
  c.querySelector('.pg i').style.width=Math.min(100,p/d*100)+'%';
  c.querySelector('.seen').textContent='　听到 '+fmt(p);
});
</script></body></html>''', encoding="utf-8")


def find_audio(session):
    for e in (".qta", ".QTA", ".mov", ".MOV", ".m4a", ".M4A", ".mp3"):
        p = RAW / f"{session}{e}"
        if p.exists():
            return p
    return None


def build(session, photos, ledger, do_web=True, do_video=True):
    src = find_audio(session)
    if not src:
        sys.exit(f"✗ 原始录音/ 里找不到 {session} 的录音文件")
    start, total = probe(src)
    print(f"\n▸ {session}   {start:%Y-%m-%d %H:%M:%S} 开录 · {fmt_dur(total)} · {src.name}")

    hit, end = pick(photos, start, total, session, ledger)
    if not hit:
        sys.exit(f"✗ {session} 时间窗内没有素材，检查录音时间是否对得上")
    seq, tf = layout(hit, total)
    lead = seq[0]["off"]
    nv = sum(1 for h in seq if h.get("vdur"))
    print(f"  窗口 {start:%H:%M:%S}–{end:%H:%M:%S} · {len(seq)} 页"
          f"{f'（含 {nv} 段视频）' if nv else ''}"
          f"　首张 +{int(lead//60)}:{int(lead%60):02d}，前推至 0:00 覆盖开场")

    bdir = BUILD / session
    bdir.mkdir(parents=True, exist_ok=True)
    m4a = BUILD / f"{session}.m4a"
    extract_audio(src, m4a)

    if do_video:
        # 渲染图尺寸必须完全一致，竖拍补黑边——否则 concat 的视频流会在切换点断裂
        convert(seq, bdir / "4k", REND_PX, REND_Q, "渲染图", box=(REND_PX, REND_PX * 3 // 4))
        write_concat(seq, bdir / "4k", bdir / "slides.txt", total)
        write_fcpxml(seq, bdir / "4k", m4a, session, tf, BUILD / f"{session}.fcpxml")

    if do_web:
        cdir = COURSE / session
        cdir.mkdir(parents=True, exist_ok=True)
        convert(seq, cdir / "slides", SLIDE_PX, SLIDE_Q, "网页图")   # 原比例，浏览器自适应
        convert(seq, cdir / "thumbs", THUMB_PX, THUMB_Q, "缩略图")
        hardlink(m4a, cdir / "audio.m4a")
        clips = [h for h in seq if h.get("vdur")]
        if clips:                                        # 视频原件直接挂进去，不转码不掉画质
            (cdir / "clips").mkdir(exist_ok=True)
            for h in clips:
                hardlink(h["path"], cdir / "clips" / h["path"].name)
            keep = {h["path"].name for h in clips}
            for p in (cdir / "clips").iterdir():
                if p.name not in keep:
                    p.unlink()
            print(f"  视频      {len(clips)} 段 -> {(cdir / 'clips').relative_to(BASE)}")
        info = ensure_notes(cdir, session)
        if info:
            merged = f"（并入 {'、'.join(info[2])}）" if info[2] else ""
            print(f"  笔记      {info[0]} 条 —— {'、'.join(info[1])}{merged}")
        write_html(seq, session, start, total, cdir / "index.html")

    ledger[session] = [h["path"].name for h in seq]
    LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1))

    meta = {"name": session, "dur": total, "n": len(seq),
            "date": f"{start:%Y-%m-%d}", "cover": seq[0]["path"].stem + ".jpg"}
    (bdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False))
    done = " + ".join(x for x in ("课件" if do_web else "", "视频素材" if do_video else "") if x)
    print(f"  ✓ {done}"
          + (f"  ·  渲染视频: ./render.sh {session}" if do_video else ""))
    return meta


def notes_status():
    """汇总各场笔记，并把别人发来的零散笔记文件并进 all.js。"""
    any_ = False
    for d in sorted(COURSE.iterdir()):
        if not (d.is_dir() and (d / "index.html").exists()):
            continue
        info = ensure_notes(d)
        if info:
            any_ = True
            merged = f"  ← 已并入 {'、'.join(info[2])}" if info[2] else ""
            print(f"  {d.name}：{info[0]} 条 —— {'、'.join(info[1])}{merged}")
    if not any_:
        print("  还没有任何笔记")
    print("\n平时不用跑这个：导出 all.js 覆盖掉对应场次的 notes/all.js，刷新页面就生效。"
          "\n只有收到别人单独的笔记文件时，丢进 notes/ 再跑一次，就会并进 all.js。")


def main():
    argv = sys.argv[1:]
    names = [a for a in argv if not a.startswith("--")]
    w = any(f in argv for f in ("--课件", "--web"))
    v = any(f in argv for f in ("--视频", "--video"))
    do_web, do_video = w or not v, v or not w            # 都不给 = 都做

    for d in (RAW, MEDIA, BUILD, COURSE, VIDEO):
        d.mkdir(parents=True, exist_ok=True)
    if not (BASE / "player.html").exists():
        sys.exit("✗ 缺 player.html（播放器模板），它必须和 build.py 放在一起")

    if any(f in argv for f in ("--笔记", "--notes")):
        return notes_status()
    if not names:
        names = sorted({p.stem for p in RAW.iterdir()
                        if p.suffix.lower() in {".qta", ".mov", ".m4a", ".mp3"}})
        if not names:
            sys.exit("目录已就绪。接下来：\n"
                     "  1. 把语音备忘录导出的 .qta 原件放进  原始录音/\n"
                     "     （文件名就是场次名，比如「第一天上午.qta」）\n"
                     "  2. 把现场拍的照片和视频放进        图片和视频/\n"
                     "  3. 再跑一次 ./build.py")
    else:
        for n in names:
            if not find_audio(n):
                sys.exit(f"✗ 原始录音/ 里找不到 {n}")

    print(f"产物：{'课件' if do_web else ''}{' + ' if do_web and do_video else ''}"
          f"{'视频素材' if do_video else ''}   共 {len(names)} 场")
    photos = scan_photos()                               # 全流程只扫一次

    # 账本里已消失的场次要清掉，否则它名下的照片会被永久占住
    ledger = {k: v for k, v in load_ledger().items() if find_audio(k)}
    for s in names:
        build(s, photos, ledger, do_web, do_video)

    if do_web:                                           # 只出视频时不动总目录
        metas = []
        for d in sorted(BUILD.iterdir()):
            m = d / "meta.json"
            if not (m.exists() and (COURSE / d.name / "index.html").exists()):
                continue
            meta = json.loads(m.read_text())
            if (COURSE / d.name / "thumbs" / meta["cover"]).exists():
                metas.append(meta)
        if metas:
            write_index(metas)
            print(f"\n✓ 总目录 成品/课件/index.html（{len(metas)} 场）")


if __name__ == "__main__":
    main()
