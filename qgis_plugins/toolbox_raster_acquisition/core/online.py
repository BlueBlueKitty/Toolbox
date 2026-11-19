"""OpenTopography streaming downloads staged outside the final destination."""
from pathlib import Path
import math
import requests
from osgeo import gdal
from .sources import validate_bounds

# Existing Toolbox products; the server enforces current account quotas.
DATASETS = ("SRTMGL3", "SRTMGL1", "SRTMGL1_E", "AW3D30", "AW3D30_E", "SRTM15Plus",
            "NASADEM", "COP30", "COP90", "EU_DTM", "GEDI_L3", "GEBCOIceTopo", "GEBCOSubIceTopo")


def download(dataset, api_key, bounds, destination, cancel=lambda: False,
             progress=lambda n: None, session=requests, transfer=lambda received,total:None):
    validate_bounds(bounds)
    if dataset not in DATASETS: raise ValueError("未知在线数据集")
    if not api_key.strip(): raise ValueError("请输入 OpenTopography API Key")
    west, south, east, north = bounds
    if cancel(): raise InterruptedError("已取消")
    path = Path(destination)
    if path.exists(): raise FileExistsError("下载临时文件已存在")
    try:
        with session.get("https://portal.opentopography.org/API/globaldem", params=dict(
            demtype=dataset, API_Key=api_key.strip(), west=west, south=south, east=east,
            north=north, outputFormat="GTiff"), stream=True, timeout=(15, 60)) as response:
            if response.status_code != 200:
                messages = {401: "API Key 无效", 403: "API Key 无权限或额度不足", 429: "下载请求过多或额度已用尽"}
                raise RuntimeError(messages.get(response.status_code, f"OpenTopography HTTP {response.status_code}"))
            total = int(response.headers.get("content-length", 0)); received = 0
            with path.open("wb") as stream:
                for chunk in response.iter_content(64*1024):
                    if cancel(): raise InterruptedError("已取消")
                    if not chunk:continue
                    stream.write(chunk); received += len(chunk)
                    if total: progress(min(99., received*100/total))
                    transfer(received,total)
        ds = gdal.Open(str(path))
        if ds is None or not ds.GetProjection(): raise RuntimeError("服务未返回有效的地理栅格")
        ds = None
        if cancel(): raise InterruptedError("已取消")
        progress(100)
        return str(path)
    except requests.RequestException:
        # requests exceptions can contain the full URL, including API_Key.
        path.unlink(missing_ok=True)
        raise RuntimeError("OpenTopography 网络请求失败，请检查连接后重试") from None
    except Exception:
        path.unlink(missing_ok=True)
        raise
