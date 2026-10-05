# Toolbox GAMMA Converter

QGIS 4.2 plugin for the Toolbox project.

The plugin intentionally uses only the Python standard library and the Python
bindings shipped with QGIS. It does not install or import project `.venv`
packages such as NumPy, GDAL Python bindings, Shapely, Requests, OpenCV or
PySide6.

## Features

- Convert GAMMA raw binary rasters to adjacent `*.vrt` files.
- Detect the data format automatically. The default `自动检测` option derives
  the format from three sources instead of trusting the stored combo value:
  the raw file size (which format explains it exactly), the PAR
  `image_format` field, and the product name (`.slc`, `.int`, `.diff`, `.sim`
  are complex, `.mli`, `.rmli`, `.cc`, `.unw` are real). This matters because
  GAMMA writes `image_format: FLOAT` for complex interferograms too, so a
  `.int.flt` product is complex although its PAR looks real. Selecting a
  concrete format still validates the file size strictly and now reports
  which format the automatic detection would have chosen.
- Load generated VRT layers into the current QGIS project. When a conversion
  result already exists, the plugin does not treat it as an error: it warns
  once, reuses the existing file and loads it. Tick `覆盖已有 VRT` to delete and
  rebuild it instead.
- Drag raw files or directories from the file manager into the plugin. The
  VRT list is external-drop-only, so additional files can be dropped repeatedly
  without entering an internal item-drag state. An empty list shows a centered
  "将 GAMMA 原始文件拖到此处" glyph, the list border highlights while a drag
  hovers it, and a file may be dropped anywhere on the list (or on the rest of
  the tab). Every drop target accepts `dragEnterEvent`, `dragMoveEvent` and
  `dropEvent`: `QWidget` and `QAbstractItemView` ignore drag-move by default,
  which turns the Windows OLE drop effect into `DROPEFFECT_NONE` and silently
  prevents the drop.
- Drop a `.par` file onto the PAR input field, onto the dashed
  "将 GAMMA .par 文件拖到此处" panel of the PAR tab, or onto the empty area of
  either tab. Both PAR fields also show a pointing-hand glyph inside the input.
- Optionally create one derived display VRT instead of the raw VRT. For
  `float32`/`float64` intensity products it creates a streamed float32 dB
  sidecar (`*.db` + `*.db.vrt`) using only `10*log10(value)`. For
  `cpxfloat32`/`cpxfloat64` SLC products it creates an angle sidecar
  (`*.angle` + `*.angle.vrt`) using `atan2(imag, real)` in radians and loads
  it with a blue-to-yellow pseudocolor renderer. The source binary is not
  modified.
- Read GAMMA `.par` files and create WGS84 SLC and DEM-download extent layers.
- Save both extent layers in a GeoPackage next to the source `.par` file.

- Keep both tabs usable on a small screen. Each tab page lives in a scroll area
  whose preferred size follows the page, so the dock opens at its natural
  height, grows the log into spare space, and shows a scrollbar instead of
  clipping the log and the action buttons when the dock is short. The drop list
  itself is capped (104-220 px) so it never dominates the tab.

The VRT represents the original row/column grid. A GAMMA slant-range image is
not assigned a false map geotransform. The geographic extent is provided by
the separate `slc_footprint` and `dem_download_extent` layers.

## Installation

Zip the contents of this directory so that `metadata.txt` is at the root of
the archive, then install the ZIP through QGIS Plugin Manager. No dependency
installation is required.
