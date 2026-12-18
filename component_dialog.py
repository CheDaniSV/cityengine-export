"""Layer options in the QGIS worker, independent of CityEngine's Python version."""
import json
import os
from pathlib import Path
import sys

KEYS = ("geometry", "shadows", "render2d", "model3d")
STATES = ("on", "hidden", "omit")


def choose(path):
    path = Path(path)
    rows = json.loads(path.read_bytes())
    apps = Path(sys.executable).parents[1] / "apps"
    for version in ("qt6", "Qt5"):
        directory = apps / version
        if (directory / "plugins" / "platforms").exists():
            os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = str(directory / "plugins" / "platforms")
            os.environ["PATH"] = str(directory / "bin") + os.pathsep + os.environ["PATH"]
            if hasattr(os, "add_dll_directory"):
                handle = os.add_dll_directory(str(directory / "bin"))
            break
    try:
        from PyQt6 import QtWidgets as qt
    except ImportError:
        from PyQt5 import QtWidgets as qt

    app = qt.QApplication.instance() or qt.QApplication([])
    dialog = qt.QDialog()
    dialog.setWindowTitle("CityEngine · Экспорт слоёв")
    layout = qt.QVBoxLayout(dialog)
    layout.addWidget(qt.QLabel("«Показать» и «Скрыть» сохраняют данные в ZIP. «Исключить» убирает их из пакета."))
    table = qt.QTableWidget(len(rows) + 1, 5)
    layout.addWidget(table)
    table.verticalHeader().hide()
    table.setHorizontalHeaderLabels(["Слой", "Геометрия", "Тени", "2D-рендер", "3D-модель"])
    table.setColumnWidth(0, 280)
    for col in range(1, 5):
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
    note = qt.QLabel("Для большой сцены исключите ненужные модели. Размер ZIP на сайте ограничен 256 МБ.")
    layout.addWidget(note)
    actions = qt.QHBoxLayout()
    layout.addLayout(actions)
    actions.addStretch()
    cancel, export = qt.QPushButton("Отмена"), qt.QPushButton("Экспортировать")
    actions.addWidget(cancel)
    actions.addWidget(export)
    cancel.clicked.connect(dialog.reject)

    def save():
        for i, row in enumerate(rows, 1):
            for col, key in enumerate(KEYS, 1):
                row["states"][key] = STATES[table.cellWidget(i, col).currentIndex()]
        if not any(value != "omit" for row in rows for value in row["states"].values()):
            note.setText("Выберите хотя бы один компонент для экспорта.")
            return
        dialog.accept()

    export.clicked.connect(save)
    export.setDefault(True)
    dialog.resize(850, min(650, 200 + len(rows) * 32))
    path.write_text(json.dumps(rows if dialog.exec() else None), encoding="utf-8")
