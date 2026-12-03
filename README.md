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

以下截图由 QGIS 4.2.2 加载插件后通过脚本生成，使用合成示例栅格。

### DEM 地貌渲染

选择 QGIS 栅格或导入 GeoTIFF，选择高程波段及单位（默认为米）、色带和高程范围，再点击“地貌渲染”。插件直接修改所选 DEM 的设色，在其下方加入预先计算的山体阴影；阴影保存为 DEM 同目录下的 `原文件名_hillshade.tif`。修改光照、高度角、垂直夸张或高程单位后，阴影会在后台重新计算。“恢复默认值”会重置渲染参数；已有渲染的 DEM 会重新计算阴影。已有同名文件会被覆盖，QGIS 中打开该文件的图层会先关闭；如果文件被其他程序占用或没有写入权限，插件会提示并保留原文件。地理坐标 DEM 自动选择局部投影进行计算，范围超过 30 度时请先分区或投影。色带提供自然地形、Global Mapper 风格及五种 GMT 地形配色，默认使用 GMT_dem4；GMT 色带按当前高程范围归一化，并保留原始颜色节点的相对位置。高程范围支持采样估计、2%–98% 和手动设置。默认不接受 Byte、复数或调色板波段；数据类型本身不能证明数据是 DEM。

### GAMMA 文件转换

将 GAMMA 原始文件拖入转换面板，使用自动识别或手动指定 PAR 文件与数据格式。插件生成 VRT 并加载到当前 QGIS 工程。可按数据类型生成强度 dB 或复数相位图，也可从 PAR 提取 SLC 覆盖范围和 DEM 下载范围。

![GAMMA 文件转换](imgs/qgis/gamma-converter.png)

### 图像局部分析

将 TIFF 或 VRT 加入 QGIS 后，在面板选择栅格和波段。在地图上拖动矩形查看直方图，或逐点绘制折线、右键结束，查看沿线像元曲线。可保留多块区域对比，复数 VRT 可切换幅度、强度、相位、实部和虚部。

![图像局部分析](imgs/qgis/local-analysis.png)

### 栅格数据获取

从地图、图层范围、文件、行政区或手动坐标确定研究区。选择本地产品目录，或使用 OpenTopography 在线产品和 API Key。结果可合并瓦片、按研究区裁剪，或对齐到输入栅格的范围和分辨率，输出 GeoTIFF。

选择“本地全球矢量”可按研究区裁剪 GRIT 河网、GSHHS 或 TanDEM-X 海岸线、GDW 大坝，输出 WGS84 GeoPackage。河网以河段中点箭头显示起点到终点方向，大坝显示为红色五角星；可修改各产品的源文件路径。

本地多图层产品支持 Copernicus DEM 2024_1 辅助数据（EDM、FLM、HEM、WBM）、TanDEM-X 30 m EDEM（EDEM、EDM、LCM）和 TanDEM-X 90 m DEM（DEM 及七种辅助图层）。选择输出目录后，每种图层分别保存为 GeoTIFF；EDEM 可选择 EGM2008 或 WGS84 高程基准。分类图层使用最近邻重采样，连续图层使用界面选择的重采样方式。

![栅格数据获取](imgs/qgis/raster-acquisition.png)

### 图像分割

打开工作区并选择底图，用矩形、多边形、笔刷和橡皮擦标注，或使用魔法棒生成预览并按 Enter 确认。支持类别管理、同步对照视图及原生 QGIS 工程保存。可导出栅格掩膜、矢量，以及 YOLO、COCO 和 VOC 标注。

![图像分割](imgs/qgis/segmentation.png)

### TIFF 边界转矢量

选择已加载栅格或 TIFF 文件，提取整个影像的地理外框，支持带旋转的栅格。可输出 GeoPackage、Shapefile、KML 或 KMZ，结果自动加入当前工程。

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
