"""设置对话框：承载全部"配好就不动"的项（服务商/术语表/热键/OCR/浮窗/界面语言）。

从 ``main_window.py`` 抽出来的理由：那个文件里混着主界面、设置对话框构建、回话、
游戏码、截图、API 测试。这里只负责**对话框骨架**（窗框、滚动区、小节标题、底部
关闭按钮）；控件本身仍由 ``MainWindow`` 创建并挂进 :meth:`section` 返回的布局，
所以 ``win._ov_*`` / ``win._snap_*`` / ``win._ocr_*`` 这些属性名对测试与
``refresh_overlay_controls()`` 的按名同步保持不变。

注意：``t()`` 在 import 时绑定当前语言，切语言会重建主窗口（对话框随之重建），
因此这里**每次构造**都重新取文案，不缓存字符串。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..i18n import t


class SettingsDialog(QDialog):
    """模态设置对话框；``lay`` 是内部竖向布局（``MainWindow._set_lay`` 兼容用）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(t("set.title"))
        self.setModal(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        host = QWidget()
        self.lay = QVBoxLayout(host)
        self.lay.setContentsMargins(4, 4, 4, 4)
        self.lay.setSpacing(12)
        scroll.setWidget(host)
        outer.addWidget(scroll, 1)
        brow = QHBoxLayout()
        brow.addStretch(1)
        btn_close = QPushButton(t("set.close"))
        btn_close.clicked.connect(self.accept)
        brow.addWidget(btn_close)
        outer.addLayout(brow)
        self.resize(780, 800)

    def section(self, title_key: str) -> QVBoxLayout:
        """开一个带标题的小节，返回可往里加控件的布局。"""
        box = QVBoxLayout()
        box.setSpacing(6)
        head = QLabel(t(title_key))
        head.setStyleSheet("font-weight:600;")
        box.addWidget(head)
        self.lay.addLayout(box)
        return box
