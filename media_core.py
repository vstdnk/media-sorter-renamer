#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
media_core.py — движок конвертации медиафайлов, без пользовательского интерфейса.

Рекурсивно обходит папку и:
  * конвертирует изображения (jpg, png, bmp, tiff, gif) в lossless WebP;
  * конвертирует всё видео, кроме mp4 (wmv, mov, avi, mkv, webm, ...) в mp4 (H.264/AAC);
  * переименовывает всё в P0000000001 (картинки) / V0000000001 (видео) по дате создания.

Потоки, уже пригодные для mp4 (H.264/HEVC + AAC/AC3/ALAC/MP3), копируются без
перекодирования — быстро и без потерь. Есть аппаратное кодирование NVENC.

Интерфейсы поверх этого модуля: media_convert.py (консоль), media_gui.py (окно).
"""

from __future__ import annotations

import csv
import ctypes
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageOps

# --------------------------------------------------------------------------- #
# Константы
# --------------------------------------------------------------------------- #

IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".bmp", ".dib",
              ".tif", ".tiff", ".gif", ".tga", ".ppm", ".pgm", ".pbm"}
IMAGE_KEEP = {".webp"}

VIDEO_EXTS = {".m4v", ".mov", ".qt", ".wmv", ".asf", ".avi", ".mkv", ".webm",
              ".flv", ".f4v", ".mpg", ".mpeg", ".mpe", ".m2v", ".mts", ".m2ts",
              ".ts", ".mxf", ".3gp", ".3g2", ".ogv", ".ogm", ".rm", ".rmvb",
              ".divx", ".vob", ".dv", ".m4s"}
VIDEO_KEEP = {".mp4"}

NON_MEDIA_EXTS = {".txt", ".md", ".log", ".ini", ".cfg", ".json", ".xml", ".csv",
                  ".html", ".htm", ".css", ".js", ".py", ".exe", ".dll", ".sys",
                  ".zip", ".rar", ".7z", ".gz", ".tar", ".iso", ".db", ".sqlite",
                  ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                  ".lnk", ".url", ".torrent", ".srt", ".ass", ".sub", ".nfo"}

# Что уже пригодно для mp4 и может быть скопировано без перекодирования
MP4_VIDEO_COPY_OK = {"h264", "hevc"}
MP4_AUDIO_COPY_OK = {"aac", "ac3", "eac3", "alac", "mp3"}
# Пиксельные форматы, которые играются везде; остальное приводим к yuv420p
COMPATIBLE_PIX_FMTS = {"yuv420p", "yuvj420p"}
ALPHA_PIX_FMTS = ("yuva", "gbra", "rgba", "argb", "abgr", "bgra", "ya8", "ya16")

TMP_PREFIX = "__mc_tmp__"
WEBP_MAX_SIDE = 16383          # аппаратное ограничение формата WebP

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # не мигать консолью из GUI


# --------------------------------------------------------------------------- #
# Настройки и результаты
# --------------------------------------------------------------------------- #

@dataclass
class Options:
    root: Path
    keep_originals: bool = False
    probe_unknown: bool = False
    start_index: int = 1
    jobs: int = 0                     # параллельных картинок; 0 → по числу ядер
    # изображения
    image_mode: str = "lossless"      # lossless | quality
    webp_method: int = 4              # 0..6, компромисс скорость/размер
    webp_quality: int = 90            # только для image_mode=quality
    # видео
    video_codec: str = "h264"         # h264 | h265
    video_mode: str = "quality"       # quality | lossless
    crf: int = 18
    preset: str = "medium"            # пресет x264/x265
    encoder: str = "cpu"              # cpu | nvenc | auto
    gpu_preset: str = "p5"            # пресет NVENC (p1 быстрее … p7 качественнее)
    remux: bool = True
    keep_pix_fmt: bool = False
    audio_bitrate: str = "auto"
    threads: int = 0                  # 0 → ffmpeg решает сам
    # прочее
    map_file: Path | None = None

    def resolved_jobs(self) -> int:
        return self.jobs if self.jobs > 0 else min(8, os.cpu_count() or 4)


@dataclass
class Item:
    src: Path
    kind: str                 # image | video
    convert: bool
    ctime: float
    src_size: int
    index: int = 0
    tmp: Path | None = None
    final: Path | None = None
    status: str = "pending"   # converted | renamed | failed | skipped
    note: str = ""
    out_size: int = 0
    extra: list[tuple[Path, Path]] = field(default_factory=list)

    @property
    def stem(self) -> str:
        return f"{'P' if self.kind == 'image' else 'V'}{self.index:010d}"

    @property
    def target_ext(self) -> str:
        return ".webp" if self.kind == "image" else ".mp4"


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)
    images: int = 0
    videos: int = 0
    to_convert: int = 0
    videos_to_convert: int = 0
    total_bytes: int = 0


@dataclass
class Summary:
    converted: int = 0
    renamed: int = 0
    failed: int = 0
    skipped: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    elapsed: float = 0.0
    cancelled: bool = False
    map_path: Path | None = None
    items: list[Item] = field(default_factory=list)


class Reporter:
    """Интерфейс обратной связи. Методы вызываются из рабочих потоков."""

    def log(self, message: str) -> None: ...
    def scanning(self, found: int) -> None: ...
    def planned(self, plan: Plan) -> None: ...
    def phase(self, title: str) -> None: ...
    def file_start(self, item: Item) -> None: ...
    def progress(self, overall: float, file_fraction: float) -> None: ...
    def file_done(self, item: Item) -> None: ...
    def finished(self, summary: Summary) -> None: ...


# --------------------------------------------------------------------------- #
# Мелкие утилиты
# --------------------------------------------------------------------------- #

def human_size(num: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(num) < 1024.0:
            return f"{num:.0f} {unit}" if unit == "Б" else f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} ПБ"


def human_time(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def creation_time_of(st: os.stat_result) -> float:
    """Дата создания: birth time там, где он есть, иначе mtime."""
    birth = getattr(st, "st_birthtime", None)
    if birth is not None:
        return float(birth)
    if os.name == "nt":
        return float(st.st_ctime)
    return float(st.st_mtime)


def copy_timestamps(src: Path, dst: Path) -> None:
    try:
        st = src.stat()
        os.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        return
    if os.name == "nt":
        set_creation_time_windows(dst, creation_time_of(st))


def set_creation_time_windows(path: Path, timestamp: float) -> None:
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.HANDLE]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                         wintypes.LPVOID, wintypes.LPVOID]

        handle = kernel32.CreateFileW(str(path), 0x100, 0, None, 3, 0x02000000, None)
        if handle == ctypes.c_void_p(-1).value:
            return
        try:
            ticks = int(timestamp * 10_000_000) + 116_444_736_000_000_000
            ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
            kernel32.SetFileTime(handle, ctypes.byref(ft), None, None)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass


def unique_path(path: Path) -> Path:
    """Если имя занято посторонним файлом — подбираем свободное, ничего не затирая."""
    if not path.exists():
        return path
    for i in range(1, 10_000):
        candidate = path.with_name(f"{path.stem}_dup{i}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"не удалось подобрать свободное имя для {path}")


def run_quiet(cmd: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          creationflags=CREATE_NO_WINDOW)


# --------------------------------------------------------------------------- #
# ffprobe
# --------------------------------------------------------------------------- #

@dataclass
class VideoInfo:
    duration: float = 0.0
    has_video: bool = False
    codec: str = ""
    pix_fmt: str = ""
    audio: list[tuple[str, int]] = field(default_factory=list)   # (кодек, каналов)


def ffprobe_json(path: Path) -> dict:
    if not FFPROBE:
        return {}
    try:
        out = run_quiet([FFPROBE, "-v", "error", "-show_format", "-show_streams",
                         "-of", "json", str(path)])
        return json.loads(out.stdout or "{}") if out.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def probe_video(path: Path) -> VideoInfo:
    info = ffprobe_json(path)
    result = VideoInfo()
    try:
        result.duration = float(info.get("format", {}).get("duration", 0.0))
    except (TypeError, ValueError):
        pass
    for stream in info.get("streams", []):
        ctype = stream.get("codec_type")
        if ctype == "audio":
            try:
                channels = int(stream.get("channels", 2))
            except (TypeError, ValueError):
                channels = 2
            result.audio.append((stream.get("codec_name", ""), channels))
        elif ctype == "video" and not result.has_video:
            result.has_video = True
            result.codec = stream.get("codec_name") or ""
            result.pix_fmt = stream.get("pix_fmt") or ""
            if not result.duration:
                try:
                    result.duration = float(stream.get("duration", 0.0))
                except (TypeError, ValueError):
                    pass
    return result


def looks_like_video(path: Path) -> bool:
    for stream in ffprobe_json(path).get("streams", []):
        if stream.get("codec_type") == "video" and \
                stream.get("avg_frame_rate", "0/0") not in ("0/0", "1/1"):
            return True
    return False


def audio_bitrate_for(channels: int, setting: str) -> str:
    """auto → 96 кбит/с на канал (стерео = 192k)."""
    if setting.strip().lower() != "auto":
        return setting
    return f"{max(96, min(640, 96 * max(1, channels)))}k"


def nvenc_available(codec: str = "h264") -> tuple[bool, str]:
    """Реальная проверка: кодируем несколько кадров. → (доступен, причина отказа)."""
    if not FFMPEG:
        return False, "ffmpeg не найден в PATH"
    try:
        # 256x256: у NVENC есть минимальный размер кадра (h264 не берёт даже 144x48),
        # на слишком маленьком пробнике проверка провалилась бы при рабочем кодировщике
        out = run_quiet([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                         "-f", "lavfi", "-i", "color=black:s=256x256:d=0.2",
                         "-c:v", f"{codec}_nvenc", "-f", "null", "-"], timeout=60)
        if out.returncode == 0:
            return True, ""
        reason = next((ln for ln in (out.stderr or "").splitlines() if ln.strip()),
                      f"ffmpeg вернул код {out.returncode}")
        return False, reason.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)


# --------------------------------------------------------------------------- #
# Движок
# --------------------------------------------------------------------------- #

class Engine:
    def __init__(self, options: Options, reporter: Reporter | None = None,
                 cancel: threading.Event | None = None) -> None:
        self.opt = options
        self.rep = reporter or Reporter()
        self.cancel = cancel or threading.Event()
        self._lock = threading.Lock()
        self._total_weight = 1
        self._done_weight = 0
        self._current_size = 0
        self._gpu: bool | None = None

    # ---------------------------------------------------------------- сканирование

    def _walk(self, root: Path):
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                yield entry
                        except OSError as exc:
                            self.rep.log(f"  ! пропуск {entry.path}: {exc}")
            except OSError as exc:
                self.rep.log(f"  ! нет доступа к папке {current}: {exc}")

    def classify(self, path: Path) -> tuple[str | None, bool]:
        ext = path.suffix.lower()
        if ext in IMAGE_KEEP:
            return "image", False
        if ext in IMAGE_EXTS:
            return "image", True
        if ext in VIDEO_KEEP:
            return "video", False
        if ext in VIDEO_EXTS:
            return "video", True
        if self.opt.probe_unknown and ext not in NON_MEDIA_EXTS and FFPROBE \
                and looks_like_video(path):
            return "video", True
        return None, False

    def scan(self) -> Plan:
        plan = Plan()
        seen = leftovers = 0
        for entry in self._walk(self.opt.root):
            seen += 1
            if seen % 200 == 0:
                self.rep.scanning(len(plan.items))
                if self.cancel.is_set():
                    break
            name = entry.name
            if name.startswith(TMP_PREFIX):
                leftovers += 1
                continue
            path = Path(entry.path)
            kind, convert = self.classify(path)
            if kind is None:
                continue
            try:
                st = entry.stat()          # на Windows берётся из листинга папки, бесплатно
            except OSError as exc:
                self.rep.log(f"  ! пропуск {path}: {exc}")
                continue
            plan.items.append(Item(src=path, kind=kind, convert=convert,
                                   ctime=creation_time_of(st), src_size=st.st_size))
        self.rep.scanning(len(plan.items))

        if leftovers:
            self.rep.log(f"  ! найдено {leftovers} файлов с префиксом {TMP_PREFIX} — остатки "
                         f"прерванного запуска, они пропущены")

        # сквозная нумерация: от самого старого файла к самому новому
        for kind in ("image", "video"):
            group = sorted((i for i in plan.items if i.kind == kind),
                           key=lambda i: (i.ctime, str(i.src).lower()))
            for number, item in enumerate(group, start=self.opt.start_index):
                item.index = number

        plan.images = sum(1 for i in plan.items if i.kind == "image")
        plan.videos = len(plan.items) - plan.images
        plan.to_convert = sum(1 for i in plan.items if i.convert)
        plan.videos_to_convert = sum(1 for i in plan.items if i.convert and i.kind == "video")
        plan.total_bytes = sum(i.src_size for i in plan.items)
        return plan

    # ------------------------------------------------------------------- прогресс

    def _emit_progress(self, file_fraction: float = 0.0) -> None:
        with self._lock:
            done = self._done_weight + self._current_size * file_fraction
            overall = min(1.0, done / self._total_weight)
        self.rep.progress(overall, file_fraction)

    def _complete(self, item: Item) -> None:
        with self._lock:
            self._done_weight += max(item.src_size, 1)
            self._current_size = 0
        self.rep.file_done(item)
        self._emit_progress(0.0)

    # ---------------------------------------------------------------------- ffmpeg

    def use_gpu(self) -> bool:
        if self.opt.encoder == "cpu":
            return False
        if self._gpu is None:
            codec = "hevc" if self.opt.video_codec == "h265" else "h264"
            self._gpu, reason = nvenc_available(codec)
            self.rep.log(f"  · кодирование на видеокарте ({codec}_nvenc): включено"
                         if self._gpu else
                         f"  · NVENC недоступен ({reason}) — кодирую на процессоре")
        return bool(self._gpu)

    def run_ffmpeg(self, cmd: list[str], duration: float) -> tuple[bool, str]:
        """Запуск ffmpeg с разбором -progress; поддерживает отмену."""
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, creationflags=CREATE_NO_WINDOW)
        err_lines: list[str] = []

        def drain() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                err_lines.append(line.rstrip())
                del err_lines[:-40]

        thread = threading.Thread(target=drain, daemon=True)
        thread.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                if self.cancel.is_set():
                    proc.terminate()
                    break
                key, _, value = raw.strip().partition("=")
                if key in ("out_time_us", "out_time_ms") and duration > 0:
                    try:
                        seconds = int(value) / 1_000_000
                    except ValueError:
                        continue
                    self._emit_progress(min(1.0, seconds / duration))
                elif key == "progress" and value.strip() == "end":
                    self._emit_progress(1.0)
        finally:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            thread.join(timeout=2)

        if self.cancel.is_set():
            return False, "отменено"
        return proc.returncode == 0, "\n".join(err_lines[-12:])

    # ---------------------------------------------------------- сборка команд видео

    def _video_args(self, info: VideoInfo, mode: str) -> tuple[list[str], list[str], list[str]]:
        """→ (аргументы до -i, аргументы кодирования, заметки) для режима copy/gpu/gpu_cpudec/cpu."""
        opt = self.opt
        pre: list[str] = []
        enc: list[str] = []
        notes: list[str] = []

        if mode == "copy":
            return pre, ["-c:v", "copy"], [f"видео {info.codec} скопировано без перекодирования"]

        exotic = bool(info.pix_fmt) and info.pix_fmt not in COMPATIBLE_PIX_FMTS
        need_convert = exotic and not opt.keep_pix_fmt
        lossless = opt.video_mode == "lossless"

        if mode in ("gpu", "gpu_cpudec"):
            codec = "hevc_nvenc" if opt.video_codec == "h265" else "h264_nvenc"
            if mode == "gpu":
                pre += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
                if need_convert:
                    enc += ["-vf", "scale_cuda=format=yuv420p"]
            elif need_convert:
                enc += ["-pix_fmt", "yuv420p"]
            enc += ["-c:v", codec, "-preset", opt.gpu_preset]
            if lossless:
                enc += ["-tune", "lossless"]
                notes.append(f"видео {info.codec} → {opt.video_codec} NVENC без потерь")
            else:
                enc += ["-tune", "hq", "-rc", "vbr", "-cq", str(opt.crf), "-b:v", "0",
                        "-bf", "3", "-spatial-aq", "1", "-temporal-aq", "1",
                        "-multipass", "fullres", "-rc-lookahead", "32"]
                notes.append(f"видео {info.codec} → {opt.video_codec} NVENC cq {opt.crf}")
        else:
            encoder = "libx265" if opt.video_codec == "h265" else "libx264"
            enc += ["-c:v", encoder, "-preset", opt.preset]
            if lossless:
                enc += ["-x265-params", "lossless=1"] if encoder == "libx265" else ["-qp", "0"]
                notes.append(f"видео {info.codec} → {opt.video_codec} без потерь")
            else:
                enc += ["-crf", str(opt.crf)]
                notes.append(f"видео {info.codec} → {opt.video_codec} crf {opt.crf}")
            if need_convert:
                enc += ["-pix_fmt", "yuv420p"]

        if need_convert:
            notes.append(f"{info.pix_fmt} → yuv420p для совместимости")
        if any(tag in info.pix_fmt for tag in ALPHA_PIX_FMTS):
            notes.append("альфа-канал потерян (h264/h265 его не хранят)")
        return pre, enc, notes

    def build_video_cmd(self, src_path: Path, dst: Path, info: VideoInfo,
                        mode: str) -> tuple[list[str], list[str]]:
        pre, enc, notes = self._video_args(info, mode)
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
               "-progress", "pipe:1", "-y", *pre, "-i", str(src_path),
               "-map", "0:v:0", "-map", "0:a?", "-sn", "-dn", *enc]

        if self.opt.video_codec == "h265" or info.codec == "hevc":
            cmd += ["-tag:v", "hvc1"]        # без этого HEVC не играется у Apple

        if not info.audio:
            notes.append("без звука")
        else:
            codecs = sorted({c for c, _ in info.audio})
            if all(c in MP4_AUDIO_COPY_OK for c in codecs):
                cmd += ["-c:a", "copy"]
                notes.append(f"звук скопирован без перекодирования ({'/'.join(codecs)})")
            else:
                channels = max(ch for _, ch in info.audio)
                bitrate = audio_bitrate_for(channels, self.opt.audio_bitrate)
                cmd += ["-c:a", "aac", "-b:a", bitrate]
                notes.append(f"звук {'/'.join(codecs)} → aac {bitrate}")
            if len(info.audio) > 1:
                notes.append(f"дорожек: {len(info.audio)}")

        if self.opt.threads:
            cmd += ["-threads", str(self.opt.threads)]
        cmd += ["-map_metadata", "0", "-movflags", "+faststart", "-f", "mp4", str(dst)]
        return cmd, notes

    def convert_video(self, item: Item, dst: Path) -> tuple[bool, str]:
        info = probe_video(item.src)
        if not info.has_video:
            return False, "во входном файле нет видеопотока"

        exotic = bool(info.pix_fmt) and info.pix_fmt not in COMPATIBLE_PIX_FMTS
        can_copy = (self.opt.remux and info.codec in MP4_VIDEO_COPY_OK
                    and (self.opt.keep_pix_fmt or not exotic))
        # lossless доверяем процессору: x264 -qp 0 проверенно битово точен
        gpu = self.use_gpu() and not (self.opt.video_mode == "lossless"
                                      and self.opt.encoder == "auto")

        ladder = (["copy"] if can_copy else []) + (["gpu", "gpu_cpudec"] if gpu else []) + ["cpu"]

        last_err = ""
        for attempt, mode in enumerate(ladder):
            if self.cancel.is_set():
                return False, "отменено"
            cmd, notes = self.build_video_cmd(item.src, dst, info, mode)
            ok, err = self.run_ffmpeg(cmd, info.duration)
            if ok:
                verified, problem = self._verify_video(dst, info)
                if verified:
                    return True, ", ".join(notes)
                ok, err = False, problem
            last_err = err
            dst.unlink(missing_ok=True)
            if self.cancel.is_set():
                return False, "отменено"
            if attempt + 1 < len(ladder):
                self.rep.log(f"  · {item.src.name}: вариант «{mode}» не сработал "
                             f"({err.splitlines()[-1][:80] if err else 'без деталей'}), "
                             f"пробую «{ladder[attempt + 1]}»")
        return False, last_err or "ffmpeg завершился с ошибкой"

    @staticmethod
    def _verify_video(dst: Path, src: VideoInfo) -> tuple[bool, str]:
        if not dst.exists() or dst.stat().st_size == 0:
            return False, "ffmpeg не создал выходной файл"
        out = probe_video(dst)
        if not out.has_video:
            return False, "результат не читается ffprobe"
        if len(out.audio) < len(src.audio):
            return False, (f"потерян звук: было дорожек {len(src.audio)}, "
                           f"в результате {len(out.audio)}")
        if src.duration > 1 and out.duration and \
                abs(out.duration - src.duration) > max(1.0, src.duration * 0.02):
            return False, (f"длительность разошлась: было {src.duration:.1f}с, "
                           f"стало {out.duration:.1f}с")
        return True, ""

    # ------------------------------------------------------------------ картинки

    @staticmethod
    def _high_bit_depth(im: Image.Image) -> bool:
        """WebP хранит только 8 бит на канал."""
        if im.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N", "F"):
            return True
        try:
            for tile in (im.tile or []):
                args = tile[3]
                rawmode = args[0] if isinstance(args, tuple) else args
                if isinstance(rawmode, str) and ";16" in rawmode:
                    return True
        except (AttributeError, IndexError, TypeError):
            pass
        return False

    def convert_image(self, item: Item, dst: Path) -> tuple[bool, str]:
        opt = self.opt
        try:
            with Image.open(item.src) as im:
                im.load()
                if self._high_bit_depth(im):
                    return False, "16 бит на канал — WebP такое не хранит"
                if max(im.size) > WEBP_MAX_SIDE:
                    return False, f"сторона {max(im.size)} px > лимита WebP ({WEBP_MAX_SIDE} px)"

                frames = getattr(im, "n_frames", 1)
                size = im.size
                icc = im.info.get("icc_profile")
                exif = im.info.get("exif")

                save_kwargs: dict = {"format": "WEBP", "method": opt.webp_method}
                if opt.image_mode == "lossless":
                    save_kwargs.update(lossless=True, quality=100,
                                       exact=True)   # не терять RGB под прозрачными пикселями
                else:
                    save_kwargs.update(lossless=False, quality=opt.webp_quality)
                if icc:
                    save_kwargs["icc_profile"] = icc

                if frames > 1:
                    save_kwargs.update(save_all=True, loop=im.info.get("loop", 0),
                                       duration=im.info.get("duration", 100))
                    im.save(dst, **save_kwargs)
                else:
                    flat = ImageOps.exif_transpose(im) or im   # разворот по EXIF, потерь нет
                    if flat.mode not in ("RGB", "RGBA"):
                        alpha = flat.mode in ("RGBA", "LA", "PA") or "transparency" in flat.info
                        flat = flat.convert("RGBA" if alpha else "RGB")
                    if exif:
                        save_kwargs["exif"] = flat.getexif().tobytes()
                    flat.save(dst, **save_kwargs)

            if not dst.exists() or dst.stat().st_size == 0:
                return False, "выходной файл не создан"
            with Image.open(dst) as check:          # результат должен читаться
                check.load()
                if frames == 1 and getattr(check, "n_frames", 1) == 1 and check.size != size:
                    return False, "размер результата не совпал с оригиналом"
            return True, "" if opt.image_mode == "lossless" else f"webp q{opt.webp_quality}"
        except Exception as exc:      # noqa: BLE001 — одна битая картинка не должна ронять всё
            return False, f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------- обработка

    def _process(self, item: Item) -> None:
        """Фаза 1: конвертация во временное имя рядом с оригиналом."""
        parent = item.src.parent
        with self._lock:
            self._current_size = max(item.src_size, 1)
        self.rep.file_start(item)

        if not item.convert:
            tmp = unique_path(parent / f"{TMP_PREFIX}{item.stem}{item.src.suffix.lower()}")
            item.src.rename(tmp)
            item.tmp = tmp
            item.final = parent / f"{item.stem}{item.src.suffix.lower()}"
            item.status, item.out_size = "renamed", item.src_size
            return

        tmp_out = unique_path(parent / f"{TMP_PREFIX}{item.stem}{item.target_ext}")
        handler = self.convert_image if item.kind == "image" else self.convert_video
        ok, note = handler(item, tmp_out)

        if ok:
            copy_timestamps(item.src, tmp_out)
            item.out_size = tmp_out.stat().st_size
            add_note(item, note)
            if self.opt.keep_originals:
                keep_tmp = unique_path(
                    parent / f"{TMP_PREFIX}orig_{item.stem}{item.src.suffix.lower()}")
                item.src.rename(keep_tmp)
                keep_final = parent / f"orig_{item.stem}{item.src.suffix.lower()}"
                item.extra.append((keep_tmp, keep_final))
                add_note(item, f"оригинал сохранён как {keep_final.name}")
            else:
                item.src.unlink()
            item.tmp = tmp_out
            item.final = parent / f"{item.stem}{item.target_ext}"
            item.status = "converted"
            return

        tmp_out.unlink(missing_ok=True)
        if self.cancel.is_set():
            item.status = "skipped"            # оригинал цел и не переименован
            return

        # конвертация не удалась — оригинал не трогаем, но имя приводим к схеме
        tmp = unique_path(parent / f"{TMP_PREFIX}{item.stem}{item.src.suffix.lower()}")
        item.src.rename(tmp)
        item.tmp = tmp
        item.final = parent / f"{item.stem}{item.src.suffix.lower()}"
        item.status, item.out_size = "failed", item.src_size
        add_note(item, note)
        self.rep.log(f"  ! {item.src.name}: {note} — файл цел, только переименован")

    def _finalize(self, items: list[Item]) -> None:
        """Фаза 2: временные имена → финальные, отдельным проходом (защита от коллизий)."""
        pending: list[tuple[Item, Path, Path, bool]] = []
        for item in items:
            if item.tmp and item.final:
                pending.append((item, item.tmp, item.final, True))
            pending.extend((item, tmp, final, False) for tmp, final in item.extra)
        if not pending:
            return
        self.rep.phase(f"Переименование ({len(pending)})")
        for item, tmp, wanted, primary in pending:
            try:
                final = unique_path(wanted)
                if final != wanted:
                    add_note(item, f"имя {wanted.name} было занято, взято {final.name}")
                tmp.rename(final)
                if primary:
                    item.final = final
            except OSError as exc:
                self.rep.log(f"  ! не удалось переименовать {tmp.name} → {wanted.name}: {exc}")
                item.status, item.note = "failed", f"переименование: {exc}"

    # ------------------------------------------------------------------------ run

    def run(self, plan: Plan | None = None) -> Summary:
        started = time.monotonic()
        if plan is None:
            self.rep.phase("Сканирование")
            plan = self.scan()
            self.rep.planned(plan)

        items = plan.items
        self._total_weight = max(sum(max(i.src_size, 1) for i in items), 1)
        self._done_weight = 0

        images = [i for i in items if i.kind == "image"]
        videos = sorted((i for i in items if i.kind == "video"), key=lambda i: i.index)

        try:
            # картинки — параллельно (Pillow отпускает GIL на кодировании)
            if images:
                self.rep.phase(f"Картинки ({len(images)})")
                jobs = max(1, min(self.opt.resolved_jobs(), len(images)))
                if jobs == 1:
                    for item in images:
                        if self.cancel.is_set():
                            break
                        self._safe_process(item)
                else:
                    with ThreadPoolExecutor(max_workers=jobs) as pool:
                        futures = [pool.submit(self._safe_process, i) for i in images]
                        for future in futures:
                            future.result()

            # видео — по одному: ffmpeg сам занимает все ядра или GPU
            if videos and not self.cancel.is_set():
                self.rep.phase(f"Видео ({len(videos)})")
                for item in videos:
                    if self.cancel.is_set():
                        break
                    self._safe_process(item)
        finally:
            self._finalize(items)

        summary = Summary(
            converted=sum(1 for i in items if i.status == "converted"),
            renamed=sum(1 for i in items if i.status == "renamed"),
            failed=sum(1 for i in items if i.status == "failed"),
            skipped=sum(1 for i in items if i.status in ("skipped", "pending")),
            bytes_before=sum(i.src_size for i in items if i.status == "converted"),
            bytes_after=sum(i.out_size for i in items if i.status == "converted"),
            elapsed=time.monotonic() - started,
            cancelled=self.cancel.is_set(),
            items=items,
        )
        if self.opt.map_file:
            summary.map_path = write_map(items, self.opt.map_file)
        self.rep.finished(summary)
        return summary

    def _safe_process(self, item: Item) -> None:
        if self.cancel.is_set():
            return
        try:
            self._process(item)
        except Exception as exc:      # noqa: BLE001 — один сбойный файл не должен ронять пачку
            item.status, item.note = "failed", f"{type(exc).__name__}: {exc}"
            self.rep.log(f"  ! {item.src}: {exc}")
        finally:
            self._complete(item)


def add_note(item: Item, text: str) -> None:
    if text:
        item.note = f"{item.note}; {text}" if item.note else text


def write_map(items: list[Item], path: Path) -> Path | None:
    rows = [i for i in items if i.final]
    if not rows:
        return None
    try:
        with path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh, delimiter=";")
            writer.writerow(["папка", "было", "стало", "тип", "статус",
                             "размер до", "размер после", "примечание"])
            for i in rows:
                writer.writerow([str(i.src.parent), i.src.name, i.final.name, i.kind,
                                 i.status, i.src_size, i.out_size, i.note])
        return path
    except OSError:
        return None


def check_environment(need_video: bool) -> str | None:
    """→ текст ошибки, если чего-то не хватает."""
    if need_video and not (FFMPEG and FFPROBE):
        return ("Для работы с видео нужны ffmpeg и ffprobe в PATH.\n"
                "Скачать: https://ffmpeg.org/download.html")
    return None
