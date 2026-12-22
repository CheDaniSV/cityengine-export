"""Layer options and export status in the QGIS Python environment."""
import json
import os
from pathlib import Path
import sys

KEYS = ("geometry", "shadows", "render2d", "model3d")
STATES = ("on", "hidden", "omit")


def widgets():
    apps = Path(sys.executable).parents[1] / "apps"
    for version in ("qt6", "Qt5"):
        directory = apps / version
        if (directory / "plugins" / "platforms").exists():
            os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(directory / "plugins" / "platforms")
            os.environ["PATH"] = str(directory / "bin") + os.pathsep + os.environ["PATH"]
            if hasattr(os, "add_dll_directory"):
                widgets.dll_handle = os.add_dll_directory(str(directory / "bin"))
            break
    try:
        from PyQt6 import QtWidgets as qt
    except ImportError:
        from PyQt5 import QtWidgets as qt

    return qt


def choose(path):
    path = Path(path)
    rows = json.loads(path.read_bytes())
    qt = widgets()
    app = qt.QApplication.instance() or qt.QApplication([])
    dialog = qt.QDialog()
    dialog.setWindowTitle("CityEngine · Экспорт слоёв")
    layout = qt.QVBoxLayout(dialog)
    layout.addWidget(qt.QLabel("«Показать» и «Скрыть» сохраняют данные в ZIP. «Исключить» убирает их из пакета."))
    layout.addWidget(qt.QLabel("3D: 100% — оригинал. Меньший процент задаёт цель; допуск может ограничить упрощение."))
    table = qt.QTableWidget(len(rows) + 1, 8)
    layout.addWidget(table)
    table.verticalHeader().hide()
    table.setHorizontalHeaderLabels(["Слой", "Геометрия", "Тени", "2D-рендер", "3D-модель",
                                     "Оставить 3D", "Допуск, см", "Макс. зум 2D"])
    table.setColumnWidth(0, 280)
    for col in range(1, 8):
        table.setColumnWidth(col, 128)
    table.setCellWidget(0, 0, qt.QLabel("  Все слои"))
    for i, row in enumerate(rows, 1):
        label = qt.QLabel()
        label.setTextFormat(type(label.textFormat())(0))  # PlainText
        label.setText("  " + row["name"])
        label.setToolTip(row["id"])
        table.setCellWidget(i, 0, label)

    def apply_all(col, index):
        if index:
            for i in range(1, len(rows) + 1):
                table.cellWidget(i, col).setCurrentIndex(index - 1)
            table.cellWidget(0, col).setCurrentIndex(0)

    for col, key in enumerate(KEYS, 1):
        for i in range(len(rows) + 1):
            box = qt.QComboBox()
            if not i:
                box.addItem("Задать всем…")
            box.addItems(["Показать", "Скрыть", "Исключить"])
            if i:
                box.setCurrentIndex(STATES.index(rows[i - 1]["states"][key]))
            else:
                box.currentIndexChanged.connect(lambda index, c=col: apply_all(c, index))
            table.setCellWidget(i, col, box)
    def set_all(col, value):
        if value:
            for i in range(1, len(rows) + 1):
                table.cellWidget(i, col).setValue(value)
            table.cellWidget(0, col).setValue(0)

    for col, key, default, limit in [(5, "percent", 100, 100), (6, "errorCm", 5, 1000), (7, "maxZoom2d", 20, 21)]:
        for i in range(len(rows) + 1):
            spin = qt.QSpinBox()
            spin.setRange(1 if i else 0, limit)
            spin.setKeyboardTracking(False)
            if col == 5:
                spin.setSuffix("%")
            if i:
                settings = rows[i - 1] if col == 7 else rows[i - 1].get("simplification", {})
                spin.setValue(settings.get(key, default))
            else:
                spin.setSpecialValueText("Всем…")
                spin.valueChanged.connect(lambda value, c=col: set_all(c, value))
            table.setCellWidget(i, col, spin)

    def enable_options(i):
        table.cellWidget(i, 7).setEnabled(table.cellWidget(i, 3).currentIndex() != STATES.index("omit"))
        active = table.cellWidget(i, 4).currentIndex() != STATES.index("omit")
        table.cellWidget(i, 5).setEnabled(active)
        table.cellWidget(i, 6).setEnabled(active and table.cellWidget(i, 5).value() < 100)

    for i in range(1, len(rows) + 1):
        table.cellWidget(i, 3).currentIndexChanged.connect(lambda _, r=i: enable_options(r))
        table.cellWidget(i, 4).currentIndexChanged.connect(lambda _, r=i: enable_options(r))
        table.cellWidget(i, 5).valueChanged.connect(lambda _, r=i: enable_options(r))
        enable_options(i)
    note = qt.QLabel("Меньший зум 2D уменьшает размер и детализацию тайлов. Лимиты: ZIP 512 МиБ, после распаковки 1 ГиБ.")
    layout.addWidget(note)
    actions = qt.QHBoxLayout()
    layout.addLayout(actions)
    from processing import concurrency, available_mb
    actions.addWidget(qt.QLabel("Параллелизм сборки:"))
    workers = qt.QSpinBox()
    workers.setRange(0, 24)
    workers.setSpecialValueText(f"Авто ({concurrency(0, available_mb())})")
    workers.setValue(rows[0].get('parallelism') or 0)
    workers.setToolTip("0 — автоматически. До 24 потоков подготовки и процессов рендера. "
                       "Лимит снижается при нехватке памяти. На генерацию CityEngine не влияет.")
    actions.addWidget(workers)
    actions.addStretch()
    cancel, export = qt.QPushButton("Отмена"), qt.QPushButton("Экспортировать")
    actions.addWidget(cancel)
    actions.addWidget(export)
    cancel.clicked.connect(dialog.reject)

    def save():
        rows[0]['parallelism'] = workers.value()
        for i, row in enumerate(rows, 1):
            for col, key in enumerate(KEYS, 1):
                row["states"][key] = STATES[table.cellWidget(i, col).currentIndex()]
            row["simplification"] = dict(percent=table.cellWidget(i, 5).value(),
                                         errorCm=table.cellWidget(i, 6).value())
            row["maxZoom2d"] = table.cellWidget(i, 7).value()
            if row["states"]["model3d"] != "omit" and row["simplification"]["percent"] < 100:
                from model_simplification import optimizer
                try:
                    optimizer()
                except RuntimeError as error:
                    note.setText(str(error))
                    return
        if not any(value != "omit" for row in rows for value in row["states"].values()):
            note.setText("Выберите хотя бы один компонент для экспорта.")
            return
        dialog.accept()

    export.clicked.connect(save)
    export.setDefault(True)
    dialog.resize(1220, min(650, 230 + len(rows) * 32))
    path.write_text(json.dumps(rows if dialog.exec() else None), encoding="utf-8")


def progress_text(info):
    done, total = info['done'], info['total']
    title = info['label'] + f"\n{done:,} / {total:,}".replace(',', ' ')
    if info['item'] and done:
        title += ' · ' + info['item'][:48]
    details = f"Параллелизм: {info['workers']} · Из кэша: {info['hits']}"
    if info['eta'] is not None:
        minutes, seconds = divmod(info['eta'], 60)
        details += f"\nДо конца этапа ≈ {minutes:02}:{seconds:02}"
    if info.get('remaining'):
        minutes, seconds = divmod(info['remaining'], 60)
        details += f"\nДо готовности ZIP ≈ {minutes:02}:{seconds:02} (по прошлой сборке)"
    return title, details


def show_progress(stream, cancel_path):
    from queue import SimpleQueue, Empty
    from threading import Thread
    from time import monotonic

    qt = widgets()
    if qt.__name__.startswith("PyQt6"):
        from PyQt6.QtCore import QTimer, Qt
        flags = Qt.WindowType
    else:
        from PyQt5.QtCore import QTimer, Qt
        flags = Qt
    app = qt.QApplication.instance() or qt.QApplication([])
    events = SimpleQueue()

    def receive():
        # A broken pipe or a terminated host must never look like a successful export.
        for line in stream:
            try:
                state, message = json.loads(line)
            except ValueError:
                break
            events.put((state, message))
            if state in ("done", "error", "cancelled"):
                return
        events.put(("error", "Связь с CityEngine прервалась."))

    class Window(qt.QWidget):
        finished = False

        def closeEvent(self, event):
            if not self.finished:
                event.ignore()
                self.showMinimized()
            else:
                event.accept()

    window = Window()
    window.setWindowTitle("CityEngine · Экспорт карты")
    window.setWindowFlag(flags.WindowStaysOnTopHint)
    window.setWindowFlag(flags.WindowMaximizeButtonHint, False)
    window.setFixedWidth(460)
    window.setStyleSheet("""
        QWidget {background: white; color: #20394a; font: 10pt 'Segoe UI'}
        #heading {font: bold 14pt 'Segoe UI'}
        QProgressBar {background: #e4efee; border: none}
        QProgressBar::chunk, QPushButton {background: #087e72}
        QPushButton {padding: 7px 14px; color: white; border-radius: 6px}
    """)
    layout = qt.QVBoxLayout(window)
    layout.setContentsMargins(22, 18, 22, 18)
    layout.setSpacing(12)
    heading = qt.QLabel("Идёт экспорт карты")
    heading.setObjectName("heading")
    stage = qt.QLabel("Подготовка данных")
    detail = qt.QLabel("Дождитесь сообщения о готовности. В папке ещё может лежать ZIP от прошлого экспорта.")
    elapsed = qt.QLabel()
    bar = qt.QProgressBar()
    bar.setTextVisible(False)
    bar.setRange(0, 0)
    bar.setFixedHeight(6)
    for label in (stage, detail):
        label.setWordWrap(True)
        label.setTextFormat(type(label.textFormat())(0))
    for control in (heading, stage, bar, detail):
        layout.addWidget(control)
    actions = qt.QHBoxLayout()
    layout.addLayout(actions)
    actions.addWidget(elapsed)
    actions.addStretch()
    cancel = qt.QPushButton("Отменить экспорт")
    actions.addWidget(cancel)

    def request_cancel():
        try:
            cancel_path.touch()
        except OSError as error:
            detail.setText(f"Не удалось отправить запрос отмены: {error}")
        else:
            cancel.setEnabled(False)
            heading.setText("Отмена экспорта…")
            detail.setText("Дождитесь завершения текущей операции CityEngine или сборщика.")
        window.adjustSize()

    cancel.clicked.connect(request_cancel)
    folder = qt.QPushButton("Открыть папку")
    close = qt.QPushButton("Закрыть")
    close.clicked.connect(window.close)
    for button in (folder, close):
        actions.addWidget(button)
        button.hide()

    started = monotonic()
    timer = QTimer(window)

    def update():
        minutes, seconds = divmod(int(monotonic() - started), 60)
        elapsed.setText(f"Время {minutes:02}:{seconds:02}")
        try:
            while True:
                state, message = events.get_nowait()
                if state == "progress":
                    if cancel.isEnabled():
                        title, details = progress_text(message)
                        stage.setText(title)
                        detail.setText(details)
                        bar.setRange(0, max(1, message['total']))
                        bar.setValue(message['done'])
                        window.adjustSize()
                    continue
                if state == "saving":
                    cancel.hide()
                    heading.setText("Завершение экспорта")
                if state in ("working", "saving"):
                    bar.setRange(0, 0)
                    if cancel.isEnabled():
                        detail.setText("Дождитесь сообщения о готовности ZIP.")
                    stage.setText(message)
                    window.adjustSize()
                    continue
                timer.stop()
                window.finished = True
                cancel.hide()
                bar.hide()
                close.show()
                if state == "cancelled":
                    heading.setText("Экспорт отменён")
                    stage.setText(message)
                    detail.hide()
                elif state == "done" and Path(message).is_file():
                    path = Path(message)
                    heading.setText("Экспорт завершён")
                    heading.setStyleSheet("color: #087e72")
                    stage.setText("ZIP проверен и готов к загрузке на сайт.")
                    detail.setText(str(path))
                    folder.clicked.connect(lambda: os.startfile(str(path.parent)))
                    folder.show()
                else:
                    heading.setText("Готовность ZIP не подтверждена")
                    heading.setStyleSheet("color: #ac382a")
                    stage.setText("Не загружайте архив до успешного экспорта.")
                    detail.hide()
                    reason = qt.QPlainTextEdit()
                    reason.setReadOnly(True)
                    reason.setMinimumHeight(155)
                    reason.setPlainText(message)
                    layout.insertWidget(3, reason)
                    folder.setText("Копировать ошибку")
                    folder.clicked.connect(lambda: app.clipboard().setText(message))
                    folder.show()
                window.setWindowTitle(heading.text())
                window.showNormal()
                window.adjustSize()
                window.move(screen.right() - window.width() - 32, screen.bottom() - window.height() - 80)
                window.raise_()
                return
        except Empty:
            pass

    timer.timeout.connect(update)
    timer.start(200)
    update()
    window.show()
    screen = app.primaryScreen().availableGeometry()
    window.move(screen.right() - window.width() - 32, screen.bottom() - window.height() - 80)
    Thread(target=receive, daemon=True).start()
    print("ready", flush=True)
    app.exec()


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--progress":
    show_progress(sys.stdin, Path(sys.argv[2]))
