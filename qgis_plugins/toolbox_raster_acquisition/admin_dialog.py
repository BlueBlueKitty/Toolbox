"""Province/city/county selection using the bundled administrative catalog."""
from contextlib import closing
from pathlib import Path
import sqlite3
from qgis.PyQt.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                                QLabel, QVBoxLayout)


class AdministrativeRegionDialog(QDialog):
    """Cascade by administrative code, including municipalities/direct counties."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("选择行政区范围"); self.resize(440, 230)
        database=Path(__file__).parent/'resources/administrative_boundaries.db'
        with closing(sqlite3.connect(f"file:{database.as_posix()}?mode=ro",uri=True)) as db:
            rows=db.execute('SELECT name,code,level,west,south,east,north FROM boundaries ORDER BY code').fetchall()
        self.regions={row[1]:row for row in rows}
        self.province=QComboBox();self.city=QComboBox();self.district=QComboBox()
        layout=QVBoxLayout(self);form=QFormLayout()
        for label,combo in [("省／直辖市",self.province),("城市",self.city),("区县",self.district)]:
            form.addRow(label,combo)
        layout.addLayout(form)
        self.summary=QLabel();self.summary.setWordWrap(True);layout.addWidget(self.summary)
        self.buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept);self.buttons.rejected.connect(self.reject);layout.addWidget(self.buttons)
        self.province.addItem("请选择省份",None)
        for row in rows:
            if row[2]=='province':self.province.addItem(row[0],row[1])
        self.province.currentIndexChanged.connect(self.province_changed)
        self.city.currentIndexChanged.connect(self.city_changed)
        self.district.currentIndexChanged.connect(self.update_summary)
        self.direct_counties=[]
        self.province_changed()

    def province_changed(self, *_):
        self.city.blockSignals(True);self.city.clear();self.city.addItem("全省／直辖市",None)
        code=self.province.currentData();self.direct_counties=[]
        if code:
            cities=[row for row in self.regions.values() if row[2]=='city' and row[1].startswith(code[:5])]
            for row in cities:self.city.addItem(row[0],row[1])
            prefixes={row[1][:7] for row in cities}
            self.direct_counties=[row for row in self.regions.values()
                if row[2]=='county' and row[1].startswith(code[:5]) and row[1][:7] not in prefixes]
            if self.direct_counties:
                self.city.addItem("省直辖区县" if cities else self.province.currentText(),"direct")
        self.city.setEnabled(bool(code));self.city.blockSignals(False)
        self.city_changed()

    def city_changed(self, *_):
        self.district.blockSignals(True);self.district.clear();self.district.addItem("全部区县",None)
        code=self.city.currentData()
        if code:
            counties=(self.direct_counties if code=='direct' else
                [row for row in self.regions.values() if row[2]=='county' and row[1].startswith(code[:7])])
            for row in counties:self.district.addItem(row[0],row[1])
        self.district.setEnabled(bool(code));self.district.blockSignals(False)
        self.update_summary()

    def selected_bounds(self):
        code=self.district.currentData() or self.city.currentData() or self.province.currentData()
        if not code:raise ValueError("请选择省份")
        if code=='direct':
            boxes=[row[3:] for row in self.direct_counties]
            return min(b[0] for b in boxes),min(b[1] for b in boxes),max(b[2] for b in boxes),max(b[3] for b in boxes)
        return tuple(self.regions[code][3:])

    def update_summary(self, *_):
        valid=bool(self.province.currentData());self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(valid)
        if valid:
            west,south,east,north=self.selected_bounds()
            self.summary.setText(f"西：{west:.6f}　南：{south:.6f}\n东：{east:.6f}　北：{north:.6f}")
        else:self.summary.setText("选择省份后可继续选择城市和区县；保留“全部”可使用上级行政区范围。")
