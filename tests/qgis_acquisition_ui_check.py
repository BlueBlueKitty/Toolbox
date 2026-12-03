"""QGIS-runtime regressions for acquisition range, alignment and panel controls."""
import unittest
import uuid
import sys
from unittest.mock import patch
from pathlib import Path
from qgis_raster_tools_check import app, Interface, ROOT, WORK, wait
from qgis.PyQt.QtCore import QSettings, Qt, QPointF, QPoint
from qgis.PyQt.QtWidgets import QFileDialog, QRadioButton, QLabel, QLineEdit, QPushButton, QMessageBox
from qgis.PyQt.QtGui import QWheelEvent
from qgis.PyQt.QtTest import QTest
from qgis.core import QgsProject, QgsRasterLayer, QgsRectangle
from osgeo import gdal, osr
import numpy as np
import toolbox_raster_acquisition.plugin as module
from toolbox_raster_acquisition.maps import BASEMAPS, add_basemap


class AcquisitionUiCheck(unittest.TestCase):
    def setUp(self):
        QgsProject.instance().clear()
        self.directory=WORK/uuid.uuid4().hex[:8]; self.directory.mkdir()
        self.source=self.directory/'WSF2019_v1_112_26.tif'
        ds=gdal.GetDriverByName('GTiff').Create(str(self.source),20,20,1,gdal.GDT_Byte)
        ds.SetGeoTransform((112,.1,0,28,0,-.1))
        srs=osr.SpatialReference();srs.ImportFromEPSG(4326);ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((20,20),255,dtype=np.uint8));ds=None
        self.layer=QgsRasterLayer(str(self.source),'研究区','gdal')
        QgsProject.instance().addMapLayer(self.layer)
        self.iface=Interface();self.iface.canvas.setLayers([self.layer]);self.iface.canvas.setExtent(QgsRectangle(0,0,1,1))
        self.settings=QSettings(str(self.directory/'settings.ini'),QSettings.Format.IniFormat)
        self.settings_patch=patch.object(module,'settings',return_value=self.settings);self.settings_patch.start()
        self.plugin=module.Plugin(self.iface);self.plugin.initGui();self.plugin.show()
        self.iface.window.show();app.processEvents()

    def tearDown(self):
        self.plugin.unload();self.iface.window.close();self.settings_patch.stop()
        QgsProject.instance().clear();app.processEvents()

    def test_global_vector_acquisition_and_saved_style(self):
        from qgis.core import QgsVectorLayer
        self.plugin.method.setCurrentIndex(2)
        self.assertEqual(self.plugin.output_label.text(), '输出 GeoPackage')
        self.assertFalse(self.plugin.align_reference.isEnabled())
        self.plugin.set_bounds((113.8, 22.1, 114.3, 22.6), zoom=False)
        for key in ('grit', 'gshhs', 'tandem_coast', 'gdw'):
            self.plugin.vector_source.setCurrentIndex(self.plugin.vector_source.findData(key))
            if not Path(self.plugin.vector_path.text()).exists(): self.skipTest('global vector sample unavailable')
            output = self.directory / (key + '.gpkg')
            self.plugin.output.setText(str(output)); self.plugin.start(); wait(self.plugin)
            self.assertTrue(output.exists(), self.plugin.log.toPlainText())
            layer = next(layer for layer in QgsProject.instance().mapLayers().values()
                         if isinstance(layer, QgsVectorLayer) and layer.source().startswith(str(output)))
            self.assertGreater(layer.featureCount(), 0)
            self.assertEqual(layer.crs().authid(), 'EPSG:4326')
            if key == 'grit':
                symbol = layer.renderer().symbol()
                self.assertEqual(symbol.symbolLayerCount(), 2)
                self.assertEqual(symbol.symbolLayer(1).properties()['placements'], 'CentralPoint')
                self.assertEqual(symbol.symbolLayer(1).subSymbol().symbolLayer(0).properties()['name'], 'filled_arrowhead')
                reopened = QgsVectorLayer(str(output) + '|layername=grit', 'reopened', 'ogr')
                self.assertEqual(reopened.renderer().symbol().symbolLayerCount(), 2)
            if key == 'gdw':
                self.assertEqual(layer.renderer().symbol().symbolLayer(0).properties()['name'], 'star')

    def test_only_osm_without_basemap_controls(self):
        self.assertEqual(list(BASEMAPS),['OpenStreetMap'])
        self.assertFalse(hasattr(self.plugin,'basemap'))
        self.assertNotIn('添加底图',[button.text() for button in self.plugin.dock.findChildren(QPushButton)])

    def test_output_browse_remembers_directory_without_restoring_output(self):
        self.settings.setValue('output', str(self.directory/'old.tif'))
        first = self.directory/'first.tif'
        with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(first), '')) as browse:
            self.plugin.browse_output()
            self.assertEqual(browse.call_args.args[2], '')
        self.assertEqual(self.plugin.output.text(), str(first))
        self.plugin.persist(); self.plugin.unload()
        self.plugin = module.Plugin(self.iface); self.plugin.initGui(); self.plugin.show()
        self.assertEqual(self.plugin.output.text(), '')
        self.assertFalse(self.settings.contains('output'))
        with patch.object(QFileDialog, 'getSaveFileName', return_value=('', '')) as browse:
            self.plugin.browse_output()
            self.assertEqual(Path(browse.call_args.args[2]), self.directory)
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('edem'))
        selected = self.directory/'results'; selected.mkdir()
        with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(selected)) as browse:
            self.plugin.browse_output()
            self.assertEqual(Path(browse.call_args.args[2]), self.directory)
        self.plugin.unload()
        self.plugin = module.Plugin(self.iface); self.plugin.initGui(); self.plugin.show()
        self.assertEqual(self.plugin.output.text(), '')
        with patch.object(QFileDialog, 'getExistingDirectory', return_value='') as browse:
            self.plugin.browse_output()
            self.assertEqual(Path(browse.call_args.args[2]), selected)
        self.assertEqual(self.plugin.output.text(), '')

    def test_resampling_uses_product_defaults_and_is_not_saved(self):
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('srtm'))
        self.assertEqual(self.plugin.resampling.currentData(), 'bilinear')
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('jrc'))
        self.assertEqual(self.plugin.resampling.currentData(), 'bilinear')
        self.plugin.resampling.setCurrentIndex(self.plugin.resampling.findData('bilinear'))
        self.plugin.persist()
        self.assertFalse(self.settings.contains('resampling'))
        self.plugin.unload()
        self.plugin = module.Plugin(self.iface); self.plugin.initGui(); self.plugin.show()
        self.assertEqual(self.plugin.resampling.currentData(), 'bilinear')
        self.plugin.resampling.setCurrentIndex(self.plugin.resampling.findData('bilinear'))
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('worldcover'))
        self.assertEqual(self.plugin.resampling.currentData(), 'near')
        self.assertFalse(self.plugin.resampling.isEnabled())
        self.plugin.method.setCurrentIndex(1)
        self.assertEqual(self.plugin.resampling.currentData(), 'bilinear')
        self.assertTrue(self.plugin.resampling.isEnabled())

    def test_multilayer_acquisition_with_real_edem(self):
        root = Path('D:/Global_Data/TanDEM_EDEM')
        if not (root/'EDEM/TDM1_EDEM_10_N00E006_V01_C.zip').exists():
            self.skipTest('real EDEM sample unavailable')
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('edem'))
        self.plugin.folder.setText(str(root))
        self.assertEqual(self.plugin.output_label.text(), '输出目录')
        self.assertEqual(self.plugin.datum.currentData(), 'EGM')
        self.plugin.output.setText(str(self.directory/'results'))
        self.plugin.set_bounds((6.1, .1, 6.102, .102), zoom=False)
        self.plugin.start(); wait(self.plugin)
        for name in ('EDEM_EGM.tif', 'EDM.tif', 'LCM.tif'):
            self.assertTrue((self.directory/'results'/name).is_file(), self.plugin.log.toPlainText())
        lcm = gdal.Open(str(self.directory/'results/LCM.tif'))
        self.assertEqual(lcm.RasterCount, 2)
        self.assertEqual(self.plugin.progress_status.text(), '获取完成')

    def test_merge_only_is_local_and_online_restores_valid_output_mode(self):
        self.plugin.merge_only.setChecked(True)
        self.plugin.method.setCurrentIndex(1)
        self.assertFalse(self.plugin.merge_only.isEnabled())
        self.assertFalse(self.plugin.merge_only.isChecked())
        self.assertTrue(self.plugin.clip.isChecked())
        self.plugin.method.setCurrentIndex(0)
        self.assertTrue(self.plugin.merge_only.isEnabled())
        self.assertTrue(self.plugin.clip.isChecked())
        self.plugin.set_bounds((112,26,114,28),input_raster=str(self.source))
        self.plugin.align_reference.setChecked(True)
        self.plugin.method.setCurrentIndex(1)
        self.assertTrue(self.plugin.align_reference.isChecked())

    def test_gamma_par_margin_matches_desktop_and_clamps_world_limits(self):
        par=self.directory/'dem.par'
        for lon,lat,expected in [(112,28,(111.9,26.9,113.1,28.1)),
                                 (179,-89,(178.9,-90,180,-88.9))]:
            par.write_text(f'width: 10\nnlines: 10\ncorner_lon: {lon}\ncorner_lat: {lat}\npost_lon: 0.1\npost_lat: -0.1\n')
            with patch.object(QFileDialog,'getOpenFileName',return_value=(str(par),'')):
                self.plugin.par_bounds()
            for actual,value in zip(self.plugin.bounds(),expected):self.assertAlmostEqual(actual,value,places=7)
        self.assertIn('各外扩 0.1°',self.plugin.log.toPlainText())

    def test_slc_par_margin_uses_real_footprint(self):
        from toolbox_raster_acquisition.core.gamma import compute_slc_footprint
        par=ROOT/'test/gamma/时序复数文件/20170712-20170805.int.flt.par'
        if not par.exists():self.skipTest('real GAMMA fixture is absent')
        points=list(compute_slc_footprint(par).corners.values())
        expected=(min(p[0] for p in points)-.1,min(p[1] for p in points)-.1,
                  max(p[0] for p in points)+.1,max(p[1] for p in points)+.1)
        with patch.object(QFileDialog,'getOpenFileName',return_value=(str(par),'')):
            self.plugin.par_bounds()
        for actual,value in zip(self.plugin.bounds(),expected):self.assertAlmostEqual(actual,value,places=7)

    def test_online_download_progress_reaches_gui_for_unknown_and_known_sizes(self):
        import shutil
        self.plugin.method.setCurrentIndex(1)
        self.plugin.api_key.setText('test-key-not-a-real-secret')
        self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        self.plugin.output.setText(str(self.directory/'online.tif'))
        observed=[];original=self.plugin.update_progress
        def record(value,message=''):
            original(value,message)
            observed.append((value,self.plugin.progress.maximum(),self.plugin.progress_status.text()))
        def fake_download(dataset,key,bounds,destination,cancel,*,transfer):
            transfer(65536,0);transfer(131072,262144)
            shutil.copyfile(self.source,destination)
            return destination
        with patch.object(self.plugin,'update_progress',side_effect=record),patch.object(module,'download',side_effect=fake_download):
            self.plugin.start();wait(self.plugin)
        self.assertTrue(any(value<0 and maximum==0 and '等待服务器' in text for value,maximum,text in observed))
        self.assertTrue(any(value<0 and maximum==0 and '0.06 MB' in text for value,maximum,text in observed))
        self.assertTrue(any(value==30 and maximum==100 and '50.0%' in text for value,maximum,text in observed))
        self.assertIn('已保存',self.plugin.log.toPlainText())
        self.assertEqual(self.plugin.progress.value(),100)

    def test_no_manual_reference_field_and_single_line_output_labels(self):
        self.assertFalse(hasattr(self.plugin,'reference'))
        self.assertEqual(self.plugin.clip.text(),'裁剪至研究区范围')
        self.assertEqual(self.plugin.align_reference.text(),'裁剪重采样至输入栅格文件相同范围和分辨率')
        self.assertNotIn('\n',self.plugin.clip.text()+self.plugin.align_reference.text())

    def test_floating_window_stays_inside_available_screen(self):
        from qgis.PyQt.QtGui import QFont
        self.plugin.dock.setFont(QFont('Microsoft YaHei',13))
        self.plugin.dock.setFloating(True);app.processEvents()
        screen=self.plugin.dock.screen().availableGeometry()
        self.plugin.dock.resize(min(920,screen.width()),screen.height()+400)
        self.plugin.dock.hide();self.plugin.show()
        for _ in range(5):app.processEvents()
        frame=self.plugin.dock.frameGeometry()
        self.assertLessEqual(frame.bottom(),screen.bottom())
        self.plugin.dock.resize(min(920,screen.width()),480);app.processEvents()
        self.assertGreater(self.plugin.panel_scroll.verticalScrollBar().maximum(),0)
        self.plugin.panel_scroll.verticalScrollBar().setValue(self.plugin.panel_scroll.verticalScrollBar().maximum())
        app.processEvents()
        cancel=next(button for button in self.plugin.dock.findChildren(QPushButton) if button.text()=='取消任务')
        self.assertTrue(self.plugin.panel_scroll.viewport().rect().contains(cancel.mapTo(self.plugin.panel_scroll.viewport(),QPoint(5,5))))
        self.plugin.dock.grab().save(str(WORK/'acquisition-floating-bottom.png'))

    def test_existing_output_prompts_and_cancel_preserves_file(self):
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        output=self.directory/'existing.tif';output.write_bytes(b'existing output')
        self.plugin.output.setText(str(output))
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.No) as question,patch.object(QMessageBox,'warning'):
            self.plugin.start()
        self.assertTrue(question.called,'existing output needs replacement confirmation')
        self.assertEqual(output.read_bytes(),b'existing output')
        self.assertIsNone(self.plugin.task)

    def test_confirmed_replacement_reloads_existing_qgis_layer(self):
        import shutil
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        output=self.directory/'existing.tif';shutil.copyfile(self.source,output)
        old=QgsRasterLayer(str(output),'Existing output','gdal');QgsProject.instance().addMapLayer(old)
        layer_id=old.id();self.plugin.output.setText(str(output))
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes) as question:
            self.plugin.start();wait(self.plugin)
        self.assertTrue(question.called)
        self.assertIn('已保存',self.plugin.log.toPlainText())
        self.assertEqual((old.width(),old.height()),(3,3),self.plugin.log.toPlainText())
        self.assertIs(QgsProject.instance().mapLayer(layer_id),old)
        self.assertEqual(len([layer for layer in QgsProject.instance().mapLayers().values() if layer.source()==str(output)]),1)

    def test_failed_replacement_keeps_original_output(self):
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        output=self.directory/'existing.tif';output.write_bytes(b'original output')
        self.plugin.output.setText(str(output))
        with patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes),patch.object(module,'acquire',side_effect=RuntimeError('simulated failure')):
            self.plugin.start();wait(self.plugin)
        self.assertEqual(output.read_bytes(),b'original output')
        self.assertFalse(list(self.directory.glob('toolbox_pending_*')))

    def test_non_raster_range_clears_automatic_reference(self):
        with patch.object(QFileDialog,'getOpenFileName',return_value=(str(self.source),'')):
            self.plugin.file_bounds()
        self.plugin.align_reference.setChecked(True)
        self.plugin.view_bounds()
        self.assertIsNone(self.plugin.input_raster)
        self.assertFalse(self.plugin.align_reference.isEnabled())
        self.assertTrue(self.plugin.clip.isChecked())

    def test_output_modes_are_exclusive_and_default_to_clip(self):
        self.assertIsInstance(self.plugin.clip,QRadioButton)
        self.assertTrue(self.plugin.clip.isChecked())
        self.assertFalse(self.plugin.align_reference.isChecked())
        self.assertEqual(self.plugin.merge_only.text(),'仅合并瓦片')
        self.plugin.merge_only.setChecked(True)
        self.assertFalse(self.plugin.clip.isChecked())
        buttons=[self.plugin.merge_only,self.plugin.clip,self.plugin.align_reference]
        self.assertEqual([self.plugin.output_modes.id(button) for button in buttons],[0,1,2])
        self.assertEqual(len({button.geometry().center().y() for button in buttons}),1)

    def test_previous_settings_do_not_restore_nondefault_output_mode(self):
        self.plugin.unload()
        self.settings.setValue('align_reference',True);self.settings.setValue('clip',False)
        self.settings.setValue('reference',str(self.source))
        self.plugin=module.Plugin(self.iface);self.plugin.initGui();self.plugin.show()
        self.assertTrue(self.plugin.clip.isChecked())
        self.assertFalse(self.plugin.align_reference.isChecked())

    def test_reference_alignment_is_disabled_until_reference_is_set(self):
        self.assertFalse(self.plugin.align_reference.isEnabled())
        self.plugin.set_bounds((112,26,114,28),input_raster=str(self.source));app.processEvents()
        self.assertTrue(self.plugin.align_reference.isEnabled())
        self.assertTrue(self.plugin.clip.isChecked())
        self.plugin.align_reference.setChecked(True)
        self.plugin.view_bounds();app.processEvents()
        self.assertFalse(self.plugin.align_reference.isEnabled())
        self.assertTrue(self.plugin.clip.isChecked())
        self.assertFalse(any('勾选上方选项' in label.text() for label in self.plugin.dock.findChildren(QLabel)))

    def test_whole_panel_scroll_reaches_log_in_small_window(self):
        self.assertIs(self.plugin.dock.widget(),self.plugin.panel_scroll)
        self.iface.window.resize(1100,480);app.processEvents()
        bar=self.plugin.panel_scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(),0)
        bar.setValue(bar.maximum());app.processEvents()
        location=self.plugin.log.mapTo(self.plugin.panel_scroll.viewport(),QPoint(10,10))
        self.assertTrue(self.plugin.panel_scroll.viewport().rect().contains(location))
        self.iface.window.grab().save(str(WORK/'acquisition-small-bottom.png'))

    def test_open_in_already_visible_small_main_window(self):
        """QGIS is already visible when a user opens the acquisition dock."""
        self.plugin.unload();app.processEvents()
        self.iface.window.resize(1100,480)
        for _ in range(5):app.processEvents()
        self.plugin=module.Plugin(self.iface);self.plugin.initGui();self.plugin.show()
        for _ in range(5):app.processEvents()
        dock=self.plugin.dock
        self.assertLessEqual(dock.geometry().bottom(),self.iface.window.rect().bottom(),
                             'dock must not extend below the visible main window')
        bar=self.plugin.panel_scroll.verticalScrollBar();bar.setValue(bar.maximum())
        app.processEvents()
        cancel=next(button for button in dock.findChildren(QPushButton) if button.text()=='取消任务')
        bottom=cancel.mapTo(self.iface.window,QPoint(5,cancel.height()-1))
        self.assertTrue(self.iface.window.rect().contains(bottom),
                        'scrolling to the end must expose the bottom button on screen')

    def test_large_window_does_not_expand_blank_space_around_log(self):
        from qgis.PyQt.QtGui import QFont
        self.plugin.dock.setFont(QFont('Microsoft YaHei',11))
        for height in (739,1178,1600):
            with self.subTest(height=height):
                self.iface.window.resize(1200,height)
                for _ in range(5):app.processEvents()
                body=self.plugin.panel_scroll.widget()
                label=self.plugin.log.parentWidget().layout().itemAt(0).widget()
                controls_bottom=self.plugin.controls.mapTo(body,QPoint(0,self.plugin.controls.height())).y()
                label_top=label.mapTo(body,QPoint()).y()
                editor_top=self.plugin.log.mapTo(body,QPoint()).y()
                self.assertLessEqual(label_top-controls_bottom,24,'unused window height must not become a gap before the log')
                self.assertLessEqual(editor_top-label_top,label.fontMetrics().height()+16,'log label must not stretch vertically')
                self.assertLessEqual(body.height(),body.layout().sizeHint().height()+2,'page height must remain its content height')
                if height==1178:self.plugin.dock.grab().save(str(WORK/'compact-large-log.png'))

    def test_coordinate_inputs_follow_compass_directions(self):
        grid=self.plugin.compass_grid
        positions=[grid.getItemPosition(grid.indexOf(spin))[:2] for spin in self.plugin.coordinates]
        self.assertEqual(positions,[(1,0),(2,1),(1,2),(0,1)])

    def test_coordinate_select_all_delete_and_retype(self):
        for field in self.plugin.coordinates:
            field.setValue(112.12345678)
            field.setFocus()
            editor = field.lineEdit()
            QTest.keyClick(editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(editor, Qt.Key.Key_Delete)
            self.assertEqual(field.cleanText(), '')
            QTest.keyClicks(editor, '12.5')
            QTest.keyClick(editor, Qt.Key.Key_Return)
            self.assertEqual(field.value(), 12.5)

    def test_wheel_over_unfocused_coordinate_scrolls_panel(self):
        self.iface.window.resize(1100,480);app.processEvents()
        scroll=self.plugin.panel_scroll.verticalScrollBar();scroll.setValue(0)
        field=self.plugin.coordinates[0];field.clearFocus();self.plugin.log.setFocus()
        value=field.value()
        event=QWheelEvent(QPointF(20,10),QPointF(20,10),QPoint(),QPoint(0,-120),
            Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
        app.sendEvent(field,event);app.processEvents()
        self.assertEqual(field.value(),value,'wheel should not modify an unfocused coordinate')
        self.assertGreater(scroll.value(),0,'wheel should scroll the outer panel')

    def test_wheel_over_output_and_empty_log_scrolls_whole_page(self):
        self.iface.window.resize(1100,480);app.processEvents()
        bar=self.plugin.panel_scroll.verticalScrollBar()
        for target in (self.plugin.output,self.plugin.controls,self.plugin.log.viewport()):
            with self.subTest(target=type(target).__name__):
                bar.setValue(0)
                event=QWheelEvent(QPointF(20,10),QPointF(20,10),QPoint(),QPoint(0,-120),
                    Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
                app.sendEvent(target,event);app.processEvents()
                self.assertGreater(bar.value(),0,'child widgets must not swallow page scrolling')

    def test_log_boundary_continues_scrolling_page(self):
        self.iface.window.resize(1100,480);app.processEvents()
        self.plugin.log.setPlainText('\n'.join(str(i) for i in range(500)))
        app.processEvents()
        inner=self.plugin.log.verticalScrollBar();inner.setValue(inner.maximum())
        outer=self.plugin.panel_scroll.verticalScrollBar();outer.setValue(0)
        event=QWheelEvent(QPointF(20,10),QPointF(20,10),QPoint(),QPoint(0,-120),
            Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
        app.sendEvent(self.plugin.log.viewport(),event);app.processEvents()
        self.assertEqual(inner.value(),inner.maximum())
        self.assertGreater(outer.value(),0)

    def test_dark_theme_wheel_over_page_children(self):
        import re
        from qgis.core import QgsApplication
        theme=Path(QgsApplication.prefixPath())/'resources/themes/Night Mapping'
        if not (theme/'style.qss').exists():self.skipTest('QGIS Night Mapping theme is unavailable')
        variables=dict(re.findall(r'(@\w+)\s*:\s*([^;\n]+)',(theme/'variables.qss').read_text()))
        style=(theme/'style.qss').read_text()
        for key in sorted(variables,key=len,reverse=True):style=style.replace(key,variables[key])
        original=app.styleSheet()
        try:
            app.setStyleSheet(style)
            self.test_large_window_does_not_expand_blank_space_around_log()
            self.test_wheel_over_output_and_empty_log_scrolls_whole_page()
            bar=self.plugin.panel_scroll.verticalScrollBar()
            for _ in range(20):
                event=QWheelEvent(QPointF(20,10),QPointF(20,10),QPoint(),QPoint(0,-120),
                    Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
                app.sendEvent(self.plugin.output,event);app.processEvents()
            self.assertEqual(bar.value(),bar.maximum())
            cancel=next(button for button in self.plugin.dock.findChildren(QPushButton) if button.text()=='取消任务')
            self.assertTrue(self.plugin.panel_scroll.viewport().rect().contains(cancel.mapTo(self.plugin.panel_scroll.viewport(),QPoint(5,5))))
            self.iface.window.grab().save(str(WORK/'dark-page-wheel-bottom.png'))
        finally:app.setStyleSheet(original)

    def test_default_osm_and_dynamic_basemap_exclusion(self):
        osm=[layer for layer in QgsProject.instance().mapLayers().values()
             if layer.customProperty('toolbox/basemap')=='OpenStreetMap']
        self.assertEqual(len(osm),1,'opening plugin must load OSM')
        for name in BASEMAPS:
            basemap=add_basemap(name);app.processEvents()
            self.assertIn(basemap,self.plugin.region_layer.exceptedLayerList())
        self.assertNotIn(self.layer,self.plugin.region_layer.exceptedLayerList())
        self.assertIsNot(self.plugin.region_layer.currentLayer(),osm[0])
        self.plugin.show()
        self.assertEqual(sum(layer.customProperty('toolbox/basemap')=='OpenStreetMap'
                             for layer in QgsProject.instance().mapLayers().values()),1)
        QgsProject.instance().removeMapLayer(self.layer.id());app.processEvents()
        self.assertIsNone(self.plugin.region_layer.currentLayer())

    def test_layer_range_zooms_canvas_and_sets_reference(self):
        self.plugin.region_layer.setLayer(self.layer);self.plugin.layer_bounds();app.processEvents()
        self.assertTrue(self.iface.canvas.extent().contains(self.layer.extent().center()))
        self.assertEqual(self.plugin.input_raster,str(self.source))

    def test_file_range_sets_reference(self):
        with patch.object(QFileDialog,'getOpenFileName',return_value=(str(self.source),'')):
            self.plugin.file_bounds()
        self.assertEqual(self.plugin.input_raster,str(self.source))
        self.assertTrue(self.plugin.clip.isChecked())
        self.assertFalse(self.plugin.align_reference.isChecked())

    def test_merge_only_retains_complete_tile(self):
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        self.plugin.merge_only.setChecked(True)
        output=self.directory/'merged.tif';self.plugin.output.setText(str(output))
        self.plugin.start();wait(self.plugin)
        self.assertTrue(output.exists(),self.plugin.log.toPlainText())
        actual=gdal.Open(str(output))
        self.assertEqual((actual.RasterXSize,actual.RasterYSize),(20,20))
        self.assertEqual(actual.GetGeoTransform(),(112,.1,0,28,0,-.1))

    def test_external_xyz_basemaps_are_still_excluded(self):
        from urllib.parse import quote
        layer=QgsRasterLayer('type=xyz&url='+quote('https://example.invalid/{z}/{x}/{y}.png',safe=':/'),'external basemap','wms')
        QgsProject.instance().addMapLayer(layer);app.processEvents()
        self.assertIn(layer,self.plugin.region_layer.exceptedLayerList())

    def test_deprecated_plugin_basemaps_are_removed(self):
        from urllib.parse import quote
        layer=QgsRasterLayer('type=xyz&url='+quote('https://example.invalid/{z}/{x}/{y}.png',safe=':/'),'Old basemap','wms')
        layer.setCustomProperty('toolbox/basemap','removed basemap')
        QgsProject.instance().addMapLayer(layer);layer_id=layer.id()
        self.plugin.show();app.processEvents()
        self.assertIsNone(QgsProject.instance().mapLayer(layer_id))

    def test_reference_is_not_used_without_explicit_alignment(self):
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        self.plugin.set_bounds((112.1,26.1,112.4,26.4),input_raster=str(self.source));self.plugin.clip.setChecked(True)
        output=self.directory/'clipped.tif';self.plugin.output.setText(str(output))
        self.plugin.start();wait(self.plugin)
        actual=gdal.Open(str(output))
        self.assertEqual((actual.RasterXSize,actual.RasterYSize),(3,3))

    def test_explicit_reference_alignment_runs_end_to_end(self):
        self.assertTrue(hasattr(self.plugin,'align_reference'),'alignment needs a visible opt-in')
        self.plugin.source.setCurrentIndex(self.plugin.source.findData('wsf'))
        self.plugin.folder.setText(str(self.directory));self.plugin.set_bounds((112.1,26.1,112.4,26.4))
        self.plugin.set_bounds((112.1,26.1,112.4,26.4),input_raster=str(self.source));self.plugin.align_reference.setChecked(True)
        output=self.directory/'aligned.tif';self.plugin.output.setText(str(output))
        self.plugin.start();wait(self.plugin)
        self.assertTrue(output.exists(),self.plugin.log.toPlainText())
        actual=gdal.Open(str(output));reference=gdal.Open(str(self.source))
        self.assertEqual(actual.GetGeoTransform(),reference.GetGeoTransform())
        self.assertEqual((actual.RasterXSize,actual.RasterYSize),(20,20))

    def test_log_has_independent_scroll_and_wheel_navigation(self):
        self.assertIsNotNone(self.plugin.log.parentWidget())
        self.assertIs(self.plugin.dock.widget(),self.plugin.panel_scroll)
        self.assertEqual(self.plugin.log.verticalScrollBarPolicy(),Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.plugin.log.setPlainText('\n'.join(f'line {n}' for n in range(500)))
        self.plugin.panel_scroll.ensureWidgetVisible(self.plugin.log)
        app.processEvents();bar=self.plugin.log.verticalScrollBar()
        bar.setValue(bar.maximum())
        event=QWheelEvent(QPointF(20,20),QPointF(20,20),QPoint(),QPoint(0,120),
                          Qt.MouseButton.NoButton,Qt.KeyboardModifier.NoModifier,Qt.ScrollPhase.NoScrollPhase,False)
        app.sendEvent(self.plugin.log.viewport(),event)
        self.assertLess(bar.value(),bar.maximum())
        bar.setValue(0);self.plugin.log.appendPlainText('new progress message');app.processEvents()
        self.assertEqual(bar.value(),0,'new progress must not steal scroll position')
        self.iface.window.resize(1350,1000);app.processEvents()
        self.plugin.panel_scroll.verticalScrollBar().setValue(0);app.processEvents()
        self.iface.window.grab().save(str(WORK/'acquisition-top.png'))
        self.plugin.panel_scroll.verticalScrollBar().setValue(self.plugin.panel_scroll.verticalScrollBar().maximum())
        app.processEvents();self.iface.window.grab().save(str(WORK/'acquisition-output.png'))

    def test_key_link_and_immediate_persistence(self):
        self.assertTrue(hasattr(self.plugin,'api_key_link'))
        self.assertTrue(self.plugin.api_key_link.openExternalLinks())
        self.assertIn('opentopography.org',self.plugin.api_key_link.text())
        self.plugin.api_key.setText('test-key-not-a-real-secret')
        self.plugin.api_key.editingFinished.emit()
        self.assertEqual(self.settings.value('api_key'),'test-key-not-a-real-secret')

    def test_admin_dialog_has_cascading_code_scoped_selection(self):
        from toolbox_raster_acquisition.admin_dialog import AdministrativeRegionDialog
        dialog=AdministrativeRegionDialog(self.iface.window)
        index=dialog.province.findText('湖南省');self.assertGreaterEqual(index,0)
        dialog.province.setCurrentIndex(index)
        index=dialog.city.findText('长沙市');self.assertGreaterEqual(index,0)
        dialog.city.setCurrentIndex(index)
        self.assertGreater(dialog.district.count(),1)
        dialog.district.setCurrentIndex(1)
        west,south,east,north=dialog.selected_bounds()
        self.assertTrue(110<west<east<115 and 26<south<north<30)
        dialog.city.setCurrentIndex(0)
        self.assertEqual(dialog.district.currentIndex(),0)
        self.assertFalse(dialog.district.isEnabled())
        dialog.show();app.processEvents();dialog.grab().save(str(WORK/'administrative-selection.png'))
        dialog.province.setCurrentIndex(dialog.province.findText('北京市'))
        self.assertGreater(dialog.city.count(),1)
        dialog.city.setCurrentIndex(1)
        self.assertGreaterEqual(dialog.district.findText('东城区'),0)
        dialog.close()


if __name__=='__main__':
    result=unittest.main(verbosity=2,exit=False).result
    print('UI check artifacts:',WORK)
    QgsProject.instance().clear();app.processEvents();app.exitQgis()
    sys.exit(0 if result.wasSuccessful() else 1)
