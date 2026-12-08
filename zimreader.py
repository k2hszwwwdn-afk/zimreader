#!/usr/bin/env python3
"""ZIM Reader: browses ZIM archives like a web browser, with glass controls and bookmarks."""
import json
import os
import sys
import time
from urllib.parse import unquote

import libzim
from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QDateTime,
    QEvent,
    QIODevice,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSettings,
    QSize,
    Signal,
    QTimer,
    QUrl,
    QVariantAnimation,
    Qt,
)
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPalette, QPen, QPolygonF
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
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

HERE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(HERE, "zimreader.svg")
SCHEME = "zim"
PAPER = QColor(22, 25, 37)  # Sweet dark background behind articles
SETTINGS = QSettings("zimreader", "ZIM Reader")
DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "zimreader")
BOOKMARKS_FILE = os.path.join(DATA_DIR, "bookmarks.json")
IN_FLATPAK = bool(os.environ.get("FLATPAK_ID"))
ZOOM_MIN, ZOOM_MAX, ZOOM_STEP = 0.5, 3.0, 0.1
BUTTON_SIZE = 68
BUTTON_GAP = 14
EDGE_MARGIN = 28
CONTROLS_ZONE = 160  # px from the bottom edge that reveal the controls
CONTROLS_FADE_MS = 250
CONTROLS_HIDE_DELAY_MS = 250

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
      'body a{color:#d58cff!important;}' +
      '::-webkit-scrollbar{display:none!important;}' +
      'html{scrollbar-width:none!important;}';
    (document.head || document.documentElement).appendChild(s);

    var pill = document.createElement('div');
    pill.id = 'zr-pill';
    pill.style.cssText =
      'position:fixed;top:0;right:4px;width:8px;border-radius:4px;opacity:0;pointer-events:none;' +
      'background:rgba(197,14,210,0.85);transition:opacity 0.35s ease;z-index:2147483647;';
    document.documentElement.appendChild(pill);

    function updatePill() {
      var total = document.documentElement.scrollHeight;
      var view = window.innerHeight;
      if (total <= view) {
        pill.style.display = 'none';
        return;
      }
      pill.style.display = 'block';
      var height = Math.max(40, view * view / total);
      var travel = view - height;
      var top = (window.scrollY / (total - view)) * travel;
      pill.style.height = height + 'px';
      pill.style.transform = 'translateY(' + top + 'px)';
    }

    var hideTimer = null;
    function showPill() {
      updatePill();
      pill.style.opacity = '1';
      clearTimeout(hideTimer);
      hideTimer = setTimeout(function () {
        pill.style.opacity = '0';
      }, 800);
    }
    window.addEventListener('scroll', showPill, {passive: true});
    window.addEventListener('resize', updatePill);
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


def read_bookmarks():
    try:
        with open(BOOKMARKS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def add_bookmark(entry):
    items = read_bookmarks()
    items.append(entry)
    os.makedirs(os.path.dirname(BOOKMARKS_FILE), exist_ok=True)
    with open(BOOKMARKS_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)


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
    """Round button drawn in the desktop palette, with a drawn glyph."""

    SIZE = BUTTON_SIZE

    def __init__(self, glyph, tooltip="", parent=None):
        super().__init__(parent)
        self.glyph = glyph
        self.setToolTip(tooltip)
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
        self._draw_glyph(p, r.center(), glyph_color)
        p.end()

    def _draw_glyph(self, p, c, color):
        p.setPen(QPen(color, 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        g = self.glyph
        if g in ("left", "right"):
            s = -1 if g == "left" else 1
            p.drawPolyline(QPolygonF([QPointF(c.x() - s * 6, c.y() - 12), QPointF(c.x() + s * 6, c.y()),
                                      QPointF(c.x() - s * 6, c.y() + 12)]))
        elif g in ("zoom_in", "zoom_out"):
            p.drawEllipse(QPointF(c.x() - 3, c.y() - 3), 9, 9)
            p.drawLine(QPointF(c.x() + 4, c.y() + 4), QPointF(c.x() + 12, c.y() + 12))
            p.drawLine(QPointF(c.x() - 7, c.y() - 3), QPointF(c.x() + 1, c.y() - 3))
            if g == "zoom_in":
                p.drawLine(QPointF(c.x() - 3, c.y() - 7), QPointF(c.x() - 3, c.y() + 1))
        elif g in ("fullscreen", "exit_fullscreen"):
            enter = g == "fullscreen"
            for sx in (-1, 1):
                for sy in (-1, 1):
                    if enter:
                        corner = QPointF(c.x() + sx * 12, c.y() + sy * 12)
                        a = QPointF(corner.x() - sx * 6, corner.y())
                        b = QPointF(corner.x(), corner.y() - sy * 6)
                    else:
                        corner = QPointF(c.x() + sx * 6, c.y() + sy * 6)
                        a = QPointF(corner.x() + sx * 6, corner.y())
                        b = QPointF(corner.x(), corner.y() + sy * 6)
                    p.drawPolyline(QPolygonF([a, corner, b]))
        elif g == "bookmark":
            p.drawPolygon(QPolygonF([QPointF(c.x() - 9, c.y() - 13), QPointF(c.x() + 9, c.y() - 13),
                                     QPointF(c.x() + 9, c.y() + 13), QPointF(c.x(), c.y() + 6),
                                     QPointF(c.x() - 9, c.y() + 13)]))
        else:
            p.drawPolyline(QPolygonF([QPointF(c.x() - 14, c.y() - 1), QPointF(c.x(), c.y() - 14),
                                      QPointF(c.x() + 14, c.y() - 1)]))
            p.drawPolyline(QPolygonF([QPointF(c.x() - 10, c.y() - 1), QPointF(c.x() - 10, c.y() + 13),
                                      QPointF(c.x() + 10, c.y() + 13), QPointF(c.x() + 10, c.y() - 1)]))
            p.drawPolyline(QPolygonF([QPointF(c.x() - 3, c.y() + 13), QPointF(c.x() - 3, c.y() + 6),
                                      QPointF(c.x() + 3, c.y() + 6), QPointF(c.x() + 3, c.y() + 13)]))


class Viewer(QWidget):
    """Shows one ZIM archive as a web page with browser controls, zoom, fullscreen, and bookmarks."""

    def __init__(self, path, on_home, on_fullscreen, restore=None, parent=None):
        super().__init__(parent)
        self.path = path
        self.zim_name = os.path.splitext(os.path.basename(path))[0]
        self.archive = libzim.Archive(path)
        self.on_home = on_home
        self.on_fullscreen = on_fullscreen
        self._restore = restore

        self.profile = QWebEngineProfile.defaultProfile()
        self.handler = ZimSchemeHandler(self.archive, self)
        self.profile.installUrlSchemeHandler(SCHEME.encode(), self.handler)

        self.view = QWebEngineView(self)
        self.view.setPage(ReaderPage(self, self.profile))
        self.view.loadFinished.connect(self._on_load_finished)
        self.view.installEventFilter(self)

        self.back_btn = GlassButton("left", "Back", self)
        self.forward_btn = GlassButton("right", "Forward", self)
        self.zoom_out_btn = GlassButton("zoom_out", "Zoom out", self)
        self.zoom_in_btn = GlassButton("zoom_in", "Zoom in", self)
        self.home_btn = GlassButton("home", "Files", self)
        self.fullscreen_btn = GlassButton("fullscreen", "Full screen", self)
        self.bookmark_btn = GlassButton("bookmark", "Bookmark this place", self)
        self.back_btn.clicked.connect(self._go_back)
        self.forward_btn.clicked.connect(self._go_forward)
        self.zoom_out_btn.clicked.connect(lambda: self._zoom(-ZOOM_STEP))
        self.zoom_in_btn.clicked.connect(lambda: self._zoom(ZOOM_STEP))
        self.home_btn.clicked.connect(self.on_home)
        self.fullscreen_btn.clicked.connect(self.on_fullscreen)
        self.bookmark_btn.clicked.connect(self._add_bookmark)

        # Controls stay hidden until the mouse reaches the bottom edge, then fade in and out.
        self._controls = [self.back_btn, self.forward_btn, self.zoom_out_btn, self.zoom_in_btn,
                          self.home_btn, self.fullscreen_btn, self.bookmark_btn]
        self._controls_fx = []
        for button in self._controls:
            effect = QGraphicsOpacityEffect(button)
            effect.setOpacity(0.0)
            button.setGraphicsEffect(effect)
            self._controls_fx.append(effect)
        self._controls_visible = False
        self._controls_fade = QVariantAnimation(self)
        self._controls_fade.setDuration(CONTROLS_FADE_MS)
        self._controls_fade.valueChanged.connect(self._apply_controls_opacity)
        self._controls_hide = QTimer(self)
        self._controls_hide.setSingleShot(True)
        self._controls_hide.setInterval(CONTROLS_HIDE_DELAY_MS)
        self._controls_hide.timeout.connect(lambda: self._set_controls_visible(False))
        for button in self._controls:
            button.installEventFilter(self)
        self.setMouseTracking(True)

        self.toast = QLabel("Bookmark Added", self)
        pal = self.palette()
        self.toast.setStyleSheet(
            f"background: {pal.color(QPalette.ColorRole.Base).name()};"
            f"color: {pal.color(QPalette.ColorRole.Text).name()};"
            f"border: 1px solid {pal.color(QPalette.ColorRole.Highlight).name()};"
            "border-radius: 14px; padding: 12px 22px; font-size: 16px; font-weight: 600;"
        )
        self.toast.hide()
        self._toast_effect = QGraphicsOpacityEffect(self.toast)
        self.toast.setGraphicsEffect(self._toast_effect)
        self._toast_fade = QPropertyAnimation(self._toast_effect, b"opacity", self)
        self._toast_fade.setDuration(600)
        self._toast_fade.setStartValue(1.0)
        self._toast_fade.setEndValue(0.0)
        self._toast_fade.finished.connect(self.toast.hide)
        self._toast_hold = QTimer(self)
        self._toast_hold.setSingleShot(True)
        self._toast_hold.setInterval(3000)
        self._toast_hold.timeout.connect(self._toast_fade.start)

        start = QUrl()
        start.setScheme(SCHEME)
        start.setHost("book")
        if restore:
            page = restore["page"]
        else:
            page = ""
            if self.archive.has_main_entry:
                main = self.archive.main_entry
                if main.is_redirect:
                    main = main.get_redirect_entry()
                page = main.path
        start.setPath("/" + page)
        self.view.load(start)
        self._update_buttons()

    def shutdown(self):
        self.profile.removeUrlSchemeHandler(self.handler)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind in (QEvent.Type.MouseMove, QEvent.Type.Enter) and obj is not self:
            if obj in self._controls:
                self._set_controls_visible(True)
            elif kind == QEvent.Type.MouseMove:
                y = obj.mapTo(self, event.position().toPoint()).y()
                if y >= self.height() - CONTROLS_ZONE:
                    self._set_controls_visible(True)
                else:
                    self._controls_hide.start()
            return False
        if obj is self.view and kind == QEvent.Type.KeyPress:
            key = event.key()
            alt = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            if key == Qt.Key.Key_Escape:
                if self.window().isFullScreen():
                    self.window().showNormal()
                else:
                    self.on_home()
                return True
            if alt and key == Qt.Key.Key_Left:
                self._go_back()
                return True
            if alt and key == Qt.Key.Key_Right:
                self._go_forward()
                return True
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.view.setGeometry(self.rect())
        w, h = self.width(), self.height()
        y = h - BUTTON_SIZE - EDGE_MARGIN
        self.back_btn.move(EDGE_MARGIN, y)
        self.forward_btn.move(w - BUTTON_SIZE - EDGE_MARGIN, y)
        cluster = [self.zoom_out_btn, self.zoom_in_btn, self.home_btn, self.fullscreen_btn, self.bookmark_btn]
        total = len(cluster) * BUTTON_SIZE + (len(cluster) - 1) * BUTTON_GAP
        x = (w - total) // 2
        for button in cluster:
            button.move(x, y)
            x += BUTTON_SIZE + BUTTON_GAP
        self.fullscreen_btn.glyph = "exit_fullscreen" if self.window().isFullScreen() else "fullscreen"
        self.fullscreen_btn.update()
        self.toast.adjustSize()
        self.toast.move((w - self.toast.width()) // 2, EDGE_MARGIN)

    def leaveEvent(self, event):
        self._controls_hide.start()
        super().leaveEvent(event)

    def _set_controls_visible(self, visible):
        if visible:
            self._controls_hide.stop()
        if visible == self._controls_visible:
            return
        self._controls_visible = visible
        self._controls_fade.stop()
        self._controls_fade.setStartValue(self._controls_fx[0].opacity())
        self._controls_fade.setEndValue(1.0 if visible else 0.0)
        self._controls_fade.start()

    def _apply_controls_opacity(self, value):
        for effect in self._controls_fx:
            effect.setOpacity(float(value))

    def _watch_mouse(self):
        self.view.setMouseTracking(True)
        for widget in self.view.findChildren(QWidget):
            if widget.property("zr_watched"):
                continue
            widget.setProperty("zr_watched", True)
            widget.setMouseTracking(True)
            widget.installEventFilter(self)

    def _on_load_finished(self, ok):
        if not ok:
            return
        self._watch_mouse()
        self._update_buttons()
        if self._restore:
            self.view.setZoomFactor(self._restore.get("zoom", 1.0))
            self.view.page().runJavaScript(
                f"window.scrollTo({{top: {int(self._restore.get('scroll', 0))}, behavior: 'instant'}});")
            self._restore = None

    def _update_buttons(self):
        history = self.view.history()
        self.back_btn.setEnabled(history.canGoBack())
        self.forward_btn.setEnabled(history.canGoForward())

    def _go_back(self):
        self.view.history().back()

    def _go_forward(self):
        self.view.history().forward()

    def _zoom(self, delta):
        zoom = min(max(self.view.zoomFactor() + delta, ZOOM_MIN), ZOOM_MAX)
        self.view.setZoomFactor(round(zoom, 2))

    def _add_bookmark(self):
        self.view.page().runJavaScript("JSON.stringify({y: window.scrollY})", self._save_bookmark)

    def _save_bookmark(self, result):
        try:
            scroll = json.loads(result)["y"]
        except (TypeError, ValueError, KeyError):
            scroll = 0
        url = self.view.url()
        add_bookmark({
            "zim": self.path,
            "zim_name": self.zim_name,
            "page": url.path().lstrip("/"),
            "title": self.view.title() or url.path().lstrip("/"),
            "scroll": scroll,
            "zoom": self.view.zoomFactor(),
            "created": time.time(),
        })
        self._show_toast()

    def _show_toast(self):
        self._toast_fade.stop()
        self._toast_hold.stop()
        self._toast_effect.setOpacity(1.0)
        self.toast.adjustSize()
        self.toast.move((self.width() - self.toast.width()) // 2, EDGE_MARGIN)
        self.toast.show()
        self.toast.raise_()
        self._toast_hold.start()


class BookmarkCard(QFrame):
    """One bookmark shown as a card; clicking it reopens the saved place."""

    clicked = Signal(object)

    def __init__(self, bookmark, parent=None):
        super().__init__(parent)
        self.bookmark = bookmark
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setObjectName("bookmarkCard")
        pal = self.palette()
        self.setStyleSheet(
            "#bookmarkCard {"
            f"background: {pal.color(QPalette.ColorRole.Base).name()};"
            f"border: 1px solid {pal.color(QPalette.ColorRole.AlternateBase).name()};"
            "border-radius: 12px; }"
            "#bookmarkCard:hover {"
            f"border: 1px solid {pal.color(QPalette.ColorRole.Highlight).name()}; }}"
        )
        when = QDateTime.fromSecsSinceEpoch(int(bookmark.get("created", 0))).toString("yyyy-MM-dd HH:mm")
        name = QLabel(bookmark["zim_name"])
        name.setStyleSheet("font-size: 16px; font-weight: 600; border: none;")
        page = QLabel(bookmark["title"])
        page.setStyleSheet(f"color: {pal.color(QPalette.ColorRole.Link).name()}; border: none;")
        date = QLabel(when)
        date.setStyleSheet(f"color: {pal.color(QPalette.ColorRole.Text).name()}; font-size: 12px; border: none;")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)
        layout.addWidget(name)
        layout.addWidget(page)
        layout.addWidget(date)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.bookmark)
        super().mouseReleaseEvent(event)


class BookmarksPage(QWidget):
    """Lists saved bookmarks as cards, newest first; clicking one reopens it at the saved place."""

    def __init__(self, on_open, on_back, parent=None):
        super().__init__(parent)
        self.on_open = on_open
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        back = QPushButton("← Back")
        back.clicked.connect(on_back)
        title = QLabel("Bookmarks")
        title.setStyleSheet("font-size: 22px; font-weight: 600;")
        header.addWidget(back)
        header.addStretch(1)
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)
        self.empty = QLabel("No bookmarks yet. Use the bookmark button while reading.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.list = QListWidget()
        self.list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setSpacing(10)
        layout.addWidget(self.empty)
        layout.addWidget(self.list, 1)

    def refresh(self):
        self.list.clear()
        bookmarks = sorted(read_bookmarks(), key=lambda b: b.get("created", 0), reverse=True)
        for bookmark in bookmarks:
            item = QListWidgetItem()
            item.setSizeHint(QSize(0, 92))
            self.list.addItem(item)
            card = BookmarkCard(bookmark)
            card.clicked.connect(self.on_open)
            self.list.setItemWidget(item, card)
        self.empty.setVisible(not bookmarks)
        self.list.setVisible(bool(bookmarks))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ZIM Reader")
        self.viewer = None
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self.selector = self._build_selector()
        self.bookmarks_page = BookmarksPage(self.open_bookmark, self.show_selector)
        self.stack.addWidget(self.selector)
        self.stack.addWidget(self.bookmarks_page)

    def _build_selector(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        title = QLabel("Choose a ZIM file")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 22px; font-weight: 600; padding: 16px;")
        bookmarks_btn = QPushButton("Bookmarks")
        bookmarks_btn.clicked.connect(self.show_bookmarks)

        layout.addWidget(title)
        layout.addWidget(bookmarks_btn, 0, Qt.AlignmentFlag.AlignHCenter)
        if IN_FLATPAK:
            # The sandbox only grants access to files chosen through the system file dialog.
            choose_btn = QPushButton("Choose a ZIM file…")
            choose_btn.clicked.connect(self.choose_file)
            layout.addWidget(choose_btn, 0, Qt.AlignmentFlag.AlignHCenter)
            layout.addStretch(1)
            self.dialog = None
            return page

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

        layout.addWidget(self.dialog, 1)
        self.dialog.show()
        return page

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a ZIM file", SETTINGS.value("lastDir", os.path.expanduser("~")),
            "ZIM files (*.zim);;All files (*)")
        if path:
            self.open_zim(path)

    def show_bookmarks(self):
        self.bookmarks_page.refresh()
        self.stack.setCurrentWidget(self.bookmarks_page)

    def open_bookmark(self, bookmark):
        if not os.path.isfile(bookmark["zim"]):
            QMessageBox.warning(self, "File not found", f"This bookmark's file is missing:\n{bookmark['zim']}")
            return
        self.open_zim(bookmark["zim"], restore=bookmark)

    def open_zim(self, path, restore=None):
        if not path:
            return
        try:
            viewer = Viewer(path, self.show_selector, self.toggle_fullscreen, restore)
        except Exception as exc:
            QMessageBox.warning(self, "Could not open file", f"{path}\n\n{exc}")
            return
        SETTINGS.setValue("lastDir", os.path.dirname(path))
        SETTINGS.setValue("lastFile", path)
        self._discard_viewer()
        self.viewer = viewer
        self.stack.addWidget(viewer)
        self.stack.setCurrentWidget(viewer)
        viewer.setFocus()

    def show_selector(self):
        if self.isFullScreen():
            self.showNormal()
        self._discard_viewer()
        self.stack.setCurrentWidget(self.selector)

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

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
    app.setWindowIcon(QIcon(ICON) if os.path.exists(ICON) else QIcon.fromTheme("io.github.k2hszwwwdn.ZimReader"))

    window = MainWindow()
    window.resize(1100, 760)
    window.show()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        window.open_zim(os.path.abspath(sys.argv[1]))
    else:
        last_file = SETTINGS.value("lastFile", "")
        if last_file and os.path.isfile(last_file):
            window.open_zim(last_file)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
