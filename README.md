# Toolbox · QGIS 遥感工具箱

Toolbox 提供六个可独立安装的 QGIS 插件，涵盖 DEM 地貌渲染、GAMMA 数据转换、栅格分析与获取、影像标注和 TIFF 外框提取。需要 **QGIS 4.2 或更新版本**。

## 安装

1. 从 [GitHub Releases](https://github.com/BlueBlueKitty/Toolbox/releases/latest) 的 Assets 下载所需插件的 ZIP。
2. 在 QGIS 中打开「插件 → 管理并安装插件 → 从 ZIP 安装」，选择 ZIP，按提示安装并启用。直接使用下载的 ZIP。
3. 从下表所列入口打开插件。每个插件可单独安装和使用。

| 插件 | 下载文件 | QGIS 入口 |
| --- | --- | --- |
| DEM 地貌渲染 | `toolbox_dem_terrain.zip` | 栅格 → Toolbox → DEM 地貌渲染 |
| GAMMA 文件转换 | `toolbox_gamma_converter.zip` | 插件菜单中的 Toolbox，或工具栏「GAMMA 文件转换」 |
| 图像局部分析 | `toolbox_local_analysis.zip` | 栅格 → Toolbox → 图像局部分析 |
| 栅格数据获取 | `toolbox_raster_acquisition.zip` | 栅格 → Toolbox → 栅格数据获取 |
| 图像分割 | `toolbox_segmentation.zip` | 工具栏「打开图像分割」 |
| TIFF 边界转矢量 | `toolbox_tiff_boundary.zip` | 栅格 → Toolbox → TIFF 边界转矢量 |

插件运行在 QGIS 自带的 Python 环境中。图像局部分析使用 GDAL、NumPy 和 Matplotlib，栅格数据获取使用 GDAL 和 Requests，图像分割使用 GDAL 和 NumPy。

## 插件使用

以下截图展示各插件在 QGIS 中的操作界面。

### DEM 地貌渲染

为 DEM 设置地形色带并生成山体阴影，支持调整高程范围、光照方向和垂直夸张，直观展示地形起伏。

![DEM 地貌渲染](imgs/qgis/dem_terrain.png)

### GAMMA 文件转换

将 GAMMA 原始数据和参数文件转换为 QGIS 可加载的 VRT，支持强度、相位显示及影像和 DEM 覆盖范围提取。

![GAMMA 文件转换](imgs/qgis/gamma-converter.png)

### 图像局部分析

分析栅格影像的局部区域和剖面，查看像素直方图、沿线数值曲线，并对比多块区域。

![图像局部分析](imgs/qgis/local-analysis.png)

### 栅格数据获取

根据研究区获取和处理本地或在线栅格数据，支持瓦片合并、裁剪、栅格对齐，以及全球河网、海岸线和大坝矢量数据提取。

![栅格数据获取](imgs/qgis/raster-acquisition.png)

### 图像分割

使用矩形、多边形、笔刷和魔法棒等工具标注影像，支持类别管理、对照视图，并导出掩膜、矢量及常见训练数据格式。

![图像分割](imgs/qgis/segmentation.png)

### TIFF 边界转矢量

提取栅格影像的地理外框并转换为矢量文件，支持旋转栅格及多种常用矢量格式。

![TIFF 边界转矢量](imgs/qgis/tiff-boundary.png)

## 源码与发布

插件源码位于 `qgis_plugins/`。可以用普通 Python 本地生成六个安装包：

```bash
python scripts/package_qgis_plugins.py
```

ZIP 默认输出到 `dist/`。将待发布的代码合入主分支后，创建并推送新的 `v*` Git 标签。GitHub Actions 自动打包六个插件，从当前标签可达的最近一个旧版本标签起收集提交标题和短哈希，并创建 GitHub Release。首次发版没有旧标签时，使用当前标签可达的提交历史。各插件的版本号由对应的 `metadata.txt` 管理。

原独立桌面版源码保留在 `main.py` 和 `src/`，可浏览其 PySide6 实现。新版本的下载附件为 QGIS 插件 ZIP。

## 许可证

Copyright (c) 2026 by Yibo Yuan, All Rights Reserved.
