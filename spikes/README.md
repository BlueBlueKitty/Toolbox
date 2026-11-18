# Phase 0 spike 脚本（QGIS 4.2 技术验证）

这些脚本用 **QGIS 自带的 Python** 运行，验证方案里最关键、最容易翻车的几个技术假设。
结论已写进 [图像分割工具QGIS插件移植方案.md](../docs/图像分割工具QGIS插件移植方案.md) §0.7。

## 运行方式

```powershell
$env:QT_QPA_PLATFORM='offscreen'          # 无头运行（Windows 上也可以用真实桌面）
& 'E:\software\QGIS\bin\python-qgis.bat' 'D:\work\software\Toolbox\spikes\spike_undo.py'
```

## 脚本清单

| 脚本 | 验证内容 | 结论 |
| --- | --- | --- |
| `probe_env.py` | 解释器/QGIS/Qt 版本、三方库可用性、GDAL 驱动、`/vsimem` 可写栅格 | QGIS 4.2.2 / Python 3.12 / numpy 2.4.6；无 cv2 |
| `probe_paths.py` | 运行期路径、用户插件目录 | `%APPDATA%\QGIS\QGIS4\profiles\default\python\plugins` |
| `spike_undo.py` | `QgsMapLayer.undoStack()` 能否承载插件自定义 `QUndoCommand` | 可以，与原生命令共用一条栈；`commitChanges()` 会清空历史 |
| `spike_burn.py` | 矢量 → Mask 烧录/重烧录/删除清除；Mask → 面 polygonize | 全部正确（900/300/1600 像素与面积一致） |
| `spike_render_stretch.py` | 拉伸设置、Mask 调色板渲染、写回后重渲染 | 正确；背景值 0 可渲染为透明 |
| `spike_render_sample.py` | 取"当前所见 RGB"（地图渲染 vs `renderer.block()`） | 逐像素一致；ROI 采样误差 0 |
| `spike_canvas.py` | 两个并排 `QgsMapCanvas`：独立图层集/独立样式/同步/浮动 | 全部可用；样式覆盖要求图层已在工程中 |
| `diag_render*.py` | 渲染"静默失效"的排查过程（保留作证据） | 根因：`QgsApplication([], False)` 或不保留引用 |

## 两个必须记住的坑

1. **headless 测试必须以 `QgsApplication([], True)` 创建并长期持有引用**（模块级变量）。
   `GUI=False` 或对象被 GC 回收时，`QgsMapRenderer*Job` 会**静默不渲染栅格图层**（无报错、无日志）。
2. **`setLayerStyleOverrides()` 只在图层已加入 `QgsProject` 后生效**，否则覆盖被静默忽略。
