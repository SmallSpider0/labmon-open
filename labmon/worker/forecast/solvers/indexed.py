"""索引只在本次求解内有效。关闭后由选择器记下回退。"""
import os
from .exact import ExactDES


class IndexedDES(ExactDES):
    indexed = True
    name = "indexed_des"
    capabilities = ExactDES.capabilities.union(("resource_index", "reservation_timeline"))

    def supports(self, ir):
        enabled = os.getenv("LABMON_FORECAST_RESOURCE_INDEX", "1").strip().lower() not in ("0", "false", "off")
        return enabled, "" if enabled else "disabled"
