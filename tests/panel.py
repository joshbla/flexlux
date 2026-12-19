"""Offscreen checks for the panel widgets: venv/bin/python -m unittest tests/panel.py"""
import os
import sys
import types
import unittest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt, QTime  # noqa: E402
from PyQt5.QtGui import QMouseEvent, QWheelEvent  # noqa: E402
from PyQt5.QtTest import QTest  # noqa: E402
from PyQt5.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv)

from flexlux.app import FlexLuxApp  # noqa: E402
from flexlux.widgets import BrightnessSlider, PanelCheckBox, PanelTimeEdit, PrimaryToggle  # noqa: E402


class _Panel(QWidget):
    def __init__(self):
        super().__init__()
        self.escapes = 0

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.escapes += 1


def _show(*widgets):
    panel = _Panel()
    layout = QVBoxLayout(panel)
    for widget in widgets:
        layout.addWidget(widget)
    panel.show()
    QTest.qWaitForWindowExposed(panel)
    panel.activateWindow()
    QTest.qWaitForWindowActive(panel)
    return panel


class BrightnessSliderTest(unittest.TestCase):
    def setUp(self):
        self.slider = BrightnessSlider(None, snap_to=100, describe=lambda v: "Off" if v == 0 else f"Value {v}")
        self.slider.setFixedWidth(424)
        self.slider.setValue(100)
        self.panel = _show(self.slider)
        self.slider.setFocus(Qt.TabFocusReason)

    def tearDown(self):
        self.panel.close()

    def _mouse(self, kind, value, buttons):
        s = self.slider
        x = int(12 + (s.width() - 24) * (value - s.minimum()) / (s.maximum() - s.minimum()))
        QApplication.sendEvent(s, QMouseEvent(kind, QPointF(x, s.height() / 2), Qt.LeftButton, buttons, Qt.NoModifier))

    def test_keys_step_through_midpoint(self):
        QTest.keyClick(self.slider, Qt.Key_Right)
        self.assertEqual(self.slider.value(), 101)
        QTest.keyClick(self.slider, Qt.Key_Left)
        QTest.keyClick(self.slider, Qt.Key_Left)
        self.assertEqual(self.slider.value(), 99)

    def test_wheel_leaves_midpoint(self):
        point = QPointF(10, 10)
        wheel = QWheelEvent(point, QPointF(self.slider.mapToGlobal(QPoint(10, 10))), QPoint(0, 0), QPoint(0, 120),
                            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        QApplication.sendEvent(self.slider, wheel)
        self.assertTrue(100 < self.slider.value() <= 103)

    def test_drag_snaps_only_near_midpoint(self):
        self.slider.setValue(150)
        self._mouse(QEvent.MouseButtonPress, 150, Qt.LeftButton)
        self._mouse(QEvent.MouseMove, 103, Qt.LeftButton)
        self.assertEqual(self.slider.value(), 100)
        self._mouse(QEvent.MouseMove, 120, Qt.LeftButton)
        self.assertTrue(115 <= self.slider.value() <= 125)
        self._mouse(QEvent.MouseButtonRelease, 120, Qt.NoButton)
        self.slider.setValue(102)
        QTest.keyClick(self.slider, Qt.Key_Left)
        self.assertEqual(self.slider.value(), 101)

    def test_value_text(self):
        self.slider.setValue(0)
        self.assertEqual((self.slider.toolTip(), self.slider.accessibleDescription()), ("Off", "Off"))
        self.slider.blockSignals(True)
        self.slider.setValue(1)
        self.slider.blockSignals(False)
        self.slider.update_value_text()
        self.assertEqual(self.slider.accessibleDescription(), "Value 1")
        self.slider.grab()


class PanelTimeEditTest(unittest.TestCase):
    def setUp(self):
        self.edit = PanelTimeEdit()
        self.edit.setDisplayFormat("HH:mm")
        self.edit.setTime(QTime(20, 0))
        self.panel = _show(self.edit)
        self.commits = []
        self.edit.committed.connect(lambda: self.commits.append(self.edit.time()))
        self.edit.setFocus(Qt.TabFocusReason)

    def tearDown(self):
        self.panel.close()

    def _type_hour(self, text):
        self.edit.setSelectedSection(PanelTimeEdit.HourSection)
        QTest.keyClicks(self.edit, text)

    def test_escape_discards_typing(self):
        self._type_hour("21")
        self.assertEqual(self.commits, [])
        QTest.keyClick(self.edit, Qt.Key_Escape)
        self.assertEqual((self.edit.time(), self.edit.text()), (QTime(20, 0), "20:00"))
        self.assertEqual(self.commits, [])
        self.assertEqual(self.panel.escapes, 0)

    def test_escape_with_nothing_typed_reaches_panel(self):
        QTest.keyClick(self.edit, Qt.Key_Escape)
        self.assertEqual(self.panel.escapes, 1)

    def test_commits_on_return_arrow_and_leaving(self):
        self._type_hour("21")
        QTest.keyClick(self.edit, Qt.Key_Return)
        self.assertEqual(self.commits, [QTime(21, 0)])
        QTest.keyClick(self.edit, Qt.Key_Up)
        self.assertEqual(len(self.commits), 2)
        self._type_hour("05")
        self.edit.clearFocus()
        self.assertEqual(self.commits[-1], QTime(5, self.edit.time().minute()))

    def test_invalid_reason_is_readable(self):
        self.edit.set_invalid("Wake up must start after wind down ends.")
        self.assertTrue(self.edit.accessibleDescription().startswith("Wake up"))
        self.edit.grab()
        self.edit.set_invalid("")
        self.assertEqual(self.edit.accessibleDescription(), "")


class FocusRingTest(unittest.TestCase):
    def test_ring_only_for_keyboard_focus(self):
        label = QLabel("A rather long monitor name here")
        label.setFixedWidth(150)
        toggle = PrimaryToggle(label, label.text())
        QVBoxLayout(label).addWidget(toggle, 0, Qt.AlignRight)
        checkbox = PanelCheckBox("Link Monitors")
        panel = _show(label, checkbox)
        toggle._fit()
        self.assertTrue(toggle._compact)
        checkbox.setFocus(Qt.MouseFocusReason)
        toggle.setFocus(Qt.TabFocusReason)
        self.assertTrue(toggle._keyboard_focus)
        toggle.grab()
        checkbox.setFocus(Qt.TabFocusReason)
        self.assertTrue(checkbox._keyboard_focus)
        checkbox.grab()
        QTest.mouseClick(checkbox, Qt.LeftButton)
        self.assertFalse(checkbox._keyboard_focus)
        panel.close()


class DescribeBrightnessTest(unittest.TestCase):
    """FlexLuxApp's wording, run against a stand-in for the app's state."""

    def _app(self, hw=True, gamma_key=None, screen=0, black=False):
        state = types.SimpleNamespace(
            _hw_capable=[hw], _gamma_keys=[gamma_key],
            _screen_for_monitor=lambda i: screen, _blacked_out=lambda i: black,
            _overlay_alpha_for_value=FlexLuxApp._overlay_alpha_for_value)
        return lambda value: FlexLuxApp._describe_brightness(state, 0, value)

    def test_wording(self):
        describe = self._app()
        self.assertEqual(describe(150), "Brightness 50%")
        self.assertEqual(describe(100), "Lowest brightness, not dimmed")
        self.assertEqual(self._app(hw=False)(100), "Not dimmed")
        self.assertEqual(describe(50), "45% darker")
        self.assertEqual(describe(0), "90% darker, the darkest that keeps the screen readable")
        self.assertEqual(self._app(black=True)(0), "Off")
        self.assertEqual(self._app(gamma_key="k")(0), describe(0))
        self.assertIn("cannot tell which screen", self._app(screen=None)(40))


if __name__ == "__main__":
    unittest.main()
