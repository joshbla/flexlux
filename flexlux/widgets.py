from PyQt5.QtCore import Qt, QEvent, QPointF, QRectF, QSize
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen
from PyQt5.QtWidgets import QAbstractButton, QCheckBox


class PanelCheckBox(QCheckBox):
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


class PrimaryToggle(QAbstractButton):
    """A small dot and "Primary" label that marks one monitor as primary.

    It sits at the right end of the monitor's name label, no taller than the
    label's text. When the name leaves too little room it shrinks to the dot,
    and if the name still does not fit, the label shows it shortened with the
    full name in its tooltip. Muted draws it faded while the choice has no
    effect. The stylesheet sets the font.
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
