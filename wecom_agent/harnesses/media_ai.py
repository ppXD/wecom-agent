"""Local zero-UI multimedia extraction for AI analysis (Video ASR + Keyframe OCR, Image OCR, Office/PDF docs).

Uses only Python stdlib + local macOS native frameworks (Vision `VNRecognizeTextRequest`,
`Speech.framework` via `voice_asr.py`, `PDFKit`) and optional Homebrew CLIs (`ffmpeg`, `ffprobe`,
`pdftotext`, `tesseract`, `whisper`). Zero external Python dependencies, zero mouse/focus stealing.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

_MACOS_VISION_OCR_SWIFT = r"""
import Foundation
import Vision
import AppKit

let args = Array(CommandLine.arguments.dropFirst())
var results: [[String: Any]] = []

for imgPath in args {
    let url = URL(fileURLWithPath: imgPath)
    guard let nsImg = NSImage(contentsOf: url),
          let cgImg = nsImg.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        results.append(["path": imgPath, "ok": false, "text": "", "error": "cannot_load_image"])
        continue
    }
    var lines: [String] = []
    var errMsg = ""
    let req = VNRecognizeTextRequest { request, error in
        if let e = error {
            errMsg = e.localizedDescription
            return
        }
        guard let obs = request.results as? [VNRecognizedTextObservation] else { return }
        for item in obs {
            if let top = item.topCandidates(1).first {
                let s = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
                if !s.isEmpty { lines.append(s) }
            }
        }
    }
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = true
    req.recognitionLanguages = ["zh-Hant", "zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
    do {
        try handler.perform([req])
        results.append(["path": imgPath, "ok": errMsg.isEmpty, "text": lines.joined(separator: "\n"), "error": errMsg])
    } catch {
        results.append(["path": imgPath, "ok": false, "text": "", "error": error.localizedDescription])
    }
}

if let data = try? JSONSerialization.data(withJSONObject: results),
   let out = String(data: data, encoding: .utf8) {
    fputs(out + "\n", stdout)
}
"""


def _fmt_ts(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def batch_ocr_images_local(image_paths: List[str], timeout_s: float = 30.0) -> List[Dict[str, Any]]:
    """Run local OCR on one or more images (batched macOS Vision Swift first, tesseract fallback)."""
    valid_paths = [str(Path(p).expanduser()) for p in image_paths if p and Path(p).expanduser().is_file()]
    if not valid_paths:
        return []

    # 1. Batched macOS native Vision Framework (accurate Traditional/Simplified Chinese + English!)
    if sys.platform == "darwin":
        swift = shutil.which("swift") or ("/usr/bin/swift" if Path("/usr/bin/swift").is_file() else None)
        if swift:
            try:
                with tempfile.TemporaryDirectory(prefix="wecom_vocr_") as tmp:
                    script = Path(tmp) / "ocr.swift"
                    script.write_text(_MACOS_VISION_OCR_SWIFT, encoding="utf-8")
                    proc = subprocess.run(
                        [swift, str(script), *valid_paths],
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                    out_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("[")]
                    if out_lines:
                        parsed = json.loads(out_lines[-1])
                        if isinstance(parsed, list) and parsed:
                            return [
                                {
                                    "path": str(item.get("path") or ""),
                                    "ok": bool(item.get("ok")),
                                    "text": str(item.get("text") or "").strip(),
                                    "engine": "macos_vision",
                                }
                                for item in parsed
                                if isinstance(item, dict)
                            ]
            except Exception:
                pass

    # 2. Fallback: Tesseract CLI
    tess = shutil.which("tesseract")
    if tess:
        results: List[Dict[str, Any]] = []
        for p in valid_paths:
            text = ""
            for lang in ("chi_sim+eng", "eng"):
                try:
                    proc = subprocess.run(
                        [tess, p, "stdout", "-l", lang],
                        capture_output=True,
                        text=True,
                        timeout=15.0,
                        check=False,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        text = proc.stdout.strip()
                        break
                except Exception:
                    continue
            results.append({"path": p, "ok": bool(text), "text": text, "engine": "tesseract"})
        return results

    return [{"path": p, "ok": False, "text": "", "engine": "none"} for p in valid_paths]


def ocr_image_local(image_path: str) -> Dict[str, Any]:
    res = batch_ocr_images_local([image_path])
    if res:
        return res[0]
    return {"path": image_path, "ok": False, "text": "", "engine": "none"}


def encode_image_data_url(image_path: str, max_bytes: int = 2_500_000) -> Optional[str]:
    """Encode an image as a data URL for multimodal OpenAI-compatible vision APIs (resizes via ffmpeg if huge)."""
    p = Path(image_path).expanduser()
    if not p.is_file():
        return None
    mime, _ = mimetypes.guess_type(str(p))
    if not mime or not mime.startswith("image/"):
        head = p.read_bytes()[:12]
        if head.startswith(b"\x89PNG"):
            mime = "image/png"
        elif head.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            mime = "image/jpeg"
    raw = p.read_bytes()
    if len(raw) > max_bytes:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            try:
                with tempfile.TemporaryDirectory(prefix="wecom_img_") as tmp:
                    out_jpg = Path(tmp) / "resized.jpg"
                    proc = subprocess.run(
                        [ffmpeg, "-y", "-i", str(p), "-vf", "scale='min(1280,iw)':-1", "-q:v", "4", str(out_jpg)],
                        capture_output=True,
                        timeout=10.0,
                        check=False,
                    )
                    if proc.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size <= max_bytes:
                        raw = out_jpg.read_bytes()
                        mime = "image/jpeg"
            except Exception:
                pass
    if len(raw) > max_bytes:
        return None
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def probe_video_metadata(video_path: str) -> Dict[str, Any]:
    """Read video duration, resolution, codec, and audio presence via `ffprobe`."""
    p = Path(video_path).expanduser()
    meta: Dict[str, Any] = {
        "filename": p.name,
        "path": str(p),
        "size_bytes": p.stat().st_size if p.is_file() else 0,
        "duration_seconds": 0.0,
        "resolution": "",
        "has_audio": False,
        "video_codec": "",
        "audio_codec": "",
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not p.is_file():
        return meta
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(p)],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return meta
        info = json.loads(proc.stdout)
        fmt = info.get("format") or {}
        if fmt.get("duration"):
            meta["duration_seconds"] = round(float(fmt["duration"]), 2)
        for st in info.get("streams") or []:
            ctype = st.get("codec_type")
            if ctype == "video" and not meta["video_codec"]:
                meta["video_codec"] = str(st.get("codec_name") or "")
                w, h = st.get("width"), st.get("height")
                if w and h:
                    meta["resolution"] = f"{w}×{h}"
                if not meta["duration_seconds"] and st.get("duration"):
                    meta["duration_seconds"] = round(float(st["duration"]), 2)
            elif ctype == "audio":
                meta["has_audio"] = True
                meta["audio_codec"] = str(st.get("codec_name") or "")
    except Exception:
        pass
    return meta


def extract_video_context(
    video_path: str,
    *,
    include_transcript: bool = True,
    include_keyframes_ocr: bool = True,
    max_frames: int = 5,
    locale: str = "zh-CN",
) -> Dict[str, Any]:
    """Extract metadata, local speech transcript (audio track), and keyframe Vision OCR from a local video."""
    p = Path(video_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"找不到本機影片檔案：{p}")

    meta = probe_video_metadata(str(p))
    dur = float(meta.get("duration_seconds") or 0.0)
    ffmpeg = shutil.which("ffmpeg")
    transcript = ""
    asr_engine = ""
    asr_error = ""
    keyframe_ocr: List[Dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="wecom_vid_ai_") as tmp:
        tmp_dir = Path(tmp)

        # 1. Audio track extraction + local offline ASR (Whisper CLI -> macOS Speech.framework)
        if include_transcript and meta.get("has_audio") and ffmpeg:
            try:
                from ..adapters.wecom_mac.voice_asr import transcribe_wav_macos_speech, transcribe_wav_whisper

                # Split long videos into <=50s chunks for macOS SFSpeechRecognizer compatibility (max ~60s per request)
                chunk_len = 50.0
                max_total_s = min(dur if dur > 0 else 50.0, 250.0)
                num_chunks = max(1, int((max_total_s + chunk_len - 1) // chunk_len)) if dur > chunk_len else 1
                lang = locale.split("-")[0].lower() if locale else "zh"
                tx_parts: List[str] = []
                for ci in range(num_chunks):
                    start_s = ci * chunk_len
                    wav_path = tmp_dir / f"audio_{ci}.wav"
                    cmd = [ffmpeg, "-y", "-ss", str(start_s)]
                    if num_chunks > 1:
                        cmd.extend(["-t", str(chunk_len)])
                    cmd.extend(["-i", str(p), "-vn", "-ar", "16000", "-ac", "1", str(wav_path)])
                    proc = subprocess.run(cmd, capture_output=True, timeout=30.0, check=False)
                    if proc.returncode == 0 and wav_path.is_file() and wav_path.stat().st_size > 100:
                        asr = transcribe_wav_whisper(wav_path, language=lang) or transcribe_wav_macos_speech(wav_path, locale=locale)
                        if asr and asr.get("ok") and asr.get("text"):
                            asr_engine = str(asr.get("engine") or "local_asr")
                            prefix = f"[{_fmt_ts(start_s)}] " if num_chunks > 1 else ""
                            tx_parts.append(f"{prefix}{str(asr['text']).strip()}")
                        elif not asr_error:
                            asr_error = "speech_unavailable_or_silent"
                transcript = "\n".join(tx_parts).strip()
            except Exception as exc:
                asr_error = str(exc)

        # 2. Sample evenly spaced keyframes & run batched macOS Vision OCR (captures slides, demos, subtitles!)
        if include_keyframes_ocr and ffmpeg:
            n_frames = max(1, min(max_frames, 6))
            if dur <= 2.0:
                timestamps = [0.2]
            else:
                step = dur / (n_frames + 1)
                timestamps = [round(step * (i + 1), 2) for i in range(n_frames)]
            frame_entries: List[tuple[float, Path]] = []
            for idx, ts in enumerate(timestamps):
                jpg = tmp_dir / f"frame_{idx}.jpg"
                proc = subprocess.run(
                    [ffmpeg, "-y", "-ss", str(ts), "-i", str(p), "-frames:v", "1", "-q:v", "4", str(jpg)],
                    capture_output=True,
                    timeout=12.0,
                    check=False,
                )
                if proc.returncode == 0 and jpg.is_file() and jpg.stat().st_size > 200:
                    frame_entries.append((ts, jpg))

            if frame_entries:
                ocr_res = batch_ocr_images_local([str(fp) for _, fp in frame_entries], timeout_s=30.0)
                seen_norm = set()
                for (ts, _), item in zip(frame_entries, ocr_res):
                    txt = str(item.get("text") or "").strip()
                    norm = re.sub(r"\s+", "", txt)[:160]
                    if txt and norm not in seen_norm:
                        seen_norm.add(norm)
                        keyframe_ocr.append({"timestamp": _fmt_ts(ts), "text": txt[:800]})

    # Build rich structured context string for the Local Harness / LLM
    ctx_parts: List[str] = [
        f"檔案：{meta['filename']}",
        f"長度：{_fmt_ts(dur)}（{dur:.1f} 秒）" + (f"｜解析度：{meta['resolution']}" if meta.get("resolution") else "") + f"｜音軌：{'有' if meta.get('has_audio') else '無（靜音錄屏）'}",
    ]
    if transcript:
        ctx_parts.append(f"\n【語音轉寫逐字稿（{asr_engine or 'local'}）】\n{transcript}")
    elif meta.get("has_audio"):
        ctx_parts.append(f"\n【語音轉寫】未能取得語音文字（{asr_error or '本機尚未安裝 Whisper 或未授權語音辨識，已改以畫面 OCR 輔助分析'}）")

    if keyframe_ocr:
        kf_lines = "\n".join(f"- [{k['timestamp']}] {k['text'].replace(chr(10), ' / ')}" for k in keyframe_ocr)
        ctx_parts.append(f"\n【關鍵畫面 OCR 文字（共 {len(keyframe_ocr)} 幀）】\n{kf_lines}")
    elif not transcript:
        ctx_parts.append("\n【畫面文字】未在關鍵幀中偵測到文字內容（可能為純動態畫面或實拍片段）。")

    return {
        **meta,
        "transcript": transcript,
        "asr_engine": asr_engine,
        "asr_error": asr_error,
        "keyframe_ocr": keyframe_ocr,
        "combined_context": "\n".join(ctx_parts),
    }


def extract_document_text(file_path: str, max_chars: int = 18000) -> str:
    """Safely extract readable text from .txt/.md/.code/.docx/.pptx/.xlsx/.pdf using stdlib + local CLIs."""
    p = Path(file_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"找不到本機檔案：{p}")
    size = p.stat().st_size
    if size > 30 * 1024 * 1024:
        raise ValueError("檔案超過 30MB，無法直接文字解析。")

    ext = p.suffix.lower()
    if ext == ".pptx":
        slides_txt: List[str] = []
        with zipfile.ZipFile(str(p), "r") as zf:
            slide_names = sorted(
                (n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)),
                key=lambda s: int(re.search(r"(\d+)", Path(s).stem).group(1)),  # type: ignore[union-attr]
            )
            for idx, sname in enumerate(slide_names, 1):
                root = ET.fromstring(zf.read(sname))
                texts = [el.text.strip() for el in root.iter() if el.tag.endswith("}t") and el.text and el.text.strip()]
                if texts:
                    slides_txt.append(f"[投影片 {idx}]\n" + " ".join(texts))
        joined = "\n\n".join(slides_txt)
        return joined[:max_chars] if joined else "(簡報中未解析到純文字內容)"

    if ext == ".docx":
        with zipfile.ZipFile(str(p), "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return "(無法讀取 docx 正文)"
            root = ET.fromstring(zf.read("word/document.xml"))
            paras: List[str] = []
            for p_el in root.iter():
                if p_el.tag.endswith("}p"):
                    runs = [t.text for t in p_el.iter() if t.tag.endswith("}t") and t.text]
                    if runs:
                        paras.append("".join(runs).strip())
        joined = "\n".join(paras)
        return joined[:max_chars] if joined else "(文件中未解析到純文字內容)"

    if ext == ".xlsx":
        with zipfile.ZipFile(str(p), "r") as zf:
            shared: List[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sroot.iter():
                    if si.tag.endswith("}si"):
                        parts = [t.text for t in si.iter() if t.tag.endswith("}t") and t.text]
                        shared.append("".join(parts))
            sheet_names = sorted(n for n in zf.namelist() if re.match(r"^xl/worksheets/sheet\d+\.xml$", n))[:5]
            out_blocks: List[str] = []
            for sidx, sname in enumerate(sheet_names, 1):
                root = ET.fromstring(zf.read(sname))
                rows_txt: List[str] = []
                for row in root.iter():
                    if not row.tag.endswith("}row"):
                        continue
                    vals: List[str] = []
                    for c in row:
                        if not c.tag.endswith("}c"):
                            continue
                        ctype = c.attrib.get("t", "")
                        v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text is not None:
                            if ctype == "s" and v_el.text.isdigit() and int(v_el.text) < len(shared):
                                vals.append(shared[int(v_el.text)])
                            else:
                                vals.append(v_el.text)
                        else:
                            t_inline = [t.text for t in c.iter() if t.tag.endswith("}t") and t.text]
                            if t_inline:
                                vals.append("".join(t_inline))
                    if any(v.strip() for v in vals):
                        rows_txt.append(" | ".join(v.strip() for v in vals))
                    if len(rows_txt) >= 120:
                        break
                if rows_txt:
                    out_blocks.append(f"[工作表 {sidx}]\n" + "\n".join(rows_txt))
        joined = "\n\n".join(out_blocks)
        return joined[:max_chars] if joined else "(試算表中未解析到文字資料)"

    if ext == ".pdf":
        pdftotext = shutil.which("pdftotext")
        if pdftotext:
            try:
                proc = subprocess.run(
                    [pdftotext, "-layout", str(p), "-"],
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return proc.stdout.strip()[:max_chars]
            except Exception:
                pass
        return f"(PDF 檔案：{p.name}，未能解析出純文字，可能為掃描影印版 PDF)"

    raw_bytes = p.read_bytes()[: max_chars * 4]
    if b"\x00" in raw_bytes[:1024]:
        return f"(二進位檔案：{p.name}，大小 {size} bytes)"
    return raw_bytes.decode("utf-8", errors="replace")[:max_chars]
