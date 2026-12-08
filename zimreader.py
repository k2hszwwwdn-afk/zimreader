#!/usr/bin/env python3
"""ZIM Reader: shows ZIM archives as paged books with glass controls."""
import json
import os
import sys
from urllib.parse import unquote

import libzim
from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, QPointF, QRectF, QSettings, QTimer, QUrl, Qt
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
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
MARGIN = 72  # page side margin in px
LENS_SAMPLE = 0.7  # fraction of the button's width sampled behind it; smaller = more magnification
SETTINGS = QSettings("zimreader", "ZIM Reader")

# Turns the article into one tall multi-column layout. Each column is one
# page exactly as wide as the window, so scrolling by innerWidth turns a page.
LAYOUT_JS = """
(function (target) {
  if (!document.getElementById('zb-style')) {
    var s = document.createElement('style');
    s.id = 'zb-style';
    s.textContent =
      'html,body{height:100%!important;margin:0!important;overflow:hidden!important;background:#161925!important;}' +
      '#zb{position:absolute;left:0;top:0;width:100vw;height:100vh;box-sizing:border-box;' +
      'padding:56px 72px 56px 72px;column-width:calc(100vw - 144px);column-gap:144px;column-fill:auto;' +
      'font-family:Georgia,"Noto Serif",serif;font-size:19px;line-height:1.6;color:#d9dde8;}' +
      '#zb img{max-width:100%!important;height:auto!important;}' +
      '#zb,#zb *{background-color:transparent!important;background-image:none!important;box-shadow:none!important;max-width:none!important;color:inherit!important;}' +
      '#zb{color:#d9dde8!important;}' +
      '#zb img{max-width:100%!important;height:auto!important;}' +
      '#zb a{color:#d58cff!important;}' +
      'html{scroll-behavior:auto!important;}';
    document.head.appendChild(s);
  }
  var w = document.getElementById('zb');
  if (!w) {
    w = document.createElement('div');
    w.id = 'zb';
    while (document.body.firstChild) w.appendChild(document.body.firstChild);
    document.body.appendChild(w);
  }
  var pages = Math.max(1, Math.ceil(w.scrollWidth / window.innerWidth));
  var page = Math.min(Math.max(0, target), pages - 1);
  window.scrollTo({left: page * window.innerWidth, top: 0, behavior: 'instant'});
  return pages + ',' + page;
})(__TARGET__);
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
        self.viewer = viewer
        self.setBackgroundColor(PAPER)

    def acceptNavigationRequest(self, url, nav_type, is_main_frame):
        if url.scheme() == SCHEME:
            return self.viewer.on_navigate(url, nav_type, is_main_frame)
        if url.scheme() in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
        return False


class GlassButton(QAbstractButton):
    """Round liquid-glass button with a drawn glyph: left, right, or home."""

    SIZE = 68

    def __init__(self, glyph, parent=None):
        super().__init__(parent)
        self.glyph = glyph
        self.backdrop = None  # snapshot of the page behind the button
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if not self.isEnabled():
            p.setOpacity(0.35)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        lens = QPainterPath()
        lens.addEllipse(r)
        p.setClipPath(lens)

        if self.backdrop is not None:
            # Sample a smaller region around the button and stretch it back out: a magnifying lens.
            dpr = self.backdrop.devicePixelRatio()
            center = self.geometry().center()
            side = r.width() * LENS_SAMPLE
            src = QRectF(center.x() - side / 2, center.y() - side / 2, side, side)
            src = QRectF(src.x() * dpr, src.y() * dpr, src.width() * dpr, src.height() * dpr)
            p.drawPixmap(r, self.backdrop, src)

        tint = 45 if self.underMouse() else 20
        if self.isDown():
            tint = 10
        p.fillPath(lens, QColor(255, 255, 255, tint))

        # Bright bulged rim, like the edge of a glass lens.
        rim = QRadialGradient(r.center(), r.width() / 2)
        rim.setColorAt(0.0, QColor(255, 255, 255, 0))
        rim.setColorAt(0.78, QColor(255, 255, 255, 0))
        rim.setColorAt(1.0, QColor(255, 255, 255, 120))
        p.fillPath(lens, rim)

        gloss = QLinearGradient(r.topLeft(), r.center())
        gloss.setColorAt(0.0, QColor(255, 255, 255, 110))
        gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillPath(lens, gloss)

        p.setClipping(False)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 190), 1.5))
        p.drawEllipse(r)

        c = r.center()
        self._draw_glyph(p, QPointF(c.x() + 1, c.y() + 1), QColor(0, 0, 0, 110))
        self._draw_glyph(p, c, QColor(245, 248, 255))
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
    """Displays one ZIM archive as paged book pages with glass controls."""

    def __init__(self, path, on_home, parent=None):
        super().__init__(parent)
        self.archive = libzim.Archive(path)
        self.on_home = on_home
        self.page_index = 0
        self.page_count = 1
        self.history = []
        self._pending_page = None
        self._loaded = False

        self.profile = QWebEngineProfile.defaultProfile()
        self.handler = ZimSchemeHandler(self.archive, self)
        self.profile.installUrlSchemeHandler(SCHEME.encode(), self.handler)

        self.view = QWebEngineView(self)
        self.web_page = ReaderPage(self, self.profile)
        self.view.setPage(self.web_page)
        self.view.loadFinished.connect(self._on_load_finished)

        self.left_btn = GlassButton("left", self)
        self.right_btn = GlassButton("right", self)
        self.home_btn = GlassButton("home", self)
        self.left_btn.clicked.connect(self.turn_back)
        self.right_btn.clicked.connect(self.turn_forward)
        self.home_btn.clicked.connect(self.on_home)

        # Key and wheel events go to the web view, so intercept them there.
        self.view.installEventFilter(self)
        self._wheel_cooldown = QTimer(self)
        self._wheel_cooldown.setSingleShot(True)
        self._wheel_cooldown.setInterval(350)
        self._backdrop_timer = QTimer(self)
        self._backdrop_timer.setSingleShot(True)
        self._backdrop_timer.setInterval(150)
        self._backdrop_timer.timeout.connect(self._refresh_backdrop)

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
            if key == Qt.Key.Key_Left:
                self.turn_back()
                return True
            if key == Qt.Key.Key_Right:
                self.turn_forward()
                return True
            if key == Qt.Key.Key_Escape:
                self.on_home()
                return True
        if obj is self.view and event.type() == QEvent.Type.Wheel:
            delta = event.angleDelta()
            step = delta.y() or delta.x()
            if step and not self._wheel_cooldown.isActive():
                if step < 0:
                    self.turn_forward()
                else:
                    self.turn_back()
                self._wheel_cooldown.start()
            return True
        return super().eventFilter(obj, event)

    def _schedule_backdrop(self):
        self._backdrop_timer.start()

    def _refresh_backdrop(self):
        snapshot = self.view.grab()
        for btn in (self.left_btn, self.right_btn, self.home_btn):
            btn.backdrop = snapshot
            btn.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.view.setGeometry(self.rect())
        m = 28
        s = GlassButton.SIZE
        y = self.height() - s - m
        self.left_btn.move(m, y)
        self.right_btn.move(self.width() - s - m, y)
        self.home_btn.move((self.width() - s) // 2, y)
        if self._loaded:
            self._run_layout()

    def on_navigate(self, url, nav_type, is_main_frame):
        """Called for every zim:// navigation; returns whether WebEngine should load it."""
        if nav_type != QWebEnginePage.NavigationType.NavigationTypeLinkClicked or not is_main_frame:
            return True
        current = self.view.url()
        without_frag = QUrl.UrlFormattingOption.RemoveFragment
        if url.fragment() and url.adjusted(without_frag) == current.adjusted(without_frag):
            self._jump_to_anchor(url.fragment())
            return False
        self.history.append((current, self.page_index))
        self._loaded = False
        return True

    def _on_load_finished(self, ok):
        if not ok:
            return
        self._loaded = True
        self.page_index = self._pending_page if self._pending_page is not None else 0
        self._pending_page = None
        self._run_layout()

    def _run_layout(self):
        js = LAYOUT_JS.replace("__TARGET__", str(self.page_index))
        self.view.page().runJavaScript(js, self._on_layout)

    def _on_layout(self, result):
        pages, index = (int(v) for v in str(result).split(","))
        self.page_count = max(1, pages)
        self.page_index = index
        self._update_buttons()
        self._schedule_backdrop()

    def _scroll_to_page(self):
        self.view.page().runJavaScript(
            f"window.scrollTo({{left: {self.page_index} * window.innerWidth, top: 0, behavior: 'instant'}});")
        self._schedule_backdrop()

    def _go_to_page(self, index):
        self.page_index = min(max(index, 0), self.page_count - 1)
        self._scroll_to_page()
        self._update_buttons()

    def _jump_to_anchor(self, fragment):
        js = (
            "(function(){var id=" + json.dumps(fragment) + ";"
            "var el=document.getElementById(id)||document.getElementsByName(id)[0];"
            "if(!el)return -1;"
            "var r=el.getBoundingClientRect();"
            "return Math.floor((r.left+window.scrollX)/window.innerWidth);})();"
        )
        self.view.page().runJavaScript(js, lambda p: self._go_to_page(p) if p is not None and p >= 0 else None)

    def turn_forward(self):
        if self.page_index < self.page_count - 1:
            self._go_to_page(self.page_index + 1)

    def turn_back(self):
        if self.page_index > 0:
            self._go_to_page(self.page_index - 1)
        elif self.history:
            url, index = self.history.pop()
            self._pending_page = index
            self._loaded = False
            self.view.load(url)

    def _update_buttons(self):
        self.left_btn.setEnabled(self.page_index > 0 or bool(self.history))
        self.right_btn.setEnabled(self.page_index < self.page_count - 1)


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


def dark_palette():
    palette = QPalette()
    colors = {
        QPalette.ColorRole.Window: (22, 25, 37),
        QPalette.ColorRole.WindowText: (220, 224, 235),
        QPalette.ColorRole.Base: (30, 34, 51),
        QPalette.ColorRole.AlternateBase: (47, 52, 63),
        QPalette.ColorRole.Text: (220, 224, 235),
        QPalette.ColorRole.Button: (47, 52, 63),
        QPalette.ColorRole.ButtonText: (220, 224, 235),
        QPalette.ColorRole.Highlight: (197, 14, 210),
        QPalette.ColorRole.HighlightedText: (255, 255, 255),
        QPalette.ColorRole.Link: (213, 140, 255),
        QPalette.ColorRole.ToolTipBase: (30, 34, 51),
        QPalette.ColorRole.ToolTipText: (220, 224, 235),
    }
    for role, rgb in colors.items():
        palette.setColor(role, QColor(*rgb))
    return palette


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
    app.setStyle("Fusion")
    app.setPalette(dark_palette())
    app.setWindowIcon(QIcon(ICON))

    window = MainWindow()
    window.resize(1100, 760)
    window.show()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        window.open_zim(os.path.abspath(sys.argv[1]))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
