"""Layer options and export status in the QGIS Python environment."""
import json
import os
from pathlib import Path
import sys

from copy import deepcopy
from layer_profiles import KEYS, LIMITS, Profiles, group, sources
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
    profiles = Profiles(rows)
    profile_bar = qt.QHBoxLayout()
    toolbar = qt.QHBoxLayout()
    layout.addLayout(profile_bar)
    layout.addLayout(toolbar)
    picker = qt.QComboBox()
    picker.setMinimumContentsLength(20)
    picker.setSizeAdjustPolicy(qt.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    profile_bar.addWidget(qt.QLabel("Профиль:"))
    profile_bar.addWidget(picker)
    view = qt.QAbstractItemView

    class Tree(qt.QTreeWidget):
        def keyPressEvent(self, event):
            if event.key() == 0x01000031:  # F2
                rename()
            else:
                super().keyPressEvent(event)

        def contextMenuEvent(self, event):
            menu = qt.QMenu(self)
            for title, action in commands:
                menu.addAction(title, action)
            menu.exec(event.globalPos())

        def dropEvent(self, event):
            selected = self.selectedItems()
            if len(selected) != 1 or not selected[0].node:
                return event.ignore()
            item = selected[0]
            where = self.dropIndicatorPosition()
            pos = view.DropIndicatorPosition
            point = event.position().toPoint() if hasattr(event, "position") else event.pos()
            dest = self.itemAt(point)
            target = dest.node if dest else None
            parent = dest.parent().node if dest and dest.parent() else None
            if dest and not target:
                target = profiles.nodes[0]
                where = pos.AboveItem
            if where == pos.OnItem and target and "children" in target:
                parent, target = target, None
            if profiles.move(item.node, item.parent().node if item.parent() else None,
                             target, parent, where == pos.BelowItem):
                # We already moved the data. Suppress Qt's second removal.
                event.ignore()
                render()
            else:
                event.ignore()

    tree = Tree()
    tree.setHeaderLabels(["Слой", "Геометрия", "Тени", "2D-рендер", "3D-модель",
                          "Оставить 3D", "Допуск, см", "Макс. зум 2D"])
    tree.setColumnWidth(0, 320)
    for col in range(1, 8):
        tree.setColumnWidth(col, 122)
    tree.setSelectionMode(view.SelectionMode.ExtendedSelection)
    tree.setDragDropMode(view.DragDropMode.InternalMove)
    tree.setExpandsOnDoubleClick(False)
    layout.addWidget(tree)
    layout.addWidget(qt.QLabel("↑ — настройка группы. Перетаскивайте за название. "
                               "Профили сохраняются при нажатии «Экспортировать»."))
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

    def profile():
        return profiles.data[profiles.active]

    workers.valueChanged.connect(lambda n: profile().update(workers=n))
    labels = ["Показать", "Скрыть", "Исключить"]
    items = []

    def update_options():
        for item in items:
            parent = item.parent()
            opts = item.node["options"]
            defaults = parent.node["options"] if parent else {}
            effective = {**defaults, **opts}
            for col, key in enumerate((*KEYS, *LIMITS), 1):
                control = tree.itemWidget(item, col)
                if parent:
                    value = defaults[key]
                    if key in KEYS:
                        control.setItemText(0, "↑ " + labels[STATES.index(value)])
                    else:
                        control.setSpecialValueText("↑ " + str(value))
                if col >= 5 and "children" not in item.node:
                    active = effective["model3d"] != "omit"
                    control.setEnabled(effective["render2d"] != "omit" if col == 7 else
                                       active and (col == 5 or effective["percent"] < 100))

    def change(node, key, value):
        if node is None:
            if value is not None:
                for item in items:
                    opts = item.node["options"]
                    if item.parent():
                        opts.pop(key, None)
                    else:
                        opts[key] = value
                render()
            return
        if value is None:
            node["options"].pop(key, None)
        else:
            node["options"][key] = value
        update_options()

    def add(node, parent=None):
        title = profiles.title(node) if node else "Все слои"
        if node and (id(profile()), node["id"]) in profiles.new:
            title += "  · Новый"
        item = qt.QTreeWidgetItem(parent or tree, [title])
        item.node = node
        if node:
            items.append(item)
            if node["id"] in profiles.rows:
                item.setToolTip(0, profiles.rows[node["id"]]["name"] + "\n" + node["id"])
        optional = bool(parent or not node)
        for col, key in enumerate((*KEYS, *LIMITS), 1):
            value = node["options"].get(key) if node else None
            if key in KEYS:
                field = qt.QComboBox()
                if optional:
                    field.addItem("↑" if parent else "Задать всем…")
                for text, state in zip(labels, STATES):
                    field.addItem(text, state)
                field.setCurrentIndex(STATES.index(value) + int(optional) if value else 0)
                field.currentIndexChanged.connect(lambda i, k=key, f=field: change(node, k, f.itemData(i)))
            else:
                field = qt.QSpinBox()
                field.setRange(0 if optional else 1, LIMITS[key])
                field.setKeyboardTracking(False)
                if not node:
                    field.setSpecialValueText("Всем…")
                if key == "percent":
                    field.setSuffix("%")
                field.setValue(value or 0)
                field.valueChanged.connect(lambda n, k=key: change(node, k, n or None))
            tree.setItemWidget(item, col, field)
        if node and "children" in node:
            for child in node["children"]:
                if child["id"] in profiles.rows:
                    add(child, item)
            item.setExpanded(node["id"] not in collapsed)

    collapsed = set()
    tree.itemCollapsed.connect(lambda item: collapsed.add(item.node["id"]))
    tree.itemExpanded.connect(lambda item: collapsed.discard(item.node["id"]))

    def render():
        picker.blockSignals(True)
        picker.clear()
        picker.addItems(list(profiles.data))
        picker.setCurrentText(profiles.active)
        picker.blockSignals(False)
        workers.setValue(profile()["workers"])
        items.clear()
        tree.clear()
        add(None)
        for node in profiles.nodes:
            if any(child["id"] in profiles.rows for child in sources([node])):
                add(node)
        update_options()

    def switch(name):
        profiles.active = name
        render()

    def ask(title, initial=""):
        text, ok = qt.QInputDialog.getText(dialog, title, "Название:", text=initial)
        return text.strip() if ok else ""

    def edit_profile(copy):
        name = ask("Профиль", "" if copy else profiles.active)
        if name in profiles.data:
            if name != profiles.active or copy:
                qt.QMessageBox.warning(dialog, "Профиль", "Это имя уже занято.")
        elif name:
            profiles.data[name] = deepcopy(profile()) if copy else profiles.data.pop(profiles.active)
            switch(name)

    def remove_profile():
        if len(profiles.data) == 1:
            return
        if qt.QMessageBox.question(dialog, "Удаление", "Удалить текущий профиль?") == qt.QMessageBox.StandardButton.Yes:
            del profiles.data[profiles.active]
            switch(next(iter(profiles.data)))

    def rename():
        item = tree.currentItem()
        if item and item.node:
            title = ask("Переименовать слой", profiles.title(item.node))
            if title:
                item.node["title"] = title
                item.setText(0, title)

    def merge(minimum=2):
        selected = [i.node for i in items if i.isSelected()]
        if len(selected) < minimum or any("children" in n or n not in profiles.nodes for n in selected):
            qt.QMessageBox.information(dialog, "Новый слой", f"Выберите исходные слои верхнего уровня: минимум {minimum}.")
            return
        title = ask("Новый слой")
        if title:
            index = profiles.nodes.index(selected[0])
            for node in selected:
                profiles.nodes.remove(node)
            profiles.nodes.insert(index, group(title, selected))
            render()

    def split():
        for item in items:
            if item.isSelected() and "children" in item.node:
                profiles.split(item.node)
        render()

    commands = [("＋ Создать слой", lambda: merge(1)), ("Объединить", lambda: merge(2)),
                ("Разъединить", split), ("Переименовать", rename)]
    profile_commands = [("＋ Копия", lambda: edit_profile(True)), ("Имя профиля", lambda: edit_profile(False)),
                        ("Удалить профиль", remove_profile)]
    for bar, actions_list in [(profile_bar, profile_commands), (toolbar, commands)]:
        for title, callback in actions_list:
            button = qt.QPushButton(title)
            button.setAutoDefault(False)
            bar.addWidget(button)
            button.clicked.connect(callback)
        bar.addStretch()
    picker.currentTextChanged.connect(switch)
    tree.itemDoubleClicked.connect(lambda *_: rename())
    render()
    output = None

    def save():
        nonlocal output
        output = profiles.result()
        for row in output:
            if row["states"]["model3d"] != "omit" and row["simplification"]["percent"] < 100:
                from model_simplification import optimizer
                try:
                    optimizer()
                except RuntimeError as error:
                    note.setText(str(error))
                    return
        if not any(value != "omit" for row in output for value in row["states"].values()):
            note.setText("Выберите хотя бы один компонент для экспорта.")
            return
        try:
            profiles.save()
        except OSError as error:
            note.setText(str(error))
            return
        dialog.accept()

    export.clicked.connect(save)
    export.setDefault(True)
    dialog.resize(1240, min(740, 330 + len(rows) * 34))
    path.write_text(json.dumps(output if dialog.exec() else None), encoding="utf-8")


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
