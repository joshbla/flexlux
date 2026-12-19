from PyQt5.QtCore import Qt, QEvent, QPoint, QPointF, QRectF, QSize, QTime, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen
from PyQt5.QtWidgets import (QAbstractButton, QCheckBox, QSlider, QStyle, QStyleOptionSlider, QTimeEdit,
                             QToolTip)

from flexlux.platform_ui import get_ui_config

_KEYBOARD_FOCUS_REASONS = (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)


def _focus_pen():
    return QPen(QColor(get_ui_config().focus_ring_color), 2)


class _FocusRing:
    """Tracks whether focus came from the keyboard, since, as on macOS, a
    control clicked with the pointer shows no focus ring."""

    _keyboard_focus = False

    def _set_keyboard_focus(self, on):
        if on != self._keyboard_focus:
            self._keyboard_focus = on
            self.update()

    def focusInEvent(self, event):
        self._set_keyboard_focus(event.reason() in _KEYBOARD_FOCUS_REASONS)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._set_keyboard_focus(False)
        super().focusOutEvent(event)

    def keyPressEvent(self, event):
        self._set_keyboard_focus(True)
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        self._set_keyboard_focus(False)
        super().mousePressEvent(event)


class PanelCheckBox(_FocusRing, QCheckBox):
    """Checkbox drawn by FlexLux so it looks the same on every platform.

    The stylesheet still sets the label's font and color.
    """

    _BOX = 14
    _GAP = 6

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)
        # Layouts otherwise use the platform style's checkbox margins, which
        # can overlap the label with neighboring widgets.
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)

    def sizeHint(self):
        metrics = self.fontMetrics()
        width = self._BOX + self._GAP + metrics.horizontalAdvance(self.text())
        return QSize(width, max(self._BOX, metrics.height()) + 4)

    def minimumSizeHint(self):
        return self.sizeHint()

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        box = QRectF(0.5, (self.height() - self._BOX) / 2 + 0.5, self._BOX - 1, self._BOX - 1)
        dim = 1.0 if self.isEnabled() else 0.4

        border = QColor("#8a8a8a" if self.isChecked() else "#4a4a4a")
        fill = QColor("#3a3a3a" if self.isChecked() else "#1c1c1c")
        if self.underMouse() and self.isEnabled():
            border = QColor("#aaaaaa")
        border.setAlphaF(dim)
        painter.setPen(QPen(border, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(box, 3, 3)

        if self._keyboard_focus and self.hasFocus():
            painter.setPen(_focus_pen())
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(box.adjusted(-1, -1, 1, 1), 4, 4)

        if self.isChecked():
            check = QPainterPath(QPointF(box.left() + 3.2, box.center().y() + 0.2))
            check.lineTo(QPointF(box.left() + 5.8, box.bottom() - 3.4))
            check.lineTo(QPointF(box.right() - 3, box.top() + 3.6))
            color = QColor("#ffffff")
            color.setAlphaF(dim)
            painter.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(check)

        text_color = self.palette().color(QPalette.WindowText)
        text_color.setAlphaF(dim)
        painter.setPen(text_color)
        painter.setFont(self.font())
        text_rect = QRectF(self._BOX + self._GAP, 0, self.width() - self._BOX - self._GAP, self.height())
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, self.text())

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class PrimaryToggle(_FocusRing, QAbstractButton):
    """A small dot and "Primary" label that marks one monitor as primary.

    It sits at the right end of the monitor's name label, no taller than the
    label's text. When the name leaves too little room it shrinks to the dot,
    and if the name still does not fit, the label shows it shortened with the full name in its tooltip.
    Muted draws it faded while the choice has no effect. The stylesheet sets
    the font.
    """

    _DOT = 7
    _GAP = 4
    _PAD = 6

    def __init__(self, label, name):
        super().__init__(label)
        self.setText("Primary")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self._muted = False
        self._compact = False
        self._label = label
        self._name = name
        label.setToolTip(name)
        label.installEventFilter(self)

    def set_muted(self, muted):
        self._muted = muted
        self.update()

    def _width(self, compact):
        width = self._PAD + self._DOT
        if not compact:
            width += self._GAP + self.fontMetrics().horizontalAdvance(self.text())
        return width

    def sizeHint(self):
        return QSize(self._width(self._compact), self.fontMetrics().height())

    def minimumSizeHint(self):
        return self.sizeHint()

    def eventFilter(self, obj, event):
        if obj is self._label and event.type() == QEvent.Resize:
            self._fit()
        return False

    def _fit(self):
        self.ensurePolished()
        self._label.ensurePolished()
        metrics = self._label.fontMetrics()
        available = self._label.width()
        name_width = metrics.horizontalAdvance(self._name)
        compact = name_width + self._width(False) > available
        room = available - self._width(compact)
        shown = self._name if name_width <= room else metrics.elidedText(self._name, Qt.ElideRight, room)
        if compact != self._compact:
            self._compact = compact
            self.updateGeometry()
            self.update()
        if self._label.text() != shown:
            self._label.setText(shown)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        alpha = 0.5 if self._muted else 1.0
        hover = self.underMouse()
        dot = QRectF(self._PAD + 0.5, (self.height() - self._DOT) / 2 + 0.5, self._DOT - 1, self._DOT - 1)
        if self.isChecked():
            color = QColor("#dddddd")
            text = QColor("#aaaaaa")
            color.setAlphaF(alpha)
            painter.setPen(QPen(color, 1))
            painter.setBrush(color)
        else:
            color = QColor("#aaaaaa" if hover else "#4a4a4a")
            text = QColor("#aaaaaa" if hover else "#555555")
            color.setAlphaF(alpha)
            painter.setPen(QPen(color, 1))
            painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(dot)
        if self._keyboard_focus and self.hasFocus():
            painter.setPen(_focus_pen())
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(dot.adjusted(-2, -2, 2, 2))
        if self._compact:
            return
        text.setAlphaF(alpha)
        painter.setPen(text)
        painter.setFont(self.font())
        left = self._PAD + self._DOT + self._GAP
        painter.drawText(QRectF(left, 0, self.width() - left, self.height()),
                         Qt.AlignLeft | Qt.AlignVCenter, self.text())

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)


class BrightnessSlider(_FocusRing, QSlider):
    """Horizontal slider with an optional detent and a described value.

    While dragged or clicked with the pointer, positions within snap_range
    of snap_to settle on it, so the midpoint is easy to hit. Arrow keys,
    Page Up/Down and the scroll wheel are deliberate and step through the
    detent one value at a time, so every value stays reachable and nothing
    jumps. describe(value) gives the text shown in the tooltip, next to the
    handle after each user change, and read by screen readers.
    """

    def __init__(self, parent=None, minimum=0, maximum=200, snap_to=None, snap_range=5, describe=str):
        super().__init__(Qt.Horizontal, parent)
        self.setRange(minimum, maximum)
        self._snap_to = snap_to
        self._snap_range = snap_range
        self._describe = describe
        self._pointer = False
        self.actionTriggered.connect(self._on_action)
        self.valueChanged.connect(self.update_value_text)
        self.update_value_text()

    def set_describe(self, describe):
        self._describe = describe
        self.update_value_text()

    def _on_action(self, action):
        if (self._pointer and self._snap_to is not None and self.sliderPosition() != self._snap_to
                and abs(self.sliderPosition() - self._snap_to) <= self._snap_range):
            self.setSliderPosition(self._snap_to)
        # The new value is applied after this signal, so show it once it is.
        QTimer.singleShot(0, self._show_value_tip)

    def update_value_text(self, *_):
        """Call when the text describe gives may have changed without the
        value changing, or after setting the value with signals blocked."""
        text = self._describe(self.value())
        self.setToolTip(text)
        self.setAccessibleDescription(text)

    def _handle_rect(self):
        option = QStyleOptionSlider()
        self.initStyleOption(option)
        return self.style().subControlRect(QStyle.CC_Slider, option, QStyle.SC_SliderHandle, self)

    def _show_value_tip(self):
        if not self.isVisible():
            return
        handle = self._handle_rect()
        QToolTip.showText(self.mapToGlobal(QPoint(handle.center().x(), handle.top())), self.toolTip(), self)

    def mousePressEvent(self, event):
        self._pointer = True
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self._pointer = False

    def paintEvent(self, event):
        super().paintEvent(event)
        if not (self._keyboard_focus and self.hasFocus()):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(_focus_pen())
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QRectF(self._handle_rect()).adjusted(-1, -1, 1, 1))


class PanelTimeEdit(QTimeEdit):
    """Time field whose edits count once the user means them.

    committed fires on Return, on leaving the field, and after each arrow
    step, not on every keystroke, so half-typed times never reach the
    schedule. Escape throws away typing not yet committed; with nothing to
    throw away it passes on, so the panel closes as usual. setTime() from
    code sets the committed time. set_invalid() marks the field and gives
    screen readers the reason.
    """

    committed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        # A scroll over the panel must not change a time it merely passes.
        self.setFocusPolicy(Qt.StrongFocus)
        self._committed_time = self.time()
        self._invalid = False
        self.editingFinished.connect(self._commit)

    def setTime(self, time):
        self._committed_time = QTime(time)
        super().setTime(time)

    def set_invalid(self, message):
        """message: why the entered times are refused, or "" once they are not."""
        self._invalid = bool(message)
        self.setAccessibleDescription(message)
        self.update()

    def _committed_text(self):
        shown = self.dateTime()
        shown.setTime(self._committed_time)
        return self.textFromDateTime(shown)

    def _commit(self):
        if self.time() != self._committed_time:
            self._committed_time = self.time()
            self.committed.emit()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def stepBy(self, steps):
        super().stepBy(steps)
        self._commit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self.text() != self._committed_text():
            self.setTime(self._committed_time)
            self.selectAll()
            event.accept()
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event):
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        ring = self.hasFocus()
        if not (ring or self._invalid):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = _focus_pen() if ring else QPen(QColor("#c08040"), 1)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 3, 3)
