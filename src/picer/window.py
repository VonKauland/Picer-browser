"""An image browser with folder navigation and zoom controls."""

from collections import deque
from pathlib import Path

from PySide6.QtCore import QByteArray, QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QIcon,
    QImage,
    QKeySequence,
    QPixmap,
    QTransform,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QLabel,
    QMainWindow,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from picer.animation import AnimationPlayer
from picer.cache import ThumbnailCache
from picer.chrome import STYLE, TitleBar
from picer.components import ComponentUI
from picer.drops import ImageDropTarget
from picer.focus_points import FocusPoints
from picer.folder_navigation import FolderNavigation
from picer.formats import enabled_formats
from picer.fullscreen import FullscreenChrome
from picer.host_style import HostStyleFilter, mark_host, scope_style
from picer.i18n import load_language, tr
from picer.imaging import read_image
from picer.input_bindings import InputBindings, mouse_value
from picer.loading import ImageLoader
from picer.messages import MessageBox as QMessageBox
from picer.navigation import NavigationKeys
from picer.notifications import NotificationBubble
from picer.panel_scrollbars import PanelScrollbars
from picer.panels import PANEL_BOTTOM_GAP, PANEL_SIDE_GAP, GlassBackdrop, PanelHovers
from picer.paths import AppPaths
from picer.plugins.dialog import PluginDialog
from picer.plugins.manager import PluginManager
from picer.plugins.skins import COLORS
from picer.preferences import DEFAULTS, read_preferences
from picer.spread import DoublePage
from picer.thumbnails import ThumbnailService
from picer.window_frame import WindowFrame
from picer.windows_integration import reveal_file


class ImageView(QGraphicsView):
    """Display an image with drag-to-pan and bounded zoom."""

    def __init__(self) -> None:
        super().__init__()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.image_item = QGraphicsPixmapItem()
        self.scene.addItem(self.image_item)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setBackgroundBrush(QColor(COLORS["background"]))
        self.fit_mode = True
        self.native_width = 0
        self.zoom_step = 25
        self.double_click = "toggle"

    def fit_image(self) -> None:
        self.fit_mode = True
        if not self.image_item.pixmap().isNull():
            self.fitInView(self.scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def zoom(self, factor: float) -> None:
        if self.image_item.pixmap().isNull():
            return
        if 0.01 <= self.transform().m11() * factor <= 32:
            self.fit_mode = False
            self.scale(factor, factor)

    def actual_size(self) -> None:
        self.fit_mode = False
        self.resetTransform()

    def contextMenuEvent(self, event):
        host = self.window()
        if not isinstance(host, MainWindow):
            return super().contextMenuEvent(event)
        if (
            event.reason() == event.Reason.Mouse
            and ("mouse", mouse_value(event, "Right")) in host.inputs.mapping
        ):
            event.accept()
            return
        menu = host.image_context_menu()
        try:
            menu.exec(event.globalPos())
        finally:
            menu.deleteLater()
        event.accept()

    def wheelEvent(self, event) -> None:
        factor = 1 + self.zoom_step / 100
        self.zoom(factor if event.angleDelta().y() > 0 else 1 / factor)
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.double_click == "fit" or (self.double_click == "toggle" and not self.fit_mode):
                self.fit_image()
            else:
                self.actual_size()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.fit_mode:
            self.fit_image()
        if hasattr(self, "empty_label"):
            self.empty_label.setGeometry(self.rect())


class MainWindow(QMainWindow):
    """Browse supported images in the selected file's directory."""

    def createPopupMenu(self):
        # QMainWindow's native dock menu would duplicate fixed/auto-hide controls.
        return None

    def __init__(
        self,
        *,
        plugin_root: Path | None = None,
        load_external: bool = True,
        load_examples: bool = True,
        defer_plugins: bool = False,
    ) -> None:
        super().__init__()
        self.paths_layout = AppPaths.resolve(plugin_root)
        load_language(self.paths_layout.config)
        self.thumbnail_cache = ThumbnailCache(self.paths_layout.cache)
        self.thumbnails = ThumbnailService(self.thumbnail_cache, self)
        self.current_thumbnail = QImage()
        self.setWindowIcon(QIcon(str(self.paths_layout.icon)))
        self.setWindowTitle(tr("揽映"))
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setMinimumSize(800, 420)
        self.resize(1200, 800)
        self._base_skin_colors = dict(COLORS)
        self.skin_colors = dict(COLORS)
        self.app_preferences = dict(DEFAULTS)
        self.settings_dialog = None
        self._pending_plugin_notifications = {}
        self._plugin_notice_generation = 0
        self._skin_style = STYLE
        self.shortcut_actions, self.default_shortcuts = {}, {}
        self.chrome_style = "standard"
        self._skin_filter = HostStyleFilter(self)
        QApplication.instance().installEventFilter(self._skin_filter)
        self.setStyleSheet(scope_style(STYLE))
        self.setAcceptDrops(True)
        self.setContentsMargins(PANEL_SIDE_GAP, 0, PANEL_SIDE_GAP, PANEL_BOTTOM_GAP)
        self.paths: list[Path] = []
        self.path_positions = {}
        self.path_source = None
        self.image_path_snapshot = ()
        self.current_path: Path | None = None
        self.source_size = (0, 0)
        self.image_rotation = 0
        self.image_edited = False
        self.navigation_request = None
        self.navigation_feedback = 0
        self.last_error = ""
        self.view = ImageView()
        self.focus_points = FocusPoints(self)
        self.title_bar = TitleBar(self)
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(6, 0, 6, 0)
        layout.setSpacing(0)
        self.chrome_slot = QWidget(self)
        self.chrome_slot.setFixedHeight(48)
        self.title_bar.setParent(self.chrome_slot)
        self.setMenuWidget(self.chrome_slot)
        self.fullscreen_chrome = FullscreenChrome(self)
        layout.addWidget(self.view, 1)
        self.setCentralWidget(container)
        self.empty_label = QLabel(tr("打开图片，开始浏览\nCtrl+O  ·  或将图片拖入窗口"), self.view)
        self.view.empty_label = self.empty_label
        self.empty_label.setObjectName("empty")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.supported_suffixes = enabled_formats(self.app_preferences)
        self.animation = AnimationPlayer(self)
        self.loader = ImageLoader(self)
        self.image_drops = ImageDropTarget(self, self.view.viewport())
        self.folder_navigation = FolderNavigation(self)
        self.touch_owners = set()
        self.double_page = DoublePage(self)
        self.animation.pixels.connect(self.animation_frame)
        self.animation.changed.connect(self.animation_changed)
        self.animation.failed.connect(lambda error: setattr(self, "last_error", error))
        file_menu = self.title_bar.menu.addMenu(tr("文件"))
        edit_menu = self.title_bar.menu.addMenu(tr("编辑"))
        view_menu = self.title_bar.menu.addMenu(tr("视图"))
        plugin_menu = self.title_bar.menu.addMenu(tr("插件"))
        self.options_menu = self.title_bar.menu.addMenu(tr("选项"))
        help_menu = self.title_bar.menu.addMenu(tr("帮助"))
        self.main_menus = (
            file_menu,
            edit_menu,
            view_menu,
            plugin_menu,
            self.options_menu,
            help_menu,
        )
        run_menu = plugin_menu.addMenu(tr("调用功能"))
        self.plugin_menus = {"编辑": edit_menu, "视图": view_menu, "插件": run_menu}
        self.open_action = self.add_action(file_menu, "打开图片…", "Ctrl+O", self.choose_image)
        self.add_action(file_menu, "打开文件夹…", "Ctrl+Shift+O", self.choose_folder)
        file_menu.addSeparator()
        self.add_action(file_menu, "退出", "Alt+F4", self.close)
        self.copy_action = self.add_action(
            edit_menu, "复制文件路径", "Ctrl+Shift+C", self.copy_path
        )
        self.copy_image_action = self.add_action(
            edit_menu, "复制当前图片", "Ctrl+C", self.copy_image
        )
        self.settings_action = self.add_action(
            self.options_menu, "设置…", "Ctrl+,", self.show_settings
        )
        self.settings_action.setText(tr("系统设置…"))
        self.options_menu.addSeparator()
        self.options_menu.addAction(tr("导出设置…"), self.export_settings)
        self.options_menu.addAction(tr("导入设置…"), self.import_settings)
        self.previous_action = self.add_action(
            view_menu, "上一张", "Left", lambda: self.navigate(-1)
        )
        self.next_action = self.add_action(view_menu, "下一张", "Right", lambda: self.navigate(1))
        self.first_action = self.add_action(
            view_menu, "跳转至首图", "", lambda: self.jump_edge(False)
        )
        self.last_action = self.add_action(
            view_menu, "跳转至尾图", "", lambda: self.jump_edge(True)
        )
        self.previous_folder_action = self.add_action(
            view_menu, "上一个图片文件夹", "", lambda: self.folder_navigation.navigate(-1)
        )
        self.next_folder_action = self.add_action(
            view_menu, "下一个图片文件夹", "", lambda: self.folder_navigation.navigate(1)
        )
        self.panel_action_names = {}
        for label, shortcut, operation in (
            ("打开父级文件夹", "Backspace", "browser.parent"),
            ("打开选中文件夹", "Return", "browser.selected"),
            ("将当前文件夹加入快速访问", "Ctrl+F", "browser.favorite"),
            ("播放幻灯片", "", "slideshow.play"),
            ("停止幻灯片", "", "slideshow.stop"),
        ):
            self.add_action(
                view_menu,
                label,
                shortcut,
                lambda checked=False, operation=operation: self.plugins.call_panel_operation(
                    operation
                ),
            )
            self.panel_action_names[label] = operation
        self.add_action(view_menu, "切换浏览方向", "", self.toggle_reading_direction)
        view_menu.addSeparator()
        self.zoom_in_action = self.add_action(
            view_menu, "放大", "Ctrl+=", lambda: self.view.zoom(1.25)
        )
        self.zoom_out_action = self.add_action(
            view_menu, "缩小", "Ctrl+-", lambda: self.view.zoom(0.8)
        )
        self.fit_action = self.add_action(view_menu, "适应窗口", "Ctrl+0", self.view.fit_image)
        self.actual_action = self.add_action(view_menu, "原始大小", "Ctrl+1", self.view.actual_size)
        view_menu.addSeparator()
        self.fullscreen_action = self.add_action(view_menu, "全屏", "F11", self.toggle_fullscreen)
        self.fullscreen_action.setText(tr("切换全屏"))
        self.add_action(view_menu, "启用全屏", "", self.enter_fullscreen)
        self.add_action(view_menu, "退出全屏", "", self.exit_fullscreen).setText(tr("取消全屏"))
        self.add_action(view_menu, "切换图片缩放", "", self.toggle_image_scale)
        self.add_action(help_menu, "关于揽映", "", self.show_about)
        self.add_action(plugin_menu, "插件管理…", "Ctrl+Shift+P", self.show_plugins)
        plugin_menu.addSeparator()
        self.add_action(help_menu, "打开应用数据目录", "", self.open_data_directory)
        self.add_action(help_menu, "清理图片缓存", "", self.clear_thumbnail_cache)
        self.image_revision = 0
        mark_host(self)
        self.glass = GlassBackdrop(self)
        self.panel_hovers = PanelHovers(self)
        self.panel_scrollbars = PanelScrollbars(self)
        self.plugins = PluginManager(
            self,
            self.paths_layout.root,
            load_external=load_external,
            load_examples=load_examples,
            defer_load=defer_plugins,
        )
        self.plugins.changed.connect(self.panel_hovers.layout_strips)
        self.components = ComponentUI(self, plugin_menu)
        self.inputs = InputBindings(self)
        self.plugins.changed.connect(self.inputs.reload)
        self.plugins.changed.connect(self.update_actions)
        self.apply_preferences()
        self.navigation_keys = NavigationKeys(self)
        self.notifications = NotificationBubble(self)
        QApplication.instance().focusChanged.connect(self.plugin_feedback_focus_changed)
        self._plugin_focus_connected = True
        self.update_actions()
        self.title_bar.arrange()
        self.window_frame = WindowFrame(self)
        from picer.updates import UpdateChecker

        self.updates = UpdateChecker(self)
        help_menu.addAction(tr("检测新版本"), lambda: self.updates.check(manual=True))

    def showEvent(self, event):
        super().showEvent(event)
        frame = getattr(self, "window_frame", None)
        if frame and frame.user32:
            # Establish native client coordinates before the first pointer input.
            frame.sync()
        self.panel_hovers.layout_strips()

    def add_action(self, menu, text, shortcut, callback) -> QAction:
        action = QAction(tr(text), self)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        action.triggered.connect(callback)
        menu.addAction(action)
        self.addAction(action)
        self.shortcut_actions[text] = action
        self.default_shortcuts[text] = shortcut
        return action

    def apply_skin(self, style: str | None, colors: dict[str, str], *, chrome="standard") -> None:
        self._base_skin_colors = dict(colors)
        self.skin_colors = dict(colors)
        self.chrome_style = chrome
        self._skin_style = STYLE if style is None else style
        self.apply_host_style()
        self.title_bar.set_chrome(chrome)
        self.view.setBackgroundBrush(QColor(colors["background"]))
        if hasattr(self, "components"):
            self.components.refresh_slots()

    def apply_host_style(self):
        from picer.theme import accent_style

        self.skin_colors = dict(self._base_skin_colors)
        custom = self.app_preferences["accent_color"]
        if custom:
            self.skin_colors["accent"] = custom
        style = accent_style(self._skin_style, self._base_skin_colors["accent"], custom)
        if self.app_preferences["density"] == "compact":
            style += "\nQWidget { font-size: 12px; } QMenu::item { padding: 6px 24px 6px 12px; }"
        self.setStyleSheet(scope_style(style))
        for button in self.title_bar.control_buttons.values():
            button.update()

    def apply_preferences(self):
        self.app_preferences = read_preferences(self.plugins)
        if hasattr(self, "updates"):
            self.updates.configure()
        suffixes = enabled_formats(self.app_preferences)
        if suffixes != self.supported_suffixes:
            self.supported_suffixes = suffixes
            self.folder_navigation.cancel()
            self.loader.formats_changed()
        self.view.zoom_step = self.app_preferences["zoom_step"]
        self.view.double_click = self.app_preferences["double_click"]
        budget = self.app_preferences["cache_mb"] * 1048576
        if getattr(self, "_applied_cache_budget", None) != budget:
            self.thumbnail_cache.byte_limit = budget
            self.thumbnails.trim()
            self._applied_cache_budget = budget
        self.apply_host_style()
        self.restore_shortcuts(self.plugins.preferences["ui"].get("shortcuts", {}))
        if hasattr(self, "inputs"):
            self.inputs.reload()
        for surface in tuple(self.glass.surfaces):
            surface.update()
        self.title_bar.arrange()
        if hasattr(self, "navigation_keys") and self.navigation_keys.timer.isActive():
            self.navigation_keys.timer.setInterval(self.app_preferences["key_repeat_ms"])
        self.plugins.emit_appearance()
        self.panel_scrollbars.refresh()
        self.double_page.refresh()
        self.panel_hovers.update_progress_ring()
        self.focus_points.refresh()
        self.update()

    def restore_shortcuts(self, shortcuts, bindings=None):
        if isinstance(shortcuts, dict):
            used = set()
            for name, action in self.shortcut_actions.items():
                value = shortcuts.get(name, self.default_shortcuts[name])
                if isinstance(value, str) and len(value) <= 128:
                    sequence = QKeySequence(value)
                    normalized = sequence.toString(QKeySequence.SequenceFormat.PortableText)
                    if normalized and normalized in used:
                        sequence = QKeySequence()
                    entries = bindings.get(name) if isinstance(bindings, dict) else None
                    if isinstance(entries, list):
                        from picer.input_bindings import normalize

                        values = [
                            normalize("keyboard", b.get("value"))
                            for b in entries[:32]
                            if isinstance(b, dict) and b.get("device") == "keyboard"
                        ]
                        action.setShortcuts([QKeySequence(v) for v in values if v])
                    else:
                        action.setShortcut(sequence)
                    if normalized:
                        used.add(normalized)
        shortcut = self.open_action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        self.empty_label.setText(
            tr("打开图片，开始浏览\n")
            + (shortcut + "  ·  " if shortcut else "")
            + tr("或将图片拖入窗口")
        )

    def restore_startup(self, *, restore_image=True, restore_geometry=True, asynchronous=False):
        ui = self.plugins.preferences["ui"]
        geometry = ui.get("window_geometry")
        if (
            restore_geometry
            and self.app_preferences["remember_window"]
            and isinstance(geometry, str)
            and len(geometry) <= 16384
        ):
            self.restoreGeometry(QByteArray.fromHex(geometry.encode()))
        last = ui.get("last_image")
        if restore_image and self.app_preferences["start"] == "last" and isinstance(last, str):
            path = Path(last)
            if path.is_file():
                self.open_image(path, asynchronous=asynchronous)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        settings = getattr(self, "settings_dialog", None)
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and not (settings is not None and settings.isVisible())
        ):
            self.schedule_plugin_feedback()
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "plugins"):
            self.title_bar.sync_window_state()
            self.fullscreen_chrome.sync()
            self.plugins.fullscreen_changed(self.isFullScreen())

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, tr("打开文件夹"))
        if not folder:
            return
        self.loader.open_folder(Path(folder).resolve())

    def image_context_menu(self):
        menu = QMenu(self)
        menu.addAction(self.copy_image_action)
        menu.addAction(self.copy_action)
        reveal = menu.addAction(tr("在 Windows 资源管理器中显示"))
        reveal.setEnabled(self.current_path is not None)
        reveal.triggered.connect(self.reveal_current_image)
        provider = self.plugins.panel_operations.get("browser.reveal_image")
        if provider and self.plugins.records[provider[0]].state == "enabled":
            browse = menu.addAction(tr("在文件浏览面板中打开所在文件夹"))
            browse.setEnabled(self.current_path is not None)
            browse.triggered.connect(self.reveal_in_file_browser)
        menu.addSeparator()
        menu.addAction(self.fullscreen_action)
        mark_host(menu)
        return menu

    def reveal_in_file_browser(self):
        if self.current_path is None:
            return
        provider = self.plugins.panel_operations.get("browser.reveal_image")
        if provider and self.plugins.call_panel_operation("browser.reveal_image"):
            controller = self.panel_hovers.controllers.get(provider[0])
            if controller is not None:
                self.panel_hovers.activate_tab(controller)

    def reveal_current_image(self):
        if self.current_path:
            try:
                reveal_file(self.current_path)
            except OSError as error:
                self.notify(str(error))

    def copy_path(self) -> None:
        if self.current_path:
            QApplication.clipboard().setText(str(self.current_path))

    def copy_image(self) -> None:
        if self.current_path is None:
            return
        pixels = self.view.image_item.pixmap().toImage()
        if (
            self.image_edited
            or self.animation.state.active
            or pixels.width() == self.view.native_width
        ):
            QApplication.clipboard().setImage(pixels)
            self.notify(tr("已复制图片"))
            return
        path, generation, rotation = self.current_path, self.loader.generation, self.image_rotation
        revision = self.image_revision
        auto_orient = self.app_preferences["auto_orient"]
        camera_preview = self.loader.camera_preview(path)
        self.notify(tr("正在复制原图"))

        def finish(image, error):
            if (
                generation != self.loader.generation
                or path != self.current_path
                or revision != self.image_revision
            ):
                return
            if error or image is None:
                self.notify(tr("复制图片失败"))
                return
            if rotation:
                image = image.transformed(QTransform().rotate(rotation))
            QApplication.clipboard().setImage(image)
            self.notify(tr("已复制图片"))

        try:
            cached = self.loader.cached(self.loader.key(path, 0))
        except OSError:
            cached = None
        if cached is not None:
            finish(cached, None)
            return
        self.loader.submit(
            "full",
            lambda token: read_image(
                path, auto_orient=auto_orient, token=token, camera_preview=camera_preview
            ),
            finish,
        )

    def jump_edge(self, last):
        paths = list(reversed(self.paths)) if last else self.paths
        for index, path in enumerate(paths):
            if self.open_image(path):
                if self.current_path != path:
                    self.loader.folder_candidates = deque(paths[index + 1 :])
                self.notify(tr("已跳转至尾图") if last else tr("已跳转至首图"))
                return

    def toggle_reading_direction(self):
        values = self.plugins.preferences["ui"].setdefault("application", {})
        values["reading_direction"] = (
            "rtl" if self.app_preferences["reading_direction"] == "ltr" else "ltr"
        )
        self.plugins._save()
        self.apply_preferences()
        self.notify(
            tr("浏览方向：从右到左")
            if self.app_preferences["reading_direction"] == "rtl"
            else tr("浏览方向：从左到右")
        )

    @property
    def rotate_action(self):
        return self.plugins.commands.get("picer.transforms:rotate")

    def replace_image(self, image) -> None:
        self.image_edited = True
        self.focus_points.clear()
        self.double_page.clear()
        self.loader.generation += 1
        self.loader.refine.stop()
        self.animation.stop()
        self.image_rotation = 0
        self.source_size = (image.width(), image.height())
        self.view.native_width = image.width()
        self.view.image_item.setScale(1)
        self.view.image_item.setPixmap(QPixmap.fromImage(image))
        self.view.scene.setSceneRect(self.view.image_item.sceneBoundingRect())
        self.view.fit_image()
        self.image_revision += 1
        self.plugins.emit_image("edited")

    def rotate_image(self):
        if self.current_path is None:
            return
        self.double_page.clear()
        self.image_rotation = (self.image_rotation + 90) % 360
        image = self.view.image_item.pixmap().toImage().transformed(QTransform().rotate(90))
        self.view.native_width = self.source_size[1 if self.image_rotation % 180 else 0]
        self.view.image_item.setPixmap(QPixmap.fromImage(image))
        self.view.image_item.setScale(self.view.native_width / image.width())
        self.view.scene.setSceneRect(self.view.image_item.sceneBoundingRect())
        self.view.fit_image()
        self.image_revision += 1
        self.plugins.emit_image("rotated")
        self.focus_points.refresh()

    def plugin_notification(self, message: str) -> None:
        self.notify(message)

    def plugin_state_notification(self, plugin_id: str, message: str) -> None:
        if (
            QApplication.activeModalWidget()
            or QApplication.activeWindow() not in (None, self)
            or (self.settings_dialog is not None and self.settings_dialog.isVisible())
        ):
            # Keep only the latest manual state per plugin until returning to the canvas.
            self._pending_plugin_notifications.pop(plugin_id, None)
            self._pending_plugin_notifications[plugin_id] = message
            self._plugin_notice_generation += 1
            while len(self._pending_plugin_notifications) > 5:
                self._pending_plugin_notifications.pop(
                    next(iter(self._pending_plugin_notifications))
                )
        else:
            self.notify(message)

    def flush_plugin_notifications(self):
        focus = QApplication.focusWidget()
        if (
            not self.isActiveWindow()
            or QApplication.activeModalWidget()
            or (focus is not None and QWidget.window(focus) is not self)
            or (focus is None and QApplication.activeWindow() is not self)
        ):
            return
        pending = list(self._pending_plugin_notifications.values())
        self._pending_plugin_notifications.clear()
        for message in pending:
            self.notify(message)

    def plugin_feedback_focus_changed(self, previous, current):
        # Windows tool windows can share their owner's activation state. Follow
        # actual keyboard focus when the user returns from nonmodal settings.
        if current is not None and QWidget.window(current) is self:
            self.schedule_plugin_feedback()

    def schedule_plugin_feedback(self):
        generation = self._plugin_notice_generation

        def deliver():
            if generation == self._plugin_notice_generation:
                self.flush_plugin_notifications()

        QTimer.singleShot(0, deliver)

    def notify(self, message: str) -> None:
        if hasattr(self, "notifications"):
            self.notifications.notify(message)

    def show_plugins(self) -> None:
        dialog = PluginDialog(self.plugins, self.settings_dialog or self)
        dialog.exec()
        dialog.deleteLater()
        if self.settings_dialog is None or not self.settings_dialog.isVisible():
            self.schedule_plugin_feedback()

    def show_settings(self):
        from picer.settings import ApplicationSettings

        if self.settings_dialog is None:
            dialog = ApplicationSettings(self)
            self.settings_dialog = dialog

            def finished():
                if self.settings_dialog is dialog:
                    self.settings_dialog = None
                dialog.deleteLater()

            dialog.finished.connect(finished)
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()
        return self.settings_dialog

    def export_settings(self):
        from PySide6.QtCore import QStandardPaths

        from picer.settings_backup import write_backup

        folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        filename, _ = QFileDialog.getSaveFileName(
            self.settings_dialog or self,
            tr("导出设置"),
            str(Path(folder) / "Picer-settings.json"),
            tr("揽映设置 (*.json)"),
        )
        if not filename:
            return
        try:
            write_backup(filename, self)
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self.settings_dialog or self, tr("设置未导出"), str(error))
        else:
            self.notify(tr("当前生效的设置已导出"))

    def import_settings(self):
        from picer.settings_backup import read_backup

        filename, _ = QFileDialog.getOpenFileName(
            self.settings_dialog or self, tr("导入设置"), "", tr("揽映设置 (*.json)")
        )
        if not filename:
            return
        try:
            data = read_backup(filename, self)
            dialog = self.show_settings()
            dialog.load_backup(data)
        except (OSError, ValueError, TypeError) as error:
            QMessageBox.warning(self.settings_dialog or self, tr("设置未导入"), str(error))
        else:
            self.notify(tr("设置已导入，请点击应用或保存更改"))

    def closeEvent(self, event) -> None:
        self._pending_plugin_notifications.clear()
        if self._plugin_focus_connected:
            QApplication.instance().focusChanged.disconnect(self.plugin_feedback_focus_changed)
            self._plugin_focus_connected = False
        if self.settings_dialog is not None:
            self.settings_dialog.close()
        ui = self.plugins.preferences["ui"]
        if self.app_preferences["remember_window"] and not self.isFullScreen():
            ui["window_geometry"] = bytes(self.saveGeometry().toHex()).decode()
        if self.current_path:
            ui["last_image"] = str(self.current_path)
        self.plugins._save()
        self.updates.dispose()
        self.window_frame.dispose()
        self.notifications.dispose()
        self.navigation_keys.dispose()
        self.inputs.dispose()
        self.panel_scrollbars.dispose()
        self.folder_navigation.cancel()
        self.fullscreen_chrome.dispose()
        self.double_page.dispose()
        self.loader.shutdown()
        self.animation.shutdown()
        self.plugins.shutdown()
        self.thumbnails.shutdown()
        super().closeEvent(event)

    def toggle_image_scale(self):
        mode = self.app_preferences["double_click"]
        if mode == "fit" or (mode == "toggle" and not self.view.fit_mode):
            self.view.fit_image()
        else:
            self.view.actual_size()

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def enter_fullscreen(self) -> None:
        if not self.isFullScreen():
            self.was_maximized = self.isMaximized()
            self.showFullScreen()
            self.notify(tr("已进入全屏"))

    def exit_fullscreen(self) -> None:
        if self.isFullScreen():
            if getattr(self, "was_maximized", False):
                self.showMaximized()
            else:
                self.showNormal()
            self.notify(tr("已退出全屏"))

    def open_data_directory(self) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.paths_layout.root)))

    def clear_thumbnail_cache(self) -> None:
        try:
            self.loader.clear_cache()
            self.thumbnails.discard_seeds()
            self.thumbnail_cache.clear()
        except OSError as error:
            QMessageBox.warning(self, tr("清理缓存失败"), str(error))
        else:
            self.notify(tr("图片缓存已清理"))

    def show_about(self) -> None:
        from picer.about import AboutDialog

        dialog = AboutDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def choose_image(self) -> None:
        patterns = " ".join(f"*{suffix}" for suffix in sorted(self.supported_suffixes))
        filename, _ = QFileDialog.getOpenFileName(
            self,
            tr("打开图片"),
            str(self.current_path.parent) if self.current_path else "",
            tr("图片 ({0});;所有文件 (*)").format(patterns),
        )
        if filename:
            if not self.open_image(Path(filename)):
                QMessageBox.warning(self, tr("无法打开图片"), self.last_error)

    def open_image(self, path: Path, *, asynchronous=False) -> bool:
        """Accept a request; large images/RAW/animation finish in the background."""
        self.navigation_request = None
        self.navigation_feedback = 0
        self.loader.folder_candidates.clear()
        return self.loader.open(path, asynchronous=asynchronous)

    def set_image_paths(self, paths):
        self.path_source = paths
        paths = list(paths)
        if self.current_path and self.current_path not in paths:
            paths.append(self.current_path)
        self.paths = paths
        self.path_positions = {path: index for index, path in enumerate(paths)}
        self.image_path_snapshot = tuple(paths)
        self.update_actions()
        self.double_page.refresh()
        self.plugins.emit_image("indexed")

    def present_image(self, path, image, *, paths=None, preview=False):
        self.image_edited = False
        feedback, self.navigation_feedback = self.navigation_feedback, 0
        self.animation.stop()
        self.double_page.clear()
        self.current_path = path
        self.navigation_request = None
        if not self.app_preferences["browse_folder"]:
            paths = [path]
        elif paths is None:
            paths = self.paths if self.paths and self.paths[0].parent == path.parent else [path]
        if not ((paths is self.path_source or paths is self.paths) and path in self.path_positions):
            self.path_source = paths
            self.paths = list(paths)
            if path not in self.paths:
                self.paths.append(path)
            self.path_positions = {item: index for index, item in enumerate(self.paths)}
            self.image_path_snapshot = tuple(self.paths)
        if feedback < 0 and self.path_positions.get(path) == 0:
            self.notify(tr("已到第一张"))
        elif feedback > 0 and self.path_positions.get(path) == len(self.paths) - 1:
            self.notify(tr("已到最后一张"))
        self.current_thumbnail = image.scaled(
            min(256, image.width()),
            min(256, image.height()),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image_rotation = 0
        self.source_size = (
            int(image.text("picer.native_width") or image.width()),
            int(image.text("picer.native_height") or image.height()),
        )
        self.view.native_width = self.source_size[0]
        self.view.image_item.setPixmap(QPixmap.fromImage(image))
        self.view.image_item.setScale(self.view.native_width / image.width())
        self.view.scene.setSceneRect(self.view.image_item.sceneBoundingRect())
        if self.app_preferences["default_scale"] == "fit":
            self.view.fit_image()
        else:
            self.view.actual_size()
        self.last_error = ""
        self.empty_label.hide()
        self.setWindowTitle(tr("{0} — 揽映").format(path.name))
        self.title_bar.set_filename(path.name)
        self.update_actions()
        self.image_revision += 1
        self.double_page.refresh()
        self.focus_points.clear()
        self.plugins.emit_image("opened")
        if self.app_preferences["focus_image"]:
            self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def refine_image(self, image):
        # Preview and original occupy the same logical source-pixel rectangle.
        center = self.view.mapToScene(self.view.viewport().rect().center())
        if self.image_rotation:
            image = image.transformed(QTransform().rotate(self.image_rotation))
        self.view.image_item.setPixmap(QPixmap.fromImage(image))
        self.view.image_item.setScale(self.view.native_width / image.width())
        self.focus_points.refresh()
        self.view.scene.setSceneRect(self.view.scene.itemsBoundingRect())
        if self.view.fit_mode:
            self.view.fit_image()
        else:
            self.view.centerOn(center)

    def animation_frame(self, image):
        self.refine_image(image)

    def animation_changed(self, state):
        if hasattr(self, "panel_hovers"):
            self.panel_hovers.update_progress_ring()
        if hasattr(self, "plugins"):
            self.plugins.emit_animation(state)

    def loading_failed(self, path, error):
        self.last_error = tr("无法打开 {0}：{1}").format(path.name, error)
        request, self.navigation_request = self.navigation_request, None
        if request and request[0] == path and request[2] > 0:
            self.loader.requested = path
            self.continue_navigation(request[1], request[2])
            return
        self.loader.requested = self.current_path
        # Keep the last good image and expose a nonmodal failure on the caption.
        self.navigation_feedback = 0
        self.notify(tr("图片读取失败"))
        self.title_bar.caption.setToolTip(self.last_error)
        if self.current_path is None:
            self.empty_label.setText(self.last_error)
            self.empty_label.show()

    def navigate(self, offset: int) -> None:
        """Skip unreadable images and wrap around at folder boundaries."""
        if self.current_path is None or len(self.paths) < 2:
            return
        if self.app_preferences["reading_direction"] == "rtl":
            offset = -offset
        self.navigation_feedback = 1 if offset > 0 else -1
        self.loader.folder_candidates.clear()
        self.loader.direction = 1 if offset > 0 else -1
        self.continue_navigation(self.double_page.offset(offset), len(self.paths) - 1)

    def continue_navigation(self, offset, budget):
        paths = self.paths
        requested = self.loader.requested or self.current_path
        index = self.path_positions.get(requested, self.path_positions.get(self.current_path, 0))
        for step in range(1, budget + 1):
            target = index + offset + (step - 1) * (1 if offset > 0 else -1)
            if not self.app_preferences["wrap"] and not 0 <= target < len(paths):
                self.navigation_feedback = 0
                self.notify(tr("已到第一张") if offset < 0 else tr("已到最后一张"))
                return
            path = paths[target % len(paths)]
            if self.loader.open(path):
                self.navigation_request = (
                    None
                    if self.current_path == path
                    else (path, 1 if offset > 0 else -1, budget - step)
                )
                return
        self.loader.requested = self.current_path
        self.navigation_feedback = 0

    def update_actions(self) -> None:
        self.previous_action.setEnabled(len(self.paths) > 1)
        self.next_action.setEnabled(len(self.paths) > 1)
        for action in (
            self.zoom_in_action,
            self.zoom_out_action,
            self.fit_action,
            self.actual_action,
            self.copy_action,
            self.copy_image_action,
            self.first_action,
            self.last_action,
            self.previous_folder_action,
            self.next_folder_action,
        ):
            action.setEnabled(self.current_path is not None)

        for name, operation in self.panel_action_names.items():
            entry = self.plugins.panel_operations.get(operation)
            available = entry is not None and self.plugins.records[entry[0]].state == "enabled"
            if operation == "slideshow.play":
                available = available and len(self.paths) > 1
            self.shortcut_actions[name].setEnabled(available)

        self.plugins.update_commands()
        self.panel_hovers.update_progress_ring()
