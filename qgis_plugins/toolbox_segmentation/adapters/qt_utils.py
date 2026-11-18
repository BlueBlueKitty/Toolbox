"""PyQt 对象存活检查。

背景（真机踩坑）：插件会长期持有 QGIS 图层对象（``MaskCache.layer``、
``AnnotationLayer.layer``）。当用户**清空工程、关闭工程、删除图层、或切换项目**时，
这些对象在 C++ 侧已被销毁，而 Python 包装还在——再访问任何成员都会抛：

    RuntimeError: wrapped C/C++ object of type QgsRasterLayer has been deleted

因此凡是"跨事件跨调用"保存下来的 QGIS 对象，使用前都必须先过 :func:`is_alive`。
"""

from __future__ import annotations

from typing import Any


def _sip_isdeleted():
    """取 sip.isdeleted（PyQt5/6 的包名不同，逐个尝试）。"""
    for module_name in ("qgis.PyQt.sip", "PyQt6.sip", "PyQt5.sip"):
        try:
            module = __import__(module_name, fromlist=["isdeleted"])
        except Exception:
            continue
        checker = getattr(module, "isdeleted", None)
        if callable(checker):
            return checker
    return None


_SIP_ISDELETED = _sip_isdeleted()


def is_alive(obj: Any) -> bool:
    """对象是否仍可用（None 与已销毁的包装都返回 False）。"""
    if obj is None:
        return False
    if _SIP_ISDELETED is not None:
        try:
            return not _SIP_ISDELETED(obj)
        except Exception:
            pass
    # 退化方案：试着访问一次成员，触发 RuntimeError 即说明已销毁
    try:
        obj.objectName()
    except RuntimeError:
        return False
    except Exception:
        return True
    return True


def safe_call(func, *args, default=None, **kwargs):
    """调用一个可能作用在已销毁对象上的函数；失败时返回 ``default``。"""
    try:
        return func(*args, **kwargs)
    except RuntimeError:
        return default
    except Exception:
        return default
