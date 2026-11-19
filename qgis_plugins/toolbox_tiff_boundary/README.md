# Toolbox TIFF 边界转矢量

QGIS 4.2+ 独立插件，仅依赖 QGIS 与其 GDAL/OGR。

通过插件管理器从 ZIP 安装 `toolbox_tiff_boundary.zip`，从“栅格 → Toolbox → TIFF 边界转矢量”打开。

选择已加载的 TIFF 或浏览文件，指定输出文件后提取完整影像外框。使用完整仿射变换计算四角，支持旋转影像；不对 NoData 或有效像元区域做轮廓提取。

输出支持 GeoPackage（默认）、Shapefile、KML 和 KMZ，包含 `source` 源文件名属性，成功后加入 QGIS。默认保留源 CRS；可勾选 WGS84，KML/KMZ 始终使用 WGS84。无地理参考、坐标转换失败或目标文件已存在时明确报错。请为新输出选择独立文件名；不会覆盖已有文件及 Shapefile 附属文件。

设置：`~/.toolbox/qgis_tiff_boundary.ini`。

验证：`python -m pytest tests/test_qgis_raster_tools.py`，覆盖旋转仿射、缺失坐标系、四种格式和已有输出保护。
