"""静态契约测试：图像分割插件的分层约束与打包契约。

不导入 QGIS，纯源码检查，属于"便宜且有效"的回归网（照 GAMMA 插件的做法）：

* ``core/**`` 必须保持纯 Python + numpy/osgeo —— 不能出现 qgis/PyQt/PySide6/cv2/shapely/PIL；
* ``adapters/**`` 不能出现 PySide6/cv2/shapely/PIL（QGIS 环境没有 cv2，且 PySide6 与 PyQt6 冲突）；
* 插件必须自带 ``metadata.txt``（且字段齐全）与独立菜单/工具条；
* 禁止 Qt5 风格的作用域外枚举简写（PyQt6 会直接报 TypeError）。
"""

from __future__ import annotations

import re
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "qgis_plugins" / "toolbox_segmentation"

CORE_FORBIDDEN = ("qgis", "PyQt", "PySide6", "cv2", "shapely", "PIL")
ADAPTER_FORBIDDEN = ("PySide6", "shapely", "PIL")
# cv2 只允许出现在这个"可选后端"模块里，且必须是 try/except 保护的可选依赖
CV2_ALLOWED_FILES = {"wand_cv2.py"}

IMPORT_PATTERN = re.compile(
    r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", re.MULTILINE
)

QT5_ONLY_ENUM = (
    # Qt5 写法是 Qt.AlignCenter；Qt6 是 Qt.AlignmentFlag.AlignCenter。
    # 末尾的 (?!\.) 用来排除"作用域枚举前缀"（如 Qt.AlignmentFlag.AlignRight 里的 AlignmentFlag）。
    re.compile(
        r"Qt\.(?:Align\w+|WA_\w+|transparent|Horizontal|Vertical|LeftButton|RightButton)\b(?!\.)"
    ),
    re.compile(
        r"QAbstractItemView\.(?:SingleSelection|MultiSelection|ExtendedSelection)\b(?!\.)"
    ),
    re.compile(r"""getattr\(\s*(?:Qt|Q[A-Z]\w+)\s*,\s*["'][^"']+["']\s*,\s*[-+]?\d"""),
)


def _top_level_modules(path: Path) -> list[str]:
    return [match.group(1).split(".")[0] for match in IMPORT_PATTERN.finditer(path.read_text(encoding="utf-8"))]


def _python_files(sub_directory: str) -> list[Path]:
    return sorted((PLUGIN / sub_directory).rglob("*.py"))


def test_core_layer_stays_qt_and_gdal_optional() -> None:
    """core 层是唯一能在 .venv 与 QGIS 两侧复用的部分，必须零 Qt、零三方影像库。"""
    assert _python_files("core"), "core 目录为空"
    offenders: list[str] = []
    for path in _python_files("core"):
        for module in _top_level_modules(path):
            if module in CORE_FORBIDDEN:
                offenders.append(f"{path.name}: {module}")
    assert not offenders, f"core 层出现了禁用依赖: {offenders}"


def test_adapters_avoid_conflicting_bindings() -> None:
    """QGIS 里只有 PyQt6；cv2/shapely/PIL 不保证存在，adapter 层不能依赖它们。

    例外：``adapters/wand_cv2.py`` 是可以选的 cv2 快路径（见下一个测试的守卫要求）。
    """
    offenders: list[str] = []
    for path in _python_files("adapters"):
        for module in _top_level_modules(path):
            if module in ADAPTER_FORBIDDEN:
                offenders.append(f"{path.name}: {module}")
            if module == "cv2" and path.name not in CV2_ALLOWED_FILES:
                offenders.append(f"{path.name}: cv2（只允许出现在 {CV2_ALLOWED_FILES}）")
    assert not offenders, f"adapter 层出现了禁用依赖: {offenders}"


def test_optional_cv2_backend_is_guarded_and_opt_in() -> None:
    """cv2 快路径必须是可选、显式开启、且失败可回退的。"""
    source = (PLUGIN / "adapters" / "wand_cv2.py").read_text(encoding="utf-8")
    assert "try:" in source and "cv2 = None" in source, "导入必须被 try/except 保护"
    assert "def available()" in source and "def enabled()" in source
    assert "TOOLBOX_SEG_USE_CV2" in source, "必须由环境变量显式开启"
    tool_source = (PLUGIN / "tools" / "magic_wand_tool.py").read_text(encoding="utf-8")
    assert "wand_cv2.backend()" in tool_source, "工具应通过 backend 接入，而不是直接 import cv2"


def test_metadata_declares_minimum_qgis_and_identity() -> None:
    metadata = (PLUGIN / "metadata.txt").read_text(encoding="utf-8")
    assert "name=Toolbox Image Segmentation" in metadata
    assert "qgisMinimumVersion=4.2" in metadata
    assert "category=Raster" in metadata
    assert "version=" in metadata


def test_plugin_is_independent_from_gamma_plugin() -> None:
    """两个插件必须零交叉 import（各自独立分发）。"""
    offenders: list[str] = []
    for path in PLUGIN.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "toolbox_gamma_converter" in text:
            offenders.append(path.name)
    assert not offenders, f"出现了对 GAMMA 插件的引用: {offenders}"


def test_no_qt5_style_enum_shortcuts() -> None:
    offenders: list[str] = []
    for path in PLUGIN.rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "# Qt5 fallback" in line:
                continue
            for pattern in QT5_ONLY_ENUM:
                match = pattern.search(line)
                if match:
                    offenders.append(f"{path.name}:{lineno}: {match.group(0)}")
    assert not offenders, "Qt5 风格枚举简写: " + "; ".join(offenders)


def test_undo_commands_are_referenced_by_plugin() -> None:
    """命令引用登记表必须存在：否则 push 到 QUndoStack 的命令会被 GC 回收。"""
    source = (PLUGIN / "adapters" / "undo.py").read_text(encoding="utf-8")
    assert "_COMMAND_REFS" in source
    assert "def keep_command(" in source
    assert "def push_command(" in source
    burn_source = (PLUGIN / "adapters" / "burn.py").read_text(encoding="utf-8")
    assert "push_command(" in burn_source, "烧录控制器必须用登记表推命令"
    assert "isEditCommandActive()" in burn_source, "必须用编辑命令状态屏蔽撤销/重做信号"


def test_mask_dataset_is_not_tiled() -> None:
    """QGIS 的 GDAL provider 拒绝写入 tiled GeoTIFF（setEditable 直接 False）。"""
    source = (PLUGIN / "adapters" / "mask_cache.py").read_text(encoding="utf-8")
    live_dataset = source.split("def _create_dataset", 1)[1].split("return dataset", 1)[0]
    # 只看真正的 options=[...] 实参，注释里提到 TILED=YES 属于说明性文字
    options = re.findall(r"options=\[([^\]]*)\]", live_dataset, flags=re.DOTALL)
    assert options, "没有找到数据集创建选项"
    for block in options:
        assert "TILED" not in block, f"内存 Mask 数据集不能是 tiled: {block.strip()}"
    assert "COMPRESS=NONE" in options[0]


def test_vsimem_unlink_is_guarded() -> None:
    """真实 QGIS 开启了 GDAL 异常模式，裸的 gdal.Unlink 对不存在路径会抛异常。"""
    source = (PLUGIN / "adapters" / "mask_cache.py").read_text(encoding="utf-8")
    assert "def vsi_unlink(" in source
    assert "VSIStatL" in source, "删除前必须先判断存在性"
    body = source.split("def vsi_unlink(", 1)[1].split("\ndef ", 1)[0]
    assert "gdal.Unlink(path)" in body
    # 不允许直接对实例路径裸调用
    assert "gdal.Unlink(self._path)" not in source


def test_stale_layer_access_is_guarded() -> None:
    """真机坑：图层对象被销毁后再访问会抛 RuntimeError，必须做存活检查。"""
    qt_utils = (PLUGIN / "adapters" / "qt_utils.py").read_text(encoding="utf-8")
    assert "def is_alive(" in qt_utils
    plugin_source = (PLUGIN / "plugin.py").read_text(encoding="utf-8")
    assert "def _layers_alive(" in plugin_source
    assert "def _reset_state(" in plugin_source
    assert "layersRemoved.connect" in plugin_source, "必须监听图层被删"
    assert "cleared.connect" in plugin_source, "必须监听工程被清空"
    burn_source = (PLUGIN / "adapters" / "burn.py").read_text(encoding="utf-8")
    disconnect_body = burn_source.split("def disconnect_signals", 1)[1].split("\ndef ", 1)[0]
    assert "is_alive(self.layer)" in disconnect_body, "断开信号前必须检查图层存活"
    mask_source = (PLUGIN / "adapters" / "mask_cache.py").read_text(encoding="utf-8")
    assert "def is_alive(self)" in mask_source
    assert "def layer_id(self)" in mask_source


def test_ui_layer_dependencies_and_panel_contract() -> None:
    """界面层同样不能引入 cv2/shapely/PIL；面板必须有活动标签信号与快捷键规范化。"""
    offenders: list[str] = []
    ui_files = sorted((PLUGIN / "ui").rglob("*.py"))
    assert ui_files, "ui 目录为空"
    for path in ui_files:
        for module in _top_level_modules(path):
            if module in ADAPTER_FORBIDDEN:
                offenders.append(f"{path.name}: {module}")
    assert not offenders, f"ui 层出现了禁用依赖: {offenders}"
    panel = (PLUGIN / "ui" / "label_panel.py").read_text(encoding="utf-8")
    assert "activeLabelChanged" in panel and "labelsChanged" in panel
    assert "def normalize_shortcut(" in panel and "def labels(" in panel
    plugin_source = (PLUGIN / "plugin.py").read_text(encoding="utf-8")
    assert "def set_active_label(" in plugin_source
    assert "def activate_label_by_shortcut(" in plugin_source
    assert "def _on_labels_changed(" in plugin_source
    # 持久化时不能去 stat 工作区外的分割结果文件夹（受限环境会阻塞）
    persist = plugin_source.split("def _persist_labels(", 1)[1].split("\n    def ", 1)[0]
    assert ".is_dir()" not in persist, "标签持久化不应 stat 分割结果文件夹"
    assert "_sidecar_ready" in persist


def test_pushed_commands_are_registered_before_push() -> None:
    """登记引用必须在 push 之前，否则命令可能在 push 后立刻被回收。"""
    source = (PLUGIN / "adapters" / "undo.py").read_text(encoding="utf-8")
    body = source.split("def push_command(", 1)[1].split("\ndef ", 1)[0]
    assert body.index("keep_command(") < body.index("stack.push(")
