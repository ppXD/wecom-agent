"""Zero-UI offline voice transcription for cached WeCom voice files (SILK_V3 / AMR / MP3 / WAV).

Completely avoids WeCom UI right-click focus stealing by decoding plaintext cached voice files
from `Caches/Voices/` and running local ASR (Whisper CLI if installed, or macOS native
`Speech.framework` via `/usr/bin/swift` with on-device recognition).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional


_MACOS_SPEECH_SWIFT = r"""
import Foundation
import Speech

let args = CommandLine.arguments
guard args.count >= 2 else {
    fputs("{\"ok\":false,\"error\":\"missing_wav_path\"}\n", stdout)
    exit(0)
}
let wavPath = args[1]
let localeId = args.count >= 3 ? args[2] : "zh-CN"
let url = URL(fileURLWithPath: wavPath)

guard let recognizer = SFSpeechRecognizer(locale: Locale(identifier: localeId)), recognizer.isAvailable else {
    fputs("{\"ok\":false,\"error\":\"recognizer_unavailable\"}\n", stdout)
    exit(0)
}

let sem = DispatchSemaphore(value: 0)
var authStatus = SFSpeechRecognizer.authorizationStatus()
if authStatus == .notDetermined {
    SFSpeechRecognizer.requestAuthorization { st in
        authStatus = st
        sem.signal()
    }
    _ = sem.wait(timeout: .now() + 5.0)
}
guard authStatus == .authorized else {
    fputs("{\"ok\":false,\"error\":\"speech_auth_denied\"}\n", stdout)
    exit(0)
}

let req = SFSpeechURLRecognitionRequest(url: url)
req.shouldReportPartialResults = false
if recognizer.supportsOnDeviceRecognition {
    req.requiresOnDeviceRecognition = true
}

let done = DispatchSemaphore(value: 0)
var finalText = ""
var errMsg = ""
var finished = false
_ = recognizer.recognitionTask(with: req) { result, error in
    if finished { return }
    if let r = result, r.isFinal {
        finalText = r.bestTranscription.formattedString
        finished = true
        done.signal()
    } else if let e = error {
        errMsg = e.localizedDescription
        finished = true
        done.signal()
    }
}

let waitRes = done.wait(timeout: .now() + 25.0)
if waitRes == .timedOut {
    fputs("{\"ok\":false,\"error\":\"timeout\"}\n", stdout)
    exit(0)
}
let outObj: [String: Any] = [
    "ok": !finalText.isEmpty,
    "text": finalText,
    "error": errMsg,
    "on_device": recognizer.supportsOnDeviceRecognition,
]
if let data = try? JSONSerialization.data(withJSONObject: outObj),
   let s = String(data: data, encoding: .utf8) {
    fputs(s + "\n", stdout)
}
"""


def is_silk_v3_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(12)
        return head.startswith(b"\x02#!SILK_V3") or head.startswith(b"#!SILK_V3")
    except OSError:
        return False


def strip_wechat_silk_header(src_path: Path, dst_path: Path) -> Path:
    """Strip WeChat/WeCom's leading 0x02 byte before `#!SILK_V3` for standard SILK decoders."""
    raw = src_path.read_bytes()
    if raw.startswith(b"\x02#!SILK_V3"):
        raw = raw[1:]
    dst_path.write_bytes(raw)
    return dst_path


def _find_silk_decoder_bin() -> Optional[str]:
    env_bin = os.environ.get("WECOM_AGENT_SILK_DECODER", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("silk_v3_decoder", "silk-v3-decoder", "silk_decoder"):
        found = shutil.which(name)
        if found:
            return found
    return None


def decode_voice_to_wav(src_path: Path, out_wav: Path) -> Dict[str, Any]:
    """Decode cached WeCom voice (`SILK_V3`, `AMR`, `MP3`, `M4A`, `WAV`, `OGG`) into 16kHz mono PCM WAV."""
    if not src_path.is_file():
        return {"ok": False, "error": "file_not_found"}

    try:
        head = src_path.read_bytes()[:12]
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

    # Already a WAV file
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        shutil.copy2(src_path, out_wav)
        return {"ok": True, "decoder": "passthrough_wav", "wav_path": str(out_wav)}

    ffmpeg = shutil.which("ffmpeg")

    # SILK_V3 (.dat / .silk)
    if head.startswith(b"\x02#!SILK_V3") or head.startswith(b"#!SILK_V3"):
        with tempfile.TemporaryDirectory(prefix="wecom_silk_") as tmp:
            tmp_dir = Path(tmp)
            pcm_path = tmp_dir / "voice.pcm"

            # 1. Optional Python `pilk` package (pure C extension, handles 0x02 header natively)
            try:
                import pilk  # type: ignore[import-not-found]

                sample_rate = int(pilk.decode(str(src_path), str(pcm_path)) or 24000)
                if pcm_path.is_file() and pcm_path.stat().st_size > 0 and ffmpeg:
                    proc = subprocess.run(
                        [ffmpeg, "-y", "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", str(pcm_path), "-ar", "16000", "-ac", "1", str(out_wav)],
                        capture_output=True,
                        timeout=20.0,
                        check=False,
                    )
                    if proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
                        return {"ok": True, "decoder": "pilk+ffmpeg", "wav_path": str(out_wav)}
            except Exception:
                pass

            # 2. Optional `silk_v3_decoder` binary on PATH or WECOM_AGENT_SILK_DECODER
            dec_bin = _find_silk_decoder_bin()
            if dec_bin and ffmpeg:
                clean_silk = strip_wechat_silk_header(src_path, tmp_dir / "clean.silk")
                proc_dec = subprocess.run(
                    [dec_bin, str(clean_silk), str(pcm_path), "-Fs_API", "24000"],
                    capture_output=True,
                    timeout=20.0,
                    check=False,
                )
                if proc_dec.returncode == 0 and pcm_path.is_file() and pcm_path.stat().st_size > 0:
                    proc_ff = subprocess.run(
                        [ffmpeg, "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(pcm_path), "-ar", "16000", "-ac", "1", str(out_wav)],
                        capture_output=True,
                        timeout=20.0,
                        check=False,
                    )
                    if proc_ff.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
                        return {"ok": True, "decoder": "silk_v3_decoder+ffmpeg", "wav_path": str(out_wav)}

            return {
                "ok": False,
                "error": "silk_decoder_missing",
                "detail": "Install optional `pilk` or `silk_v3_decoder` (or set WECOM_AGENT_SILK_DECODER) to decode WeCom SILK_V3 .dat files offline.",
            }

    # Standard audio formats (AMR, MP3, M4A, OGG, FLAC, AAC) via ffmpeg
    if not ffmpeg:
        return {"ok": False, "error": "ffmpeg_missing"}
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(src_path), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(out_wav)],
        capture_output=True,
        timeout=25.0,
        check=False,
    )
    if proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44:
        return {"ok": True, "decoder": "ffmpeg", "wav_path": str(out_wav)}
    return {"ok": False, "error": "ffmpeg_decode_failed"}


def transcribe_wav_whisper(wav_path: Path, *, language: str = "zh", timeout_s: float = 90.0) -> Optional[Dict[str, Any]]:
    """Run local whisper CLI (`mlx_whisper` / `whisper-cli` / `whisper`) if installed."""
    for bin_name in ("mlx_whisper", "whisper"):
        exe = shutil.which(bin_name)
        if not exe:
            continue
        with tempfile.TemporaryDirectory(prefix="wecom_wh_") as tmp:
            cmd = [exe, str(wav_path), "--output-format" if bin_name == "mlx_whisper" else "--output_format", "txt", "--output-dir" if bin_name == "mlx_whisper" else "--output_dir", tmp, "--language", language]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
                txt_file = Path(tmp) / f"{wav_path.stem}.txt"
                if proc.returncode == 0 and txt_file.is_file():
                    text = txt_file.read_text(encoding="utf-8", errors="replace").strip()
                    if text:
                        return {"ok": True, "text": text, "engine": bin_name}
            except Exception:
                continue
    return None


def transcribe_wav_macos_speech(wav_path: Path, *, locale: str = "zh-CN", timeout_s: float = 35.0) -> Optional[Dict[str, Any]]:
    """Run macOS native `Speech.framework` (`SFSpeechRecognizer`) headless via `/usr/bin/swift` (zero UI / zero focus)."""
    swift_bin = shutil.which("swift")
    if not swift_bin or not Path("/System/Library/Frameworks/Speech.framework").exists():
        return None
    with tempfile.TemporaryDirectory(prefix="wecom_speech_") as tmp:
        script = Path(tmp) / "asr.swift"
        script.write_text(_MACOS_SPEECH_SWIFT, encoding="utf-8")
        try:
            proc = subprocess.run(
                [swift_bin, str(script), str(wav_path), locale],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
            if not lines:
                return None
            payload = json.loads(lines[-1])
            if payload.get("ok") and str(payload.get("text") or "").strip():
                return {
                    "ok": True,
                    "text": str(payload["text"]).strip(),
                    "engine": "macos_speech_on_device" if payload.get("on_device") else "macos_speech",
                }
        except Exception:
            return None
    return None


def transcribe_voice_file(voice_path: Path, *, locale: str = "zh-CN") -> Optional[Dict[str, Any]]:
    """Decode a cached WeCom voice file and transcribe it 100% offline in the background."""
    with tempfile.TemporaryDirectory(prefix="wecom_asr_") as tmp:
        wav_path = Path(tmp) / "voice.wav"
        dec = decode_voice_to_wav(voice_path, wav_path)
        if not dec.get("ok"):
            return None
        lang = locale.split("-")[0].lower() if locale else "zh"
        wh = transcribe_wav_whisper(wav_path, language=lang)
        if wh and wh.get("text"):
            return {"text": wh["text"], "engine": wh["engine"], "decoder": dec.get("decoder", ""), "source": "offline_voice_asr"}
        sp = transcribe_wav_macos_speech(wav_path, locale=locale)
        if sp and sp.get("text"):
            return {"text": sp["text"], "engine": sp["engine"], "decoder": dec.get("decoder", ""), "source": "offline_voice_asr"}
    return None


def offline_asr_capabilities() -> Dict[str, Any]:
    """Report which zero-UI offline voice decoders and ASR engines are available on this host."""
    has_pilk = False
    try:
        import pilk  # type: ignore[import-not-found]  # noqa: F401

        has_pilk = True
    except Exception:
        pass
    return {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "silk_pilk": has_pilk,
        "silk_cli": bool(_find_silk_decoder_bin()),
        "whisper_cli": bool(shutil.which("mlx_whisper") or shutil.which("whisper")),
        "macos_speech": bool(shutil.which("swift") and Path("/System/Library/Frameworks/Speech.framework").exists()),
    }
