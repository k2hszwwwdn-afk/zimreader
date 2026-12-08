#!/usr/bin/env python3
"""ZIM Reader: browses ZIM archives like a web browser, with glass controls."""
import os
import sys
from urllib.parse import unquote

import libzim
from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QPointF, QRectF, QSettings, QUrl, Qt
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QIcon,
    QPainter,
    QPalette,
    QPen,
    QPolygonF,
)
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineUrlRequestJob,
    QWebEngineUrlScheme,
    QWebEngineUrlSchemeHandler,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(HERE, "zimreader.svg")
SCHEME = "zim"
PAPER = QColor(22, 25, 37)  # Sweet dark background
SETTINGS = QSettings("zimreader", "ZIM Reader")

# Applied before the page's own styles so archived pages get the dark theme without a white flash.
PAGE_STYLE_JS = """
(function () {
  function apply() {
    var s = document.createElement('style');
    s.id = 'zr-style';
    s.textContent =
      'html,body{background:#161925!important;}' +
      'body{color:#d9dde8!important;font-family:Georgia,"Noto Serif",serif;font-size:19px;line-height:1.6;' +
      'margin:0!important;padding:56px 72px 120px 72px!important;box-sizing:border-box;}' +
      'body *{background-color:transparent!important;background-image:none!important;box-shadow:none!important;' +
      'color:inherit!important;}' +
      'body img{max-width:100%!important;height:auto!important;}' +
      'body a{color:#d58cff!important;}';
    (document.head || document.documentElement).appendChild(s);
  }
  if (document.documentElement) {
    apply();
  } else {
    new MutationObserver(function (_records, observer) {
      if (document.documentElement) {
        observer.disconnect();
        apply();
      }
    }).observe(document, {childList: true, subtree: true});
  }
})();
"""


class ZimSchemeHandler(QWebEngineUrlSchemeHandler):
    """Serves zim://book/<path> requests straight from the archive."""

    def __init__(self, archive, parent=None):
        super().__init__(parent)
        self.archive = archive

    def requestStarted(self, job):
        path = unquote(job.requestUrl().path()).lstrip("/")
        try:
            if path:
                if not self.archive.has_entry_by_path(path):
                    job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound)
                    return
                entry = self.archive.get_entry_by_path(path)
            else:
                entry = self.archive.main_entry
            if entry.is_redirect:
                entry = entry.get_redirect_entry()
            item = entry.get_item()
            content = QByteArray(bytes(item.content))
            mime = item.mimetype
        except Exception:
            job.fail(QWebEngineUrlRequestJob.Error.UrlNotFound)
            return
        buf = QBuffer(job)
        buf.setData(content)
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        job.reply(QByteArray(mime.encode()), buf)


class ReaderPage(QWebEnginePage):
    def __init__(self, viewer, profile):
        super().__init__(profile, viewer)
        self.setBackgroundColor(PAPER)
        style = QWebEngineScript()
        style.setName("zr-style")
        style.setSourceCode(PAGE_STYLE_JS)
        style.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        style.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        style.setRunsOnSubFrames(False)
        self.scripts().insert(style)

    def acceptNavigationRequest(self, url, nav_type, is_main_frame):
        if url.scheme() == SCHEME:
            return True
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
        return False


class GlassButton(QAbstractButton):
    """Round liquid-glass button that magnifies the page behind it; glyph: left, right, or home."""

    SIZE = 68

    def __init__(self, glyph, parent=None):
        super().__init__(parent)
        self.glyph = glyph
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _event):
        pal = self.palette()
        accent = pal.color(QPalette.ColorRole.Highlight)
        fill = pal.color(QPalette.ColorRole.Button)
        if self.isDown():
            fill = fill.darker(115)
        elif self.underMouse():
            fill = QColor(
                (fill.red() + accent.red()) // 2,
                (fill.green() + accent.green()) // 2,
                (fill.blue() + accent.blue()) // 2,
            )
        glyph_color = accent if self.underMouse() else pal.color(QPalette.ColorRole.ButtonText)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            p.setOpacity(0.35)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        p.setPen(QPen(accent if self.underMouse() else fill.lighter(140), 1.5))
        p.setBrush(fill)
        p.drawEllipse(r)
        c = r.center()
        self._draw_glyph(p, c, glyph_color)
        p.end()

    def _draw_glyph(self, p, c, color):
        p.setPen(QPen(color, 3.2, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        if self.glyph == "left":
            p.drawPolyline(QPolygonF([QPointF(c.x() + 6, c.y() - 12), QPointF(c.x() - 6, c.y()),
                                      QPointF(c.x() + 6, c.y() + 12)]))
        elif self.glyph == "right":
            p.drawPolyline(QPolygonF([QPointF(c.x() - 6, c.y() - 12), QPointF(c.x() + 6, c.y()),
                                      QPointF(c.x() - 6, c.y() + 12)]))
        else:
            p.drawPolyline(QPolygonF([QPointF(c.x() - 14, c.y() - 1), QPointF(c.x(), c.y() - 14),
                                      QPointF(c.x() + 14, c.y() - 1)]))
            p.drawPolyline(QPolygonF([QPointF(c.x() - 10, c.y() - 1), QPointF(c.x() - 10, c.y() + 13),
                                      QPointF(c.x() + 10, c.y() + 13), QPointF(c.x() + 10, c.y() - 1)]))
            p.drawPolyline(QPolygonF([QPointF(c.x() - 3, c.y() + 13), QPointF(c.x() - 3, c.y() + 6),
                                      QPointF(c.x() + 3, c.y() + 6), QPointF(c.x() + 3, c.y() + 13)]))


class Viewer(QWidget):
    """Shows one ZIM archive as a web page with browser-style back/forward and glass controls."""

    def __init__(self, path, on_home, parent=None):
        super().__init__(parent)
        self.archive = libzim.Archive(path)
        self.on_home = on_home

        self.profile = QWebEngineProfile.defaultProfile()
        self.handler = ZimSchemeHandler(self.archive, self)
        self.profile.installUrlSchemeHandler(SCHEME.encode(), self.handler)

        self.view = QWebEngineView(self)
        self.view.setPage(ReaderPage(self, self.profile))
        self.view.loadFinished.connect(self._on_load_finished)

        self.left_btn = GlassButton("left", self)
        self.right_btn = GlassButton("right", self)
        self.home_btn = GlassButton("home", self)
        self.left_btn.clicked.connect(self._go_back)
        self.right_btn.clicked.connect(self._go_forward)
        self.home_btn.clicked.connect(self.on_home)

        # Keys and wheel events go to the web view, so watch them there.
        self.view.installEventFilter(self)

        start = QUrl()
        start.setScheme(SCHEME)
        start.setHost("book")
        main_path = ""
        if self.archive.has_main_entry:
            main = self.archive.main_entry
            if main.is_redirect:
                main = main.get_redirect_entry()
            main_path = main.path
        start.setPath("/" + main_path)
        self.view.load(start)
        self._update_buttons()

    def shutdown(self):
        self.profile.removeUrlSchemeHandler(self.handler)

    def eventFilter(self, obj, event):
        if obj is self.view and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            alt = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            if key == Qt.Key.Key_Escape:
                self.on_home()
                return True
            if alt and key == Qt.Key.Key_Left:
                self._go_back()
                return True
            if alt and key == Qt.Key.Key_Right:
                self._go_forward()
                return True
        return super().eventFilter(obj, event)

    def _go_back(self):
        self.view.history().back()

    def _go_forward(self):
        self.view.history().forward()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.view.setGeometry(self.rect())
        m = 28
        s = GlassButton.SIZE
        y = self.height() - s - m
        self.left_btn.move(m, y)
        self.right_btn.move(self.width() - s - m, y)
        self.home_btn.move((self.width() - s) // 2, y)

    def _on_load_finished(self, _ok):
        self._update_buttons()

    def _update_buttons(self):
        history = self.view.history()
        self.left_btn.setEnabled(history.canGoBack())
        self.right_btn.setEnabled(history.canGoForward())


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ZIM Reader")
        self.viewer = None
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.selector = self._build_selector()
        self.stack.addWidget(self.selector)

    def _build_selector(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        title = QLabel("Choose a ZIM file")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 22px; font-weight: 600; padding: 16px;")

        self.dialog = QFileDialog(page)
        self.dialog.setWindowFlags(Qt.WindowType.Widget)
        self.dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        self.dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        self.dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        self.dialog.setNameFilters(["ZIM files (*.zim)", "All files (*)"])
        self.dialog.setDirectory(SETTINGS.value("lastDir", os.path.expanduser("~")))
        self.dialog.fileSelected.connect(self.open_zim)
        # Embedded dialogs hide themselves on accept/reject; keep the picker on screen.
        self.dialog.finished.connect(lambda _result: self.dialog.show())

        layout.addWidget(title)
        layout.addWidget(self.dialog, 1)
        self.dialog.show()
        return page

    def open_zim(self, path):
        if not path:
            return
        try:
            viewer = Viewer(path, self.show_selector)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open file", f"{path}\n\n{exc}")
            return
        SETTINGS.setValue("lastDir", os.path.dirname(path))
        self._discard_viewer()
        self.viewer = viewer
        self.stack.addWidget(viewer)
        self.stack.setCurrentWidget(viewer)
        viewer.setFocus()

    def show_selector(self):
        self._discard_viewer()
        self.stack.setCurrentWidget(self.selector)

    def _discard_viewer(self):
        if self.viewer is None:
            return
        self.viewer.shutdown()
        self.stack.removeWidget(self.viewer)
        self.viewer.deleteLater()
        self.viewer = None


def main():
    scheme = QWebEngineUrlScheme(SCHEME.encode())
    scheme.setFlags(
        QWebEngineUrlScheme.Flag.SecureScheme
        | QWebEngineUrlScheme.Flag.LocalScheme
        | QWebEngineUrlScheme.Flag.LocalAccessAllowed
        | QWebEngineUrlScheme.Flag.CorsEnabled
    )
    QWebEngineUrlScheme.registerScheme(scheme)

    app = QApplication(sys.argv)
    app.setApplicationName("ZIM Reader")
    app.setWindowIcon(QIcon(ICON))

    window = MainWindow()
    window.resize(1100, 760)
    window.show()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        window.open_zim(os.path.abspath(sys.argv[1]))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
