"""桌面启动入口。预览绘制同一主窗口，但不启动后台服务。"""
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def preview(output):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    with TemporaryDirectory(prefix="smartcut-ui-") as home:
        os.environ["SMARTCUT_HOME"] = home
        return run([], snapshot=output)


def run(argv, *, start_bridge=None, snapshot=None):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QPushButton
    import cards_ui
    import ui_theme
    from ui_main import MainWindow
    if not snapshot and not cards_ui._spawn_guard():
        return 0
    app = QApplication([sys.argv[0], *argv])
    if snapshot:
        # The offscreen platform on Windows does not enumerate the desktop's
        # installed fonts. Register a local font only for this preview process.
        from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics
        from product_info import PRODUCT_NAME
        app.setApplicationName(PRODUCT_NAME)
        if sys.platform == "win32":
            fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
            for name in ("msyh.ttc", "msyhbd.ttc", "NotoSansSC-VF.ttf", "simsun.ttc"):
                path = fonts / name
                if path.is_file():
                    QFontDatabase.addApplicationFont(str(path))
            for family in ("Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans SC", "SimSun"):
                font = QFont(family)
                if family in QFontDatabase.families() and QFontMetrics(font).inFont("剪"):
                    app.setFont(font)
                    break
            else:
                print("预览环境缺少中文字体，无法生成可读截图。", file=sys.stderr)
                return 1
    else:
        cards_ui._set_app_identity(app)
    ui_theme.apply(app)
    splash = None if snapshot else cards_ui._splash(app)
    if not snapshot:
        import index
        try:
            index.migrate_legacy_workdir()
            index.work_root()
        except OSError as exc:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(None, "工作目录不可用", "请检查安装目录的写权限：%s" % exc)
            return 1
        if start_bridge:
            start_bridge()
    win = MainWindow(start_services=not snapshot)
    win.show()
    if splash:
        splash.finish(win)
    if argv:
        if os.path.isdir(argv[0]):
            win.load_index_dir(argv[0])
        elif os.path.isfile(argv[0]):
            win.select_source(argv[0])
    if snapshot:
        def capture():
            try:
                labels = [b.text() for b in win.findChildren(QPushButton) if b.menu()]
                pixmap = win.grab()
                if not win.isVisible() or pixmap.isNull() or not pixmap.save(snapshot, "PNG"):
                    raise OSError("无法写入窗口截图：" + str(snapshot))
                print("%s | %s | %d x %d | %s" % (
                    win.windowTitle(), type(win).__name__, pixmap.width(), pixmap.height(),
                    " / ".join(labels)))
                rc = 0
            except Exception as exc:
                print("窗口预览失败：%s" % exc, file=sys.stderr)
                rc = 1
            win.close()
            app.exit(rc)
        QTimer.singleShot(150, capture)
    result = app.exec()
    if snapshot:
        win.role_board.shutdown()
        cards_ui._close_faulthandler()
    return result
