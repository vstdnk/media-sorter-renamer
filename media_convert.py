#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
media_convert.py — консольный интерфейс к media_core.

Изображения → lossless WebP, видео → mp4 (H.264/AAC), переименование в
P0000000001 / V0000000001 по дате создания. Окно: media_gui.py
"""

from __future__ import annotations

import argparse
import signal
import sys
from datetime import datetime
from pathlib import Path

try:
    from tqdm import tqdm
except ImportError:      # pragma: no cover
    sys.exit("Не найден tqdm. Установите:  pip install -r requirements.txt")

import media_core as core
from media_core import Engine, Item, Options, Plan, Reporter, Summary, human_size, human_time


class TqdmReporter(Reporter):
    """Прогресс-бары: общий по объёму данных + отдельный по текущему файлу."""

    def __init__(self) -> None:
        self.total_bytes = 1
        self.overall: tqdm | None = None
        self.current: tqdm | None = None
        self.scan_bar: tqdm | None = None

    # --- служебное ---
    def log(self, message: str) -> None:
        tqdm.write(message)

    def scanning(self, found: int) -> None:
        if self.scan_bar is None:
            self.scan_bar = tqdm(desc="Сканирование", unit=" файл", dynamic_ncols=True)
        self.scan_bar.n = found
        self.scan_bar.refresh()

    def planned(self, plan: Plan) -> None:
        if self.scan_bar is not None:
            self.scan_bar.close()
            self.scan_bar = None
        self.total_bytes = max(plan.total_bytes, 1)

    def phase(self, title: str) -> None:
        tqdm.write(f"\n{title}")
        if self.overall is None and title.startswith(("Картинки", "Видео")):
            self.overall = tqdm(total=self.total_bytes, unit="B", unit_scale=True,
                                unit_divisor=1024, desc="Всего", position=0,
                                leave=True, dynamic_ncols=True)

    # --- файлы ---
    def file_start(self, item: Item) -> None:
        if self.overall is not None:
            self.overall.set_postfix_str(shorten(item.src.name), refresh=False)
        if item.kind == "video" and item.convert:
            self.current = tqdm(total=100, position=1, leave=False, dynamic_ncols=True,
                                desc=f"  {shorten(item.src.name, 28)}",
                                bar_format="{l_bar}{bar}| {n:.0f}%")

    def progress(self, overall: float, file_fraction: float) -> None:
        if self.overall is not None:
            self.overall.n = min(self.total_bytes, int(overall * self.total_bytes))
            self.overall.refresh()
        if self.current is not None:
            self.current.n = min(100, file_fraction * 100)
            self.current.refresh()

    def file_done(self, item: Item) -> None:
        if self.current is not None:
            self.current.close()
            self.current = None

    def finished(self, summary: Summary) -> None:
        if self.overall is not None:
            self.overall.n = self.total_bytes
            self.overall.close()
            self.overall = None


def shorten(text: str, width: int = 34) -> str:
    return text if len(text) <= width else "…" + text[-(width - 1):]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Конвертация изображений в lossless WebP, видео — в mp4 (H.264/AAC), "
                    "с переименованием в P0000000001 / V0000000001 по дате создания.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Примеры:\n"
               "  python media_convert.py                        # путь спросит интерактивно\n"
               "  python media_convert.py \"D:\\Media\" --dry-run   # показать план\n"
               "  python media_convert.py \"D:\\Media\" -y --encoder nvenc\n"
               "  python media_gui.py                            # оконный интерфейс\n")
    parser.add_argument("path", nargs="?", help="путь к папке (если не указан — будет запрошен)")
    parser.add_argument("--dry-run", action="store_true", help="показать план и выйти")
    parser.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждение")
    parser.add_argument("--keep-originals", action="store_true",
                        help="не удалять исходники после успешной конвертации")
    parser.add_argument("--probe-unknown", action="store_true",
                        help="проверять через ffprobe файлы с незнакомыми расширениями")
    parser.add_argument("--start-index", type=int, default=1, help="номер первого файла")
    parser.add_argument("--jobs", type=int, default=0, metavar="N",
                        help="сколько картинок обрабатывать параллельно (0 — по числу ядер)")

    img = parser.add_argument_group("изображения")
    img.add_argument("--image-mode", choices=("lossless", "quality"), default="lossless",
                     help="lossless — без потерь (по умолчанию, но файлы крупнее jpeg); "
                          "quality — WebP с качеством --webp-quality, заметно компактнее")
    img.add_argument("--webp-quality", type=int, default=90, metavar="0..100",
                     help="качество для --image-mode quality (по умолчанию 90)")
    img.add_argument("--webp-method", type=int, default=4, choices=range(7), metavar="0..6",
                     help="усилие сжатия WebP: 0 — быстро, 6 — компактнее (по умолчанию 4)")

    vid = parser.add_argument_group("видео")
    vid.add_argument("--video-codec", choices=("h264", "h265"), default="h264",
                     help="кодек при перекодировании (по умолчанию h264 — играется везде)")
    vid.add_argument("--video-mode", choices=("quality", "lossless"), default="quality",
                     help="quality — высокое качество и разумный размер (по умолчанию); "
                          "lossless — строго без потерь, файлы кратно крупнее")
    vid.add_argument("--crf", type=int, default=18, metavar="0..51",
                     help="качество: меньше — лучше и крупнее (по умолчанию 18)")
    vid.add_argument("--preset", default="medium",
                     choices=("ultrafast", "superfast", "veryfast", "faster", "fast",
                              "medium", "slow", "slower", "veryslow"),
                     help="пресет x264/x265 (по умолчанию medium)")
    vid.add_argument("--encoder", choices=("cpu", "nvenc", "auto"), default="cpu",
                     help="cpu — x264/x265, лучше сжимает (по умолчанию); "
                          "nvenc — кодирование на видеокарте NVIDIA, быстрее, файлы крупнее; "
                          "auto — nvenc, если доступен")
    vid.add_argument("--gpu-preset", default="p5",
                     choices=("p1", "p2", "p3", "p4", "p5", "p6", "p7"),
                     help="пресет NVENC: p1 быстрее … p7 качественнее (по умолчанию p5)")
    vid.add_argument("--no-remux", dest="remux", action="store_false",
                     help="всегда перекодировать, даже если внутри уже H.264/HEVC")
    vid.add_argument("--keep-pix-fmt", action="store_true",
                     help="не приводить 10 бит / 4:2:2 / 4:4:4 к yuv420p")
    vid.add_argument("--audio-bitrate", default="auto",
                     help="битрейт AAC: auto — 96k на канал (стерео → 192k)")
    vid.add_argument("--threads", type=int, default=0,
                     help="потоков ffmpeg на файл (0 — на усмотрение ffmpeg)")

    parser.add_argument("--map", action="store_true",
                        help="записать CSV со списком «было → стало» "
                             "(по умолчанию не пишется)")
    parser.add_argument("--map-file", metavar="ПУТЬ",
                        help="то же самое, но в указанный файл")
    return parser.parse_args(argv)


def ask_root(args: argparse.Namespace) -> Path:
    raw = args.path
    while True:
        if not raw:
            try:
                raw = input("Путь к папке: ").strip()
            except (EOFError, KeyboardInterrupt):
                sys.exit("\nОтменено.")
        raw = raw.strip().strip('"').strip("'")
        if raw:
            try:
                root = Path(raw).expanduser().resolve(strict=True)
            except OSError:
                print(f"Папка не найдена: {raw}")
                raw = args.path = None
                continue
            if root.is_dir():
                return root
            print(f"Это не папка: {root}")
        raw = args.path = None
        if args.yes:
            sys.exit("Путь не указан.")


def options_from_args(args: argparse.Namespace, root: Path) -> Options:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    map_file = None
    if args.map_file:
        map_file = Path(args.map_file)
    elif args.map:
        map_file = Path.cwd() / f"media_convert_map_{stamp}.csv"
    return Options(
        root=root, keep_originals=args.keep_originals, probe_unknown=args.probe_unknown,
        start_index=args.start_index, jobs=args.jobs,
        image_mode=args.image_mode, webp_method=args.webp_method,
        webp_quality=args.webp_quality,
        video_codec=args.video_codec, video_mode=args.video_mode, crf=args.crf,
        preset=args.preset, encoder=args.encoder, gpu_preset=args.gpu_preset,
        remux=args.remux, keep_pix_fmt=args.keep_pix_fmt,
        audio_bitrate=args.audio_bitrate, threads=args.threads, map_file=map_file,
    )


def print_plan(plan: Plan, opt: Options, root: Path) -> None:
    print(f"\nНайдено: {len(plan.items)} файлов, {human_size(plan.total_bytes)}")
    for label, prefix, kind, count in (("картинки", "P", "image", plan.images),
                                       ("видео", "V", "video", plan.videos)):
        line = f"  {label + ':':<10}{count:>5}"
        if count:
            convert = sum(1 for i in plan.items if i.kind == kind and i.convert)
            first, last = opt.start_index, opt.start_index + count - 1
            line += (f"  (конвертировать: {convert})"
                     f"  → {prefix}{first:010d} … {prefix}{last:010d}")
        print(line)

    if plan.videos_to_convert:
        mode = (f"{opt.video_codec} без потерь (файлы будут кратно крупнее)"
                if opt.video_mode == "lossless"
                else f"{opt.video_codec} crf {opt.crf}, preset {opt.preset}")
        if opt.encoder != "cpu":
            mode = (f"{opt.video_codec} NVENC cq {opt.crf}, preset {opt.gpu_preset} "
                    f"(видеокарта)")
        print(f"  видео:    {mode}")
        if opt.remux:
            print("            готовые H.264/HEVC копируются без перекодирования")
        print(f"  звук:     AAC {opt.audio_bitrate}, все дорожки сохраняются")


def print_summary(summary: Summary) -> None:
    print("\n" + "─" * 62)
    head = "Прервано" if summary.cancelled else "Готово"
    print(f"{head} за {human_time(summary.elapsed)}")
    print(f"  конвертировано:   {summary.converted}")
    print(f"  переименовано:    {summary.renamed}")
    if summary.skipped:
        print(f"  не тронуто:       {summary.skipped}")
    print(f"  с ошибками:       {summary.failed}")
    if summary.converted:
        delta = summary.bytes_after - summary.bytes_before
        print(f"  объём:            {human_size(summary.bytes_before)} → "
              f"{human_size(summary.bytes_after)} "
              f"({'+' if delta > 0 else '−'}{human_size(abs(delta))})")
    if summary.map_path:
        print(f"  карта имён:       {summary.map_path}")

    failed = [i for i in summary.items if i.status == "failed"]
    if failed:
        print("\nНе удалось сконвертировать (файлы целы, только переименованы):")
        for i in failed[:20]:
            print(f"  {i.final.name if i.final else i.src.name}: {i.note}")
        if len(failed) > 20:
            print(f"  … и ещё {len(failed) - 20}")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

    args = parse_args(argv)
    if not 0 <= args.crf <= 51:
        sys.exit("--crf должен быть в диапазоне 0..51")
    root = ask_root(args)
    opt = options_from_args(args, root)

    print(f"\nПапка: {root}")
    reporter = TqdmReporter()
    engine = Engine(opt, reporter)
    plan = engine.scan()
    reporter.planned(plan)

    if not plan.items:
        print("Медиафайлов не найдено.")
        return 0

    problem = core.check_environment(bool(plan.videos_to_convert))
    if problem:
        print(f"\n{problem}")
        return 2

    print_plan(plan, opt, root)

    if args.dry_run:
        print("\nПлан (первые 40 позиций):")
        for i in sorted(plan.items, key=lambda i: (i.kind, i.index))[:40]:
            ext = i.target_ext if i.convert else i.src.suffix.lower()
            action = "конвертация" if i.convert else "переименование"
            print(f"  {i.src.relative_to(root)}  →  {i.stem}{ext}   [{action}]")
        if len(plan.items) > 40:
            print(f"  … и ещё {len(plan.items) - 40}")
        print("\nЭто был --dry-run, ничего не изменено.")
        return 0

    if not args.yes:
        if not sys.stdin.isatty():
            print("\nНужно подтверждение: запустите с флагом -y.")
            return 2
        action = ("будут перекодированы (оригиналы сохранятся)" if args.keep_originals
                  else "будут перекодированы, а оригиналы удалены")
        print(f"\n{plan.to_convert} файлов {action}. "
              f"Все {len(plan.items)} файлов будут переименованы.")
        try:
            if input("Продолжить? [y/N]: ").strip().lower() not in ("y", "yes", "д", "да"):
                print("Отменено.")
                return 1
        except (EOFError, KeyboardInterrupt):
            print("\nОтменено.")
            return 1

    # первый Ctrl+C — мягкая отмена с корректным завершением переименования, второй — жёсткий выход
    def on_sigint(_signum, _frame) -> None:
        if engine.cancel.is_set():
            raise KeyboardInterrupt
        engine.cancel.set()
        reporter.log("\nПрерывание… завершаю текущий файл и привожу имена в порядок "
                     "(ещё раз Ctrl+C — выйти немедленно)")

    signal.signal(signal.SIGINT, on_sigint)
    summary = engine.run(plan)

    print_summary(summary)
    return 1 if summary.cancelled else 0


if __name__ == "__main__":
    sys.exit(main())
