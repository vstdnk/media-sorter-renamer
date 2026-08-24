#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
media_gui.py — оконный интерфейс к media_core.

Запуск:  python media_gui.py       (или pythonw media_gui.py — без консоли)

Строка с путём к папке, кнопка «Конвертировать», прогресс-бар по ходу работы
и кнопка «Прервать». Настройки спрятаны, но доступны — значения по умолчанию
совпадают с консольной версией.
"""

from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import media_core as core
from media_core import Engine, Item, Options, Plan, Reporter, Summary, human_size, human_time

APP_TITLE = "Конвертер медиа — WebP / MP4"


class QueueReporter(Reporter):
    """Складывает события в очередь: движок работает в потоке, окно рисует в главном."""

    def __init__(self, sink: queue.Queue) -> None:
        self.q = sink

    def log(self, message: str) -> None:
        self.q.put(("log", message.strip()))

    def scanning(self, found: int) -> None:
        self.q.put(("scanning", found))

    def planned(self, plan: Plan) -> None:
        self.q.put(("planned", plan))

    def phase(self, title: str) -> None:
        self.q.put(("phase", title))

    def file_start(self, item: Item) -> None:
        self.q.put(("file_start", item))

    def progress(self, overall: float, file_fraction: float) -> None:
        self.q.put(("progress", (overall, file_fraction)))

    def file_done(self, item: Item) -> None:
        self.q.put(("file_done", item))

    def finished(self, summary: Summary) -> None:
        self.q.put(("finished", summary))


class App(ttk.Frame):
    def __init__(self, master: tk.Tk) -> None:
        super().__init__(master, padding=12)
        self.master.title(APP_TITLE)
        self.master.minsize(760, 520)
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(6, weight=1)

        self.queue: queue.Queue = queue.Queue()
        self.engine: Engine | None = None
        self.worker: threading.Thread | None = None
        self.cancel = threading.Event()
        self.done_files = 0
        self.total_files = 0
        self.gpu_checked = False
        self._pump_id: str | None = None

        self._build_path_row()
        self._build_options()
        self._build_progress()
        self._build_log()
        self._set_running(False)
        self.after(80, self._pump)

    # ------------------------------------------------------------------ разметка

    def _build_path_row(self) -> None:
        row = ttk.Frame(self)
        row.grid(row=0, column=0, sticky="ew")
        row.columnconfigure(1, weight=1)

        ttk.Label(row, text="Папка:").grid(row=0, column=0, padx=(0, 8))
        self.path_var = tk.StringVar()
        self.path_entry = ttk.Entry(row, textvariable=self.path_var)
        self.path_entry.grid(row=0, column=1, sticky="ew")
        self.path_entry.bind("<Return>", lambda _e: self.start())

        self.browse_btn = ttk.Button(row, text="Обзор…", width=9, command=self.browse)
        self.browse_btn.grid(row=0, column=2, padx=6)
        self.start_btn = ttk.Button(row, text="Конвертировать", command=self.start)
        self.start_btn.grid(row=0, column=3)
        self.stop_btn = ttk.Button(row, text="Прервать", command=self.stop)
        self.stop_btn.grid(row=0, column=4, padx=(6, 0))

    def _build_options(self) -> None:
        box = ttk.LabelFrame(self, text="Настройки", padding=8)
        box.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        for col in range(6):
            box.columnconfigure(col, weight=(1 if col in (1, 3, 5) else 0))

        self.keep_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(box, text="Сохранять оригиналы", variable=self.keep_var) \
            .grid(row=0, column=0, columnspan=2, sticky="w")

        self.gpu_var = tk.BooleanVar(value=False)
        self.gpu_check = ttk.Checkbutton(box, text="Кодировать на видеокарте (NVENC)",
                                         variable=self.gpu_var, command=self._on_gpu_toggle)
        self.gpu_check.grid(row=0, column=2, columnspan=2, sticky="w")

        self.probe_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(box, text="Проверять файлы с чужими расширениями",
                        variable=self.probe_var).grid(row=0, column=4, columnspan=2, sticky="w")

        ttk.Label(box, text="Качество видео (crf):").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.crf_var = tk.IntVar(value=18)
        ttk.Spinbox(box, from_=0, to=51, width=5, textvariable=self.crf_var) \
            .grid(row=1, column=1, sticky="w", pady=(8, 0))

        ttk.Label(box, text="Кодек:").grid(row=1, column=2, sticky="e", pady=(8, 0), padx=(0, 6))
        self.codec_var = tk.StringVar(value="h264")
        ttk.Combobox(box, textvariable=self.codec_var, values=("h264", "h265"),
                     state="readonly", width=7).grid(row=1, column=3, sticky="w", pady=(8, 0))

        ttk.Label(box, text="Картинки:").grid(row=1, column=4, sticky="e", pady=(8, 0), padx=(0, 6))
        self.image_var = tk.StringVar(value="без потерь")
        ttk.Combobox(box, textvariable=self.image_var,
                     values=("без потерь", "сжатие q90"), state="readonly", width=13) \
            .grid(row=1, column=5, sticky="w", pady=(8, 0))

        self.map_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(box, text="Записать CSV со списком «было → стало»",
                        variable=self.map_var).grid(row=2, column=0, columnspan=3,
                                                    sticky="w", pady=(8, 0))

        self.option_widgets = [w for w in box.winfo_children()
                               if isinstance(w, (ttk.Checkbutton, ttk.Spinbox, ttk.Combobox))]

    def _build_progress(self) -> None:
        self.status_var = tk.StringVar(value="Укажите папку и нажмите «Конвертировать».")
        ttk.Label(self, textvariable=self.status_var).grid(row=2, column=0, sticky="w",
                                                           pady=(12, 2))
        self.overall = ttk.Progressbar(self, mode="determinate", maximum=1000)
        self.overall.grid(row=3, column=0, sticky="ew")

        self.file_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.file_var).grid(row=4, column=0, sticky="w", pady=(8, 2))
        self.file_bar = ttk.Progressbar(self, mode="determinate", maximum=1000)
        self.file_bar.grid(row=5, column=0, sticky="ew")

    def _build_log(self) -> None:
        box = ttk.Frame(self)
        box.grid(row=6, column=0, sticky="nsew", pady=(12, 0))
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.log_text = tk.Text(box, height=12, wrap="word", state="disabled",
                                font=("Consolas", 9))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(box, command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

    # -------------------------------------------------------------------- события

    def browse(self) -> None:
        chosen = filedialog.askdirectory(title="Выберите папку с медиафайлами",
                                         initialdir=self.path_var.get() or None)
        if chosen:
            self.path_var.set(str(Path(chosen)))

    def _on_gpu_toggle(self) -> None:
        if not self.gpu_var.get() or self.gpu_checked:
            return
        self.gpu_checked = True
        self.log("Проверяю NVENC…")
        self.update_idletasks()
        codec = "hevc" if self.codec_var.get() == "h265" else "h264"
        available, reason = core.nvenc_available(codec)
        if available:
            self.log(f"NVENC доступен ({codec}_nvenc): кодирование пойдёт на видеокарте. "
                     "Быстрее, но файлы примерно на 20% крупнее при том же качестве.")
        else:
            self.gpu_var.set(False)
            self.log(f"NVENC недоступен: {reason}")
            messagebox.showwarning(
                APP_TITLE,
                "NVENC недоступен — кодирование пойдёт на процессоре.\n\n"
                f"Причина: {reason}\n\n"
                "Нужна видеокарта NVIDIA, свежие драйверы и сборка ffmpeg с поддержкой NVENC.")

    def log(self, message: str) -> None:
        if not message:
            return
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_running(self, running: bool) -> None:
        self.start_btn.state(["disabled"] if running else ["!disabled"])
        self.browse_btn.state(["disabled"] if running else ["!disabled"])
        self.path_entry.state(["disabled"] if running else ["!disabled"])
        self.stop_btn.state(["!disabled"] if running else ["disabled"])
        for widget in self.option_widgets:
            widget.state(["disabled"] if running else ["!disabled"])

    # ---------------------------------------------------------------------- запуск

    def build_options(self, root: Path) -> Options:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        map_file = root / f"media_convert_map_{stamp}.csv" if self.map_var.get() else None
        return Options(
            root=root,
            keep_originals=self.keep_var.get(),
            probe_unknown=self.probe_var.get(),
            image_mode="lossless" if self.image_var.get() == "без потерь" else "quality",
            video_codec=self.codec_var.get(),
            crf=max(0, min(51, self.crf_var.get())),
            encoder="nvenc" if self.gpu_var.get() else "cpu",
            map_file=map_file,
        )

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        raw = self.path_var.get().strip().strip('"')
        if not raw:
            messagebox.showinfo(APP_TITLE, "Укажите папку с медиафайлами.")
            return
        try:
            root = Path(raw).expanduser().resolve(strict=True)
        except OSError:
            messagebox.showerror(APP_TITLE, f"Папка не найдена:\n{raw}")
            return
        if not root.is_dir():
            messagebox.showerror(APP_TITLE, f"Это не папка:\n{root}")
            return

        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self.overall["value"] = 0
        self.file_bar["value"] = 0
        self.done_files = self.total_files = 0

        options = self.build_options(root)
        self.cancel = threading.Event()
        self.engine = Engine(options, QueueReporter(self.queue), self.cancel)
        self.status_var.set("Сканирую папку…")
        self.log(f"Папка: {root}")
        self._set_running(True)
        self.worker = threading.Thread(target=self._work, args=(self.engine, options),
                                       daemon=True)
        self.worker.start()

    def _work(self, engine: Engine, options: Options) -> None:
        """Выполняется в отдельном потоке."""
        try:
            plan = engine.scan()
            self.queue.put(("planned", plan))
            if not plan.items:
                self.queue.put(("empty", None))
                return
            problem = core.check_environment(bool(plan.videos_to_convert))
            if problem:
                self.queue.put(("error", problem))
                return
            engine.run(plan)
        except Exception as exc:                    # noqa: BLE001 — иначе поток умрёт молча
            self.queue.put(("error", f"{type(exc).__name__}: {exc}"))

    def stop(self) -> None:
        if self.engine and self.worker and self.worker.is_alive():
            self.cancel.set()
            self.stop_btn.state(["disabled"])
            self.status_var.set("Прерываю: завершаю текущий файл и привожу имена в порядок…")
            self.log("Прерывание по кнопке.")

    # ------------------------------------------------------------- насос сообщений

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                try:
                    self._handle(kind, payload)
                except tk.TclError:
                    return                     # окно закрывают — просто выходим
        except queue.Empty:
            pass
        self._pump_id = self.after(80, self._pump)

    def _handle(self, kind: str, payload) -> None:
        if kind == "log":
            self.log(payload)
        elif kind == "scanning":
            self.status_var.set(f"Сканирую папку… найдено медиафайлов: {payload}")
        elif kind == "planned":
            self._on_planned(payload)
        elif kind == "phase":
            self.status_var.set(payload)
        elif kind == "file_start":
            self.file_var.set(f"Текущий файл: {payload.src.name}")
            self.file_bar["value"] = 0
        elif kind == "progress":
            overall, fraction = payload
            self.overall["value"] = overall * 1000
            self.file_bar["value"] = fraction * 1000
            self._update_status()
        elif kind == "file_done":
            self.done_files += 1
            self.file_bar["value"] = 0
            self._log_item(payload)
            self._update_status()
        elif kind == "empty":
            self.status_var.set("Медиафайлов не найдено.")
            self._set_running(False)
        elif kind == "error":
            self.status_var.set("Ошибка.")
            self.log(str(payload))
            messagebox.showerror(APP_TITLE, str(payload))
            self._set_running(False)
        elif kind == "finished":
            self._on_finished(payload)

    def _on_planned(self, plan: Plan) -> None:
        self.total_files = len(plan.items)
        if not plan.items:
            return
        self.log(f"Найдено: {len(plan.items)} файлов, {human_size(plan.total_bytes)} "
                 f"(картинки: {plan.images}, видео: {plan.videos}; "
                 f"конвертировать: {plan.to_convert})")
        self.status_var.set(f"Файлов: {self.total_files}")

    def _log_item(self, item: Item) -> None:
        if item.status == "converted":
            delta = ""
            if item.src_size and item.out_size:
                delta = f"  {human_size(item.src_size)} → {human_size(item.out_size)}"
            note = f"  ({item.note})" if item.note else ""
            self.log(f"✓ {item.src.name} → {item.stem}{item.target_ext}{delta}{note}")
        elif item.status == "failed":
            self.log(f"✗ {item.src.name}: {item.note}")

    def _update_status(self) -> None:
        if self.total_files:
            self.status_var.set(f"Обработано {self.done_files} из {self.total_files} — "
                                f"{self.overall['value'] / 10:.0f}%")

    def _on_finished(self, summary: Summary) -> None:
        self.overall["value"] = 1000
        self.file_bar["value"] = 0
        self.file_var.set("")
        head = "Прервано" if summary.cancelled else "Готово"
        self.log("─" * 60)
        self.log(f"{head} за {human_time(summary.elapsed)}: конвертировано "
                 f"{summary.converted}, переименовано {summary.renamed}, "
                 f"с ошибками {summary.failed}"
                 + (f", не тронуто {summary.skipped}" if summary.skipped else ""))
        if summary.converted:
            delta = summary.bytes_after - summary.bytes_before
            self.log(f"Объём: {human_size(summary.bytes_before)} → "
                     f"{human_size(summary.bytes_after)} "
                     f"({'+' if delta > 0 else '−'}{human_size(abs(delta))})")
        if summary.map_path:
            self.log(f"Карта переименований: {summary.map_path}")
        self.status_var.set(f"{head}: {summary.converted} конвертировано, "
                            f"{summary.renamed} переименовано, {summary.failed} с ошибками.")
        self._set_running(False)

    def on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_TITLE, "Конвертация ещё идёт. Прервать и выйти?"):
                return
            self.cancel.set()
            # ждём: движку нужно завершить переименование, иначе останутся временные файлы
            self.worker.join(timeout=60)
        if self._pump_id is not None:
            try:
                self.after_cancel(self._pump_id)
            except tk.TclError:
                pass
        self.master.destroy()


def main() -> int:
    root = tk.Tk()
    try:
        root.call("tk", "scaling", 1.3)
    except tk.TclError:
        pass
    try:
        ttk.Style().theme_use("vista" if sys.platform == "win32" else "clam")
    except tk.TclError:
        pass
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    if len(sys.argv) > 1:
        app.path_var.set(sys.argv[1])
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
