#!/usr/bin/env python3
"""Download videos and encode them to AV1 + Opus (v2).

Used by .github/workflows/download-encode-av1-opus.yml. Settings arrive as
environment variables from the workflow form; no user input is ever pasted
into a shell command.

Subcommands:
  parse-links   read VIDEO_URLS, print a GitHub Actions matrix as JSON
  run <url>     download one video, then encode it
  encode-file <path>   encode an already-downloaded file (used for testing)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

WORK = Path("work")
OUTPUT = Path("output")


def log(msg):
    print(msg, flush=True)


def run_cmd(cmd, **kw):
    log("+ " + " ".join(str(c) for c in cmd[:6]) + (" ..." if len(cmd) > 6 else ""))
    return subprocess.run(cmd, **kw)


def parse_time(value, label):
    """Accept seconds (90), MM:SS, or HH:MM:SS. Return seconds (float)."""
    value = (value or "").strip()
    if not value:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?(:[0-5]\d(\.\d+)?){0,2}", value):
        raise SystemExit(f"::error::{label} '{value}' is not valid. Use 90, 01:30, or 00:01:30.")
    parts = [float(p) for p in value.split(":")]
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds


def choice_number(value, default):
    m = re.match(r"\s*(\d+)", value or "")
    return int(m.group(1)) if m else default


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def human_time(seconds):
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def settings():
    env = os.environ.get
    return {
        "mode": env("MODE", "smart"),
        "source_quality": env("SOURCE_QUALITY", "1080p"),
        "output_resolution": env("OUTPUT_RESOLUTION", "original"),
        "crop": env("CROP", "none"),
        "trim_start": parse_time(env("TRIM_START", "00:00:00"), "Start time") or 0.0,
        "trim_duration": parse_time(env("TRIM_DURATION", ""), "Duration"),
        "crf_choice": env("CRF_CHOICE", "auto"),
        "target_choice": env("TARGET_CHOICE", "none"),
        "preset": choice_number(env("PRESET_CHOICE", "6"), 6),
        "opus_kbps": choice_number(env("OPUS_CHOICE", "128k"), 128),
        "subtitles": env("SUBTITLES", "embed"),
        "loudness": env("LOUDNESS", "normalize"),
        "hdr": env("HDR", "keep"),
        "guard_minutes": choice_number(env("GUARD_CHOICE", "180"), 180),
        "output_name": env("OUTPUT_NAME", "auto").strip(),
    }


# ---------------------------------------------------------------- links

def parse_links():
    raw = os.environ.get("VIDEO_URLS", "")
    links = []
    for token in re.split(r"[\s,;]+", raw.strip()):
        if token and token not in links:
            links.append(token)
    if not links:
        raise SystemExit("::error::No video link was provided.")
    if len(links) > 10:
        raise SystemExit(f"::error::You pasted {len(links)} links; the maximum per run is 10.")
    for link in links:
        if not re.match(r"https?://", link):
            raise SystemExit(f"::error::'{link}' does not look like a link (it must start with http:// or https://).")
    matrix = [{"index": i + 1, "url": url} for i, url in enumerate(links)]
    print(json.dumps(matrix))


# ---------------------------------------------------------------- probing

def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_streams", "-show_format", "-show_chapters", str(path)],
        capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def classify(info):
    main_video, pictures, audios, subs = None, [], [], []
    for s in info.get("streams", []):
        kind = s.get("codec_type")
        if kind == "video":
            if s.get("disposition", {}).get("attached_pic"):
                pictures.append(s)
            elif main_video is None:
                main_video = s
        elif kind == "audio":
            audios.append(s)
        elif kind == "subtitle":
            subs.append(s)
    return main_video, pictures, audios, subs


def auto_crf(height):
    if height >= 2000:
        return 32
    if height >= 1300:
        return 31
    if height >= 900:
        return 30
    if height >= 650:
        return 29
    return 28


def detect_black_bars(path, start, duration, width, height):
    """Sample a few moments with cropdetect; return the least aggressive
    crop (largest area) so dark scenes don't cause over-cropping."""
    best = None
    for frac in (0.25, 0.5, 0.75):
        at = start + max(0.0, duration * frac - 2)
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-ss", str(at), "-i", str(path), "-t", "4",
             "-vf", "cropdetect=limit=24:round=2:reset=0", "-an", "-f", "null", "-"],
            capture_output=True, text=True)
        crops = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", proc.stderr)
        if crops:
            w, h, x, y = (int(v) for v in crops[-1])
            if best is None or w * h > best[0] * best[1]:
                best = (w, h, x, y)
    if best and best[0] * best[1] < 0.98 * width * height:
        return best
    return None


def ffmpeg_has_filter(name):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                         capture_output=True, text=True)
    return re.search(rf"\b{name}\b", out.stdout) is not None


# ---------------------------------------------------------------- download

def download(url, cfg):
    WORK.mkdir(exist_ok=True)
    quality = cfg["source_quality"]
    if quality == "best":
        fmt = ("bv*[vcodec^=av01]+ba[acodec=opus]/bv*+ba/b")
    else:
        h = quality.rstrip("p")
        fmt = (f"bv*[height<={h}][vcodec^=av01]+ba[acodec=opus]"
               f"/bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b")
    cmd = ["yt-dlp", "--no-playlist", "--newline", "--retries", "10",
           "--fragment-retries", "10", "--merge-output-format", "mkv",
           "--embed-metadata", "--embed-chapters", "--embed-thumbnail",
           "--write-info-json", "-f", fmt, "-o", str(WORK / "input.%(ext)s")]
    ffmpeg_dir = os.environ.get("FFMPEG_DIR", "")
    if ffmpeg_dir:
        cmd += ["--ffmpeg-location", ffmpeg_dir]
    if cfg["subtitles"].startswith("embed"):
        cmd += ["--embed-subs", "--write-subs", "--write-auto-subs",
                "--sub-langs", "en.*,ur.*", "--convert-subs", "srt"]
    cmd.append(url)
    proc = run_cmd(cmd)
    if proc.returncode != 0:
        raise SystemExit("::error::Download failed. The link may be private, "
                         "age-restricted, DRM-protected, or the site may be "
                         "blocking downloads right now. See the log above.")
    inputs = [p for p in WORK.glob("input.*")
              if p.suffix not in (".json", ".part", ".ytdl")]
    if not inputs:
        raise SystemExit("::error::The download did not produce a video file.")
    title = None
    info_json = WORK / "input.info.json"
    if info_json.exists():
        try:
            title = json.loads(info_json.read_text()).get("title")
        except Exception:
            pass
    return inputs[0], title


# ---------------------------------------------------------------- encoding

def build_video_filter(cfg, video, bars, is_hdr):
    filters = []
    if is_hdr and cfg["hdr"].startswith("convert"):
        if ffmpeg_has_filter("zscale"):
            filters += ["zscale=t=linear:npl=100", "format=gbrpf32le",
                        "zscale=p=bt709", "tonemap=tonemap=hable:desat=0",
                        "zscale=t=bt709:m=bt709:r=tv", "format=yuv420p10le"]
        else:
            log("Warning: this FFmpeg has no zscale, so HDR will be kept as-is.")
    crop = cfg["crop"]
    if bars:
        w, h, x, y = bars
        filters.append(f"crop={w}:{h}:{x}:{y}")
    else:
        ratios = {"16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1),
                  "4:5": (4, 5), "4:3": (4, 3)}
        for label, (rw, rh) in ratios.items():
            if crop.startswith(label):
                filters.append(
                    f"crop='trunc(min(iw,ih*{rw}/{rh})/2)*2'"
                    f":'trunc(min(ih,iw*{rh}/{rw})/2)*2'")
                break
    if cfg["output_resolution"] == "original":
        filters.append("scale='trunc(iw/2)*2':'trunc(ih/2)*2'")
    else:
        out_h = int(cfg["output_resolution"].rstrip("p"))
        filters.append(
            f"scale='trunc(iw*min(1\\,{out_h}/ih)/2)*2'"
            f":'trunc(ih*min(1\\,{out_h}/ih)/2)*2'")
    filters.append("setsar=1")
    return ",".join(filters)


def target_bytes(cfg, input_size):
    choice = cfg["target_choice"]
    if choice.startswith("half"):
        return input_size // 2
    m = re.match(r"under (\d+) MB", choice)
    if m:
        return int(m.group(1)) * 1024 * 1024
    return None


def encode(input_path, title, cfg):
    OUTPUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)
    info = probe(input_path)
    video, pictures, audios, subs = classify(info)
    if video is None:
        raise SystemExit("::error::That file has no video track.")
    if not cfg["subtitles"].startswith("embed"):
        subs = []

    duration = float(info.get("format", {}).get("duration") or 0)
    start = min(cfg["trim_start"], max(0.0, duration - 1)) if duration else cfg["trim_start"]
    out_duration = duration - start
    if cfg["trim_duration"]:
        out_duration = min(out_duration, cfg["trim_duration"])
    if out_duration <= 0:
        raise SystemExit("::error::The trim settings leave nothing to encode.")

    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    is_hdr = video.get("color_transfer") in ("smpte2084", "arib-std-b67")
    input_size = Path(input_path).stat().st_size
    target = target_bytes(cfg, input_size)
    trimming = start > 0 or cfg["trim_duration"] is not None

    bars = None
    if cfg["crop"].startswith("auto"):
        bars = detect_black_bars(input_path, start, out_duration, width, height)
        log(f"Black-bar detection: {bars or 'none found'}")

    out_height_cap = None
    if cfg["output_resolution"] != "original":
        out_height_cap = int(cfg["output_resolution"].rstrip("p"))

    # ---- smart decisions ---------------------------------------------
    reasons = []
    visual_change = bool(bars) or not cfg["crop"].startswith(("none", "auto"))
    if out_height_cap and height > out_height_cap:
        visual_change = True
    if is_hdr and cfg["hdr"].startswith("convert"):
        visual_change = True

    if cfg["mode"].startswith("always"):
        encode_video = True
        reasons.append("Always-re-encode mode was chosen.")
    elif video.get("codec_name") != "av1":
        encode_video = True
        reasons.append(f"Source video is {video.get('codec_name')}, not AV1.")
    elif visual_change:
        encode_video = True
        reasons.append("Crop/resize/HDR conversion was requested.")
    elif trimming:
        encode_video = True
        reasons.append("Trimming needs a re-encode for an exact cut.")
    elif target and input_size > target:
        encode_video = True
        reasons.append("Source is bigger than the target size.")
    else:
        encode_video = False
        reasons.append("Source is already AV1 with nothing to change: "
                       "copying the video as-is (fast, no quality loss).")

    encode_audio = []
    for a in audios:
        src_kbps = int(a.get("bit_rate") or 0) // 1000
        need = (a.get("codec_name") != "opus"
                or cfg["loudness"].startswith("normalize")
                or (src_kbps and src_kbps > cfg["opus_kbps"] * 1.5)
                or trimming)
        encode_audio.append(need)
    if audios and not any(encode_audio):
        reasons.append("Audio is already Opus: copying it as-is.")

    crf = None
    if cfg["crf_choice"].startswith("auto"):
        crf = auto_crf(min(height, out_height_cap or height))
    else:
        crf = choice_number(cfg["crf_choice"], 30)

    video_bps = None
    if target and encode_video:
        audio_bps = cfg["opus_kbps"] * 1000 * max(1, len(audios))
        video_bps = int(target * 8 * 0.95 / out_duration) - audio_bps
        if video_bps < 50000:
            raise SystemExit(
                f"::error::A {human_size(target)} target is too small for a "
                f"{human_time(out_duration)} video. Pick a bigger target or trim it.")

    # Cover art: MKV keeps it as an attachment, not a video stream, so
    # extract it and re-attach it to the output.
    cover = None
    if pictures:
        pic = pictures[0]
        ext, mime = ("png", "image/png") if pic.get("codec_name") == "png" \
            else ("jpg", "image/jpeg")
        cover_path = WORK / f"cover.{ext}"
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(input_path), "-map", f"0:{pic['index']}",
             "-c", "copy", str(cover_path)], capture_output=True)
        if proc.returncode == 0 and cover_path.exists():
            cover = (cover_path, ext, mime)

    # ---- output name ---------------------------------------------------
    name = cfg["output_name"]
    if not name or name.lower().startswith("auto"):
        name = title or Path(input_path).stem
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" ._-")[:120] or "video"
    output_path = OUTPUT / f"{safe}.mkv"

    # ---- ffmpeg command builder ---------------------------------------
    def build_cmd(out_path, seg_start, seg_duration):
        cmd = ["ffmpeg", "-hide_banner", "-y", "-ss", str(seg_start),
               "-i", str(input_path)]
        if seg_duration:
            cmd += ["-t", str(seg_duration)]
        cmd += ["-map", f"0:{video['index']}"]
        for a in audios:
            cmd += ["-map", f"0:{a['index']}"]
        for s in subs:
            cmd += ["-map", f"0:{s['index']}"]
        cmd += ["-map_metadata", "0", "-map_chapters", "0"]

        if encode_video:
            cmd += ["-filter:v:0", build_video_filter(cfg, video, bars, is_hdr),
                    "-c:v:0", "libsvtav1", "-preset", str(cfg["preset"]),
                    "-pix_fmt", "yuv420p10le"]
            if video_bps:
                cmd += ["-b:v", str(video_bps),
                        "-maxrate", str(int(video_bps * 1.5)),
                        "-bufsize", str(video_bps * 2)]
            else:
                cmd += ["-crf", str(crf)]
            if is_hdr and cfg["hdr"].startswith("convert"):
                # Tag the tonemapped output as standard SDR (BT.709).
                cmd += ["-svtav1-params",
                        "color-primaries=1:transfer-characteristics=1:"
                        "matrix-coefficients=1"]
            elif is_hdr:
                # Keep HDR: SVT-AV1 only writes color tags via its own
                # parameters (plain -color_* options are dropped).
                primaries = {"bt2020": 9, "bt709": 1}.get(
                    video.get("color_primaries"), 9)
                transfer = {"smpte2084": 16, "arib-std-b67": 18}.get(
                    video.get("color_transfer"), 16)
                matrix = {"bt2020nc": 9, "bt709": 1}.get(
                    video.get("color_space"), 9)
                cmd += ["-svtav1-params",
                        f"color-primaries={primaries}:"
                        f"transfer-characteristics={transfer}:"
                        f"matrix-coefficients={matrix}"]
        else:
            cmd += ["-c:v:0", "copy"]

        if True:
            for i, need in enumerate(encode_audio):
                if need:
                    if cfg["loudness"].startswith("normalize"):
                        cmd += [f"-filter:a:{i}",
                                "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000"]
                    cmd += [f"-c:a:{i}", "libopus", f"-b:a:{i}",
                            f"{cfg['opus_kbps']}k", "-vbr", "on",
                            "-application", "audio"]
                else:
                    cmd += [f"-c:a:{i}", "copy"]
            for i, s in enumerate(subs):
                codec = s.get("codec_name")
                # Text subtitles become SRT (MKV-friendly); image subs copy.
                cmd += [f"-c:s:{i}", "copy" if codec in
                        ("ass", "ssa", "subrip", "srt", "hdmv_pgs_subtitle",
                         "dvd_subtitle") else "srt"]
            pass
        if title:
            cmd += ["-metadata", f"title={title}"]
        if cover:
            cover_path, ext, mime = cover
            cmd += ["-attach", str(cover_path),
                    "-metadata:s:t:0", f"mimetype={mime}",
                    "-metadata:s:t:0", f"filename=cover.{ext}"]
        cmd.append(str(out_path))
        return cmd

    report = {
        "title": title or Path(input_path).name,
        "source": f"{video.get('codec_name')} {width}x{height}"
                  + (f", {len(audios)} audio track(s)" if audios else ", no audio")
                  + (f", {len(subs)} subtitle track(s)" if subs else "")
                  + (", HDR" if is_hdr else ""),
        "source_size": input_size,
        "duration": out_duration,
        "reasons": reasons,
        "settings": (f"CRF {crf}" if not video_bps else
                     f"target {human_size(target)}") +
                    f", preset {cfg['preset']}, Opus {cfg['opus_kbps']}k",
    }

    # ---- preview / estimate -------------------------------------------
    estimate = None
    preview_path = WORK / "preview.mkv"
    want_preview = encode_video and (
        cfg["mode"].startswith("preview") or out_duration > 60)
    if want_preview:
        sample = min(12.0, out_duration)
        sample_start = start + max(0.0, (out_duration - sample) / 3)
        log(f"Encoding a {sample:.0f}s preview sample to estimate size/time...")
        t0 = time.time()
        proc = run_cmd(build_cmd(preview_path, sample_start, sample))
        elapsed = max(0.1, time.time() - t0)
        if proc.returncode != 0:
            raise SystemExit("::error::The preview encode failed; see the log above.")
        est_seconds = elapsed * out_duration / sample
        est_size = (target if video_bps else
                    int(preview_path.stat().st_size * out_duration / sample))
        estimate = (est_size, est_seconds)
        report["estimate"] = estimate
        log(f"Estimate for the full video: about {human_size(est_size)}, "
            f"about {human_time(est_seconds)} of encoding.")

    if cfg["mode"].startswith("preview"):
        final = OUTPUT / f"{safe} (preview).mkv"
        shutil.copyfile(preview_path, final)
        report["output"] = final
        report["note"] = ("Preview only: this is a short sample. Run again in "
                          "Smart mode for the full video.")
        write_report(report)
        return

    if estimate and cfg["guard_minutes"] < 330:
        est_minutes = estimate[1] / 60
        if est_minutes > cfg["guard_minutes"]:
            if preview_path.exists():
                shutil.copyfile(preview_path, OUTPUT / f"{safe} (preview).mkv")
            report["note"] = (
                f"Stopped before the full encode: it would take about "
                f"{human_time(estimate[1])}, over your {cfg['guard_minutes']}-minute "
                f"guard. Raise the guard, pick a faster preset (higher number), "
                f"a lower output resolution, or trim the video, then run again. "
                f"The preview sample is in the artifact so you can check quality.")
            write_report(report)
            raise SystemExit("::error::" + report["note"])

    # ---- full encode ----------------------------------------------------
    # Target-size mode uses bitrate control, then checks the real size and
    # re-encodes once with a corrected bitrate if it overshot. (FFmpeg's
    # two-pass stats for libsvtav1 are unreliable, so we self-correct.)
    t0 = time.time()
    proc = run_cmd(build_cmd(output_path, start, out_duration))
    if proc.returncode != 0:
        raise SystemExit("::error::Encoding failed; see the log above.")
    if video_bps and target and output_path.stat().st_size > target:
        actual = output_path.stat().st_size
        audio_bytes = cfg["opus_kbps"] * 125 * out_duration * max(1, len(audios))
        scale = max(0.1, (target - audio_bytes) / max(1, actual - audio_bytes))
        video_bps = int(video_bps * scale)
        log(f"First encode was {human_size(actual)}, over the "
            f"{human_size(target)} target. Re-encoding with a corrected "
            f"bitrate ({video_bps // 1000} kbps)...")
        proc = run_cmd(build_cmd(output_path, start, out_duration))
        if proc.returncode != 0:
            raise SystemExit("::error::Encoding failed; see the log above.")

    report["output"] = output_path
    report["encode_seconds"] = time.time() - t0
    write_report(report)
    log(f"Done: {output_path} ({human_size(output_path.stat().st_size)})")


def write_report(report):
    lines = [f"# {report['title']}", "",
             f"- Source: {report['source']}, {human_size(report['source_size'])}, "
             f"{human_time(report['duration'])}",
             f"- Settings: {report['settings']}"]
    for r in report["reasons"]:
        lines.append(f"- Decision: {r}")
    if report.get("estimate"):
        size, seconds = report["estimate"]
        lines.append(f"- Estimate before encoding: about {human_size(size)}, "
                     f"about {human_time(seconds)} (rough, ±30%)")
    if report.get("output"):
        out = Path(report["output"])
        if out.exists():
            size = out.stat().st_size
            saved = ""
            if report["source_size"]:
                pct = 100 * (1 - size / report["source_size"])
                saved = f" ({abs(pct):.0f}% {'smaller' if pct >= 0 else 'bigger'} than source)"
            lines.append(f"- Result: **{out.name}**, {human_size(size)}{saved}")
    if report.get("encode_seconds"):
        lines.append(f"- Encoding took {human_time(report['encode_seconds'])}")
    if report.get("note"):
        lines += ["", report["note"]]
    text = "\n".join(lines) + "\n"
    OUTPUT.mkdir(exist_ok=True)
    (OUTPUT / "report.md").write_text(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(text + "\n")
    log("\n" + text)


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cmd = sys.argv[1]
    if cmd == "parse-links":
        parse_links()
    elif cmd == "run":
        cfg = settings()
        path, title = download(sys.argv[2], cfg)
        encode(path, title, cfg)
    elif cmd == "encode-file":
        encode(Path(sys.argv[2]), None, settings())
    else:
        raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
