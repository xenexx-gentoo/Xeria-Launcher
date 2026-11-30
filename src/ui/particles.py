import contextlib

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QLinearGradient, QPainter
from PyQt6.QtWidgets import QApplication, QWidget

from core import theme


def _paint_base(widget):
    p = QPainter(widget)
    w, h = widget.width(), widget.height()
    if w > 0 and h > 0:
        base = QLinearGradient(0, 0, w, h)
        base.setColorAt(0.0, QColor(theme.BG).darker(120))
        base.setColorAt(0.55, QColor(theme.BG))
        base.setColorAt(1.0, QColor(theme.BG).lighter(112))
        p.fillRect(widget.rect(), base)
    p.end()


class ParticleBackground(QWidget):

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def set_mask_widget(self, widget):
        pass

    def refresh_theme(self):
        self.update()

    def set_mouse(self, pos):
        pass

    def paintEvent(self, ev):
        _paint_base(self)


class LineFieldBackground(QWidget):

    frame_ready = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def refresh_theme(self):
        self.update()

    def set_mouse(self, pos):
        pass

    def paintEvent(self, ev):
        _paint_base(self)


class ParticleOverlayMixin:
    _bg = None

    def _install_particles(self):
        try:
            central = self.centralWidget()
        except Exception:  # noqa: BLE001
            return
        if central is None:
            return
        bg = ParticleBackground(central)
        bg.lower()
        bg.setGeometry(central.rect())
        self._bg = bg
        app = QApplication.instance()
        app.installEventFilter(self)

    def _resize_bg(self):
        if self._bg is None:
            return
        with contextlib.suppress(Exception):
            central = self.centralWidget()
            if central is not None:
                self._bg.setGeometry(central.rect())

    def eventFilter(self, obj, event):
        return super().eventFilter(obj, event)
