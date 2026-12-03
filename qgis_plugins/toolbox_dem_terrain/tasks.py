"""Background hillshade computation."""
import weakref
from pathlib import Path
from qgis.PyQt import sip
from qgis.core import QgsTask
from .core import calculate_hillshade


class HillshadeTask(QgsTask):
    def __init__(self, dock, spec, config):
        super().__init__('计算 DEM 山体阴影', QgsTask.Flag.CanCancel)
        self.dock = weakref.ref(dock)
        self.spec, self.config = spec, config
        self.staged = None
        self.error = None

    def run(self):
        try:
            def progress(value, message, data):
                self.setProgress(value * 100)
                return 0 if self.isCanceled() else 1
            self.staged = calculate_hillshade(self.spec, progress)
            return not self.isCanceled()
        except Exception as e:
            self.error = str(e)
            return False

    def finished(self, success):
        dock = self.dock()
        if dock is not None and not sip.isdeleted(dock):
            dock.task_finished(self, success)
        elif self.staged:
            Path(self.staged).unlink(missing_ok=True)
