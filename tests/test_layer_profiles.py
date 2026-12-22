import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from layer_profiles import Profiles, KEYS, group


class LayerProfiles(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.rows = [dict(id=str(n), name="Исходный " + str(n), states=dict.fromkeys(KEYS, "on"),
                          scene="Сцена.cej", presetRoot=root.name, parallelism=4) for n in range(4)]
        self.rows[1]["simplification"] = dict(percent=35)

    def test_partial_selection(self):
        p = Profiles(self.rows)
        g = group("Здания", p.nodes[:2])
        p.nodes[:2] = [g]
        g["options"].update(model3d="hidden", percent=60)
        p.save()
        self.rows[1]["name"] = "Дом"
        partial = Profiles(self.rows[1:2])
        self.assertEqual(partial.result()[0]["display"], dict(id=g["id"], title="Здания", label="Дом"))
        partial.save()
        p = Profiles(self.rows)
        self.assertEqual([r["simplification"]["percent"] for r in p.result()], [60, 35, 100, 100])
        self.assertEqual(p.result()[1]["states"]["model3d"], "hidden")

    def test_reorder_transfer_split(self):
        p = Profiles(self.rows)
        a, b = group("A", p.nodes[:2]), group("B", p.nodes[2:])
        p.nodes[:] = [a, b]
        self.assertFalse(p.move(a, None, None, b))
        p.move(b, None, a, None)
        p.move(a["children"][1], a, b["children"][0], b, True)
        p.move(a["children"][0], a, b, None)
        p.split(b)
        self.assertEqual([r["id"] for r in p.result()], ["0", "2", "1", "3"])
        self.assertEqual(p.result()[2]["simplification"]["percent"], 35)

    def test_dialog(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import component_dialog as c
        qt = c.widgets()
        if qt.__name__.startswith("PyQt6"):
            from PyQt6.QtCore import QTimer
        else:
            from PyQt5.QtCore import QTimer
        app = qt.QApplication.instance() or qt.QApplication([])
        path = Path(self.rows[0]["presetRoot"]) / "choices.json"
        path.write_text(json.dumps(self.rows))
        errors = []

        def edit():
            dialog = app.activeModalWidget()
            try:
                tree = dialog.findChild(qt.QTreeWidget)
                buttons = {b.text(): b for b in dialog.findChildren(qt.QPushButton)}
                def click(title, name):
                    with patch.object(qt.QInputDialog, "getText", return_value=(name, True)):
                        buttons[title].click()
                tree.topLevelItem(1).setSelected(True)
                tree.topLevelItem(2).setSelected(True)
                click("Объединить", "Дома")
                tree.itemWidget(tree.topLevelItem(1), 4).setCurrentIndex(1)
                click("＋ Копия", "Проба")
                tree.setCurrentItem(tree.topLevelItem(1))
                click("Переименовать", "Здания")
                buttons["Экспортировать"].click()
            except Exception as exc:
                errors.append(exc)
                dialog.reject()

        QTimer.singleShot(0, edit)
        QTimer.singleShot(5000, app.quit)
        c.choose(path)
        if errors:
            raise errors[0]
        p = Profiles(self.rows)
        self.assertEqual(p.active, "Проба")
        output = json.loads(path.read_bytes())
        self.assertEqual(output, p.result())
        self.assertEqual(output[1]["display"]["title"], "Здания")
        self.assertEqual(output[1]["states"]["model3d"], "hidden")
        p.active = "Основная карта"
        self.assertEqual(p.result()[0]["display"]["title"], "Дома")
        path.write_text(json.dumps(self.rows))
        QTimer.singleShot(0, lambda: app.activeModalWidget().reject())
        c.choose(path)
        self.assertIsNone(json.loads(path.read_bytes()))
