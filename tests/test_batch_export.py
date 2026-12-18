from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import export_cityengine as exporter


class Settings:
    TERRAIN_NONE = 'TERRAIN_NONE'

    def __init__(self):
        self.values = {}

    def __getattr__(self, name):
        if name.startswith('set'):
            return lambda value: self.values.__setitem__(name, value)
        raise AttributeError(name)


class BatchTests(unittest.TestCase):
    def test_collect_geometry_and_batch_with_one_static_check(self):
        from unittest.mock import Mock
        ce = Mock()
        ce.isStaticModel.return_value = False
        ce.getRuleFile.return_value = 'custom.cga'
        self.assertEqual(exporter.geometry_and_batch(ce, 1, 'auto', False), ('model', 'model'))
        self.assertEqual(exporter.geometry_and_batch(ce, 2, 'auto', True), ('model', 'static'))
        ce.isStaticModel.assert_called_once_with(1)

    def test_worker_failure_includes_reason_and_log(self):
        import io
        with patch.object(exporter.subprocess, 'Popen') as start:
            process = start.return_value
            process.stdout = io.BytesIO('Processing Roads: 1 / 1\nОшибка размера ZIP\n'.encode())
            process.wait.return_value = 1
            with self.assertRaisesRegex(RuntimeError, 'Ошибка размера ZIP') as raised:
                exporter.worker('python', {}, ['--job', str(self.root / 'job.json')])
            log = self.root / 'build.log'
            self.assertIn(str(log), str(raised.exception))
            self.assertIn('Processing Roads', log.read_text('utf8'))

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.log = self.root / 'geometry.log'

    def tearDown(self):
        self.temporary.cleanup()

    def test_find_config_when_cityengine_executes_script_without_file_global(self):
        source = Path(exporter.__file__).resolve()
        namespace = {'__name__': 'cityengine_script'}
        exec(compile(source.read_bytes(), str(source), 'exec'), namespace)
        self.assertEqual(Path(namespace['ROOT']), source.parent)
        self.assertEqual(namespace['load_config'](), exporter.load_config())

    def write_log(self, indices='7,'):
        # Duplicate names and non-input file order must not affect metadata.
        (self.root / 'second.obj').touch()
        (self.root / 'first.obj').touch()
        self.log.write_text(
            "Initial shapes:\n"
            "\t7 :   OK     'Shape'       OID 'parent:a'\n"
            "\t2 :   OK     'Shape'       OID 'parent:2'\n"
            "Files created:\n"
            "\t'second.obj':\n\t\tInitial shapes:\n\t\t\t2,\n\t\tGEOMETRY:\n"
            "\t'first.obj':\n\t\tInitial shapes:\n\t\t\t" + indices + "\n\t\tGEOMETRY:\n",
            encoding='utf-8')

    def test_native_log_maps_ids_not_names_or_file_order(self):
        self.write_log()
        mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'])
        self.assertEqual(Path(mapping['parent:a'][0]).name, 'first.obj')
        self.assertEqual(Path(mapping['parent:2'][0]).name, 'second.obj')

    def test_components_by_name_and_id(self):
        config = {'components': {'model3d': 'hidden'}, 'layerComponents': {
            'Road': {'geometry': 'omit', 'render2d': 'on'}, 'oid': {'model3d': 'on'}}}
        self.assertEqual(exporter.component_options(config, 'oid', 'Road'), {
            'geometry': 'omit', 'render2d': 'on', 'model3d': 'on', 'shadows': 'omit'})
        with self.assertRaises(ValueError):
            exporter.component_options({'components': {'geometry': False}}, 'id', 'test')

    def test_progress_only_reports_success_after_export_returns(self):
        output = str(self.root / 'карта.zip')
        with patch.object(exporter, 'ExportStatus') as dialog, patch.object(exporter, 'run_export') as work:
            status = dialog.return_value
            work.return_value = None
            self.assertIsNone(exporter.run())
            status.send.assert_not_called()
            status.close.assert_called_once()
            status.reset_mock()
            work.return_value = output
            self.assertEqual(exporter.run(), output)
            status.send.assert_called_once_with(output, 'done')
            status.close.assert_called_once()
            status.reset_mock()
            work.side_effect = RuntimeError('ZIP failed')
            with self.assertRaisesRegex(RuntimeError, 'ZIP failed'):
                exporter.run()
            status.send.assert_called_once_with('ZIP failed', 'error')
            status.close.assert_called_once()

    def test_material_settings_for_visual_export(self):
        self.write_log()
        calls = []

        class CE:
            def export(self, objects, settings, interactive):
                calls.append(settings.values)

        items = [{'id': key} for key in ('parent:a', 'parent:2')]
        exporter.export_batch(CE(), Settings, [1, 2], items, str(self.root), 'MODEL_GEOMETRY', materials=True)
        self.assertTrue(calls[0]['setIncludeMaterials'])
        self.assertTrue(calls[0]['setCollectTextures'])
        self.assertEqual(calls[0]['setTextureCoordinates'], 'FIRST')

    def test_windows_code_page_preserves_the_next_shape_and_file(self):
        self.write_log()
        filename = 'geometry_Судоверфь.obj'
        (self.root / 'first.obj').rename(self.root / filename)
        data = self.log.read_text(encoding='utf-8').replace('first.obj', filename)
        data = data.replace("'Shape'       OID 'parent:a'", "'Судоверфь' OID 'parent:a'")
        self.log.write_bytes(data.encode('cp1251'))
        with patch('locale.getpreferredencoding', return_value='cp1251'):
            mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'])
        self.assertEqual(Path(mapping['parent:a'][0]).name, filename)
        self.assertEqual(Path(mapping['parent:2'][0]).name, 'second.obj')

    def test_ok_status_with_unknown_asset_is_rejected(self):
        self.log.write_text("Initial shapes:\n0 : OK 'Bus' OID 'bus'\n"
                            "\tCGA Errors:\n\t\ti(): Asset '/missing.ifc': error, using 'builtin:unknownasset'.\n"
                            "\nFiles created:\n", encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'missing/unreadable asset'):
            exporter.batch_file_map(str(self.log), ['bus'])

    def test_placeholder_file_is_skipped_but_valid_object_retained(self):
        self.write_log()
        data = self.log.read_text(encoding='utf-8')
        data = data.replace("OID 'parent:a'\n", "OID 'parent:a'\n\tCGA Errors:\n"
                            "\t\ti(): Asset '/missing.ifc': error, using 'builtin:unknownasset'.\n")
        self.log.write_text(data, encoding='utf-8')
        skipped = []
        mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'], skipped)
        self.assertEqual(set(mapping), {'parent:2'})
        self.assertEqual(skipped[0]['id'], 'parent:a')
        self.assertEqual(skipped[0]['code'], 'missing_asset_placeholder')
        (self.root / 'unlisted.obj').touch()
        with self.assertRaisesRegex(RuntimeError, 'differ from native export log'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'], [])

    def test_missing_object_is_not_silently_omitted(self):
        self.write_log()
        for retry in (None, []):
            with self.subTest(retry=retry):
                with self.assertRaisesRegex(RuntimeError, 'No unambiguous OBJ mapping'):
                    exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2', 'missing'], [], retry)
                self.assertIn(retry, (None, []))

    def test_unlisted_file_blocks_fallback_for_ok_object_without_obj(self):
        self.log.write_text("Initial shapes:\n0 : OK 'Fence' OID 'fence'\nFiles created:\n",
                            encoding='utf-8')
        (self.root / 'unlisted.obj').touch()
        retry = []
        with self.assertRaisesRegex(RuntimeError, 'differ from native export log'):
            exporter.batch_file_map(str(self.log), ['fence'], [], retry)
        self.assertEqual(retry, [])

    def test_ok_object_without_obj_requires_auto_fallback(self):
        self.log.write_text("Initial shapes:\n0 : OK 'Fence' OID 'fence'\nFiles created:\n",
                            encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No unambiguous OBJ mapping.*fence'):
            exporter.batch_file_map(str(self.log), ['fence'])

    def write_lossy_log(self, second_mesh='mesh_2'):
        (self.root / 'geometry_\u0414\u043e\u043c.obj').write_text(
            "# mesh 'mesh_1' from geometry 'mesh_1'\nv 0 0 0\n", encoding='utf-8')
        (self.root / 'geometry_\u0421\u0430\u0434.obj').write_text(
            "# mesh '%s' from geometry '%s'\nv 1 0 0\n" % (second_mesh, second_mesh),
            encoding='utf-8')
        self.log.write_text(
            "Initial shapes:\n0 : OK '???' OID 'parent:a'\n1 : OK '???' OID 'parent:b'\n"
            "Files created:\n"
            "'geometry_???.obj':\n\tInitial shapes:\n\t\t1,\n\tGEOMETRY:\n"
            "\t1 'mesh_2' '' 10\n"
            "'geometry_???.obj':\n\tInitial shapes:\n\t\t0,\n\tGEOMETRY:\n"
            "\t1 'mesh_1' '' 10\n", encoding='utf-8')

    def test_lossy_duplicate_names_resolve_by_meshes_and_oid(self):
        self.write_lossy_log()
        mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:b'])
        self.assertEqual(Path(mapping['parent:a'][0]).name, 'geometry_\u0414\u043e\u043c.obj')
        self.assertEqual(Path(mapping['parent:b'][0]).name, 'geometry_\u0421\u0430\u0434.obj')

    def test_lossy_placeholder_is_not_passed_to_canonical_path(self):
        self.write_lossy_log()
        canonical = exporter.canonical_path
        def windows_canonical(path):
            if '?' in path:
                raise OSError('Windows rejects question marks in canonical paths')
            return canonical(path)
        with patch.object(exporter, 'canonical_path', side_effect=windows_canonical):
            mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:b'])
        self.assertEqual(len(mapping), 2)

    def test_ambiguous_mesh_signatures_are_rejected(self):
        self.write_lossy_log(second_mesh='mesh_1')
        self.log.write_text(self.log.read_text().replace('mesh_2', 'mesh_1'), encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No unique OBJ mesh match'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:b'])

    def test_missing_mesh_signature_is_rejected(self):
        self.write_lossy_log()
        self.log.write_text(self.log.read_text().replace("\t1 'mesh_2' '' 10\n", ''), encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No unique OBJ mesh match'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:b'])

    def test_same_mesh_file_cannot_be_assigned_to_two_objects(self):
        self.write_lossy_log()
        self.log.write_text(self.log.read_text().replace('mesh_2', 'mesh_1'), encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No unique OBJ mesh match'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:b'])

    def test_duplicate_existing_filename_is_still_rejected(self):
        self.write_log()
        self.log.write_text(self.log.read_text().replace('first.obj', 'second.obj'), encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'Duplicate file'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'])

    def test_merged_file_is_rejected_to_prevent_wrong_object_selection(self):
        self.write_log('7, 2,')
        with self.assertRaisesRegex(RuntimeError, 'exactly one start shape'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'])

    def test_unlogged_files_are_rejected(self):
        self.write_log()
        (self.root / 'unlogged.obj').touch()
        with self.assertRaisesRegex(RuntimeError, 'differ from native export log'):
            exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2'])

    def test_native_error_includes_reason_and_log_path(self):
        self.log.write_text("Initial shapes:\n\t0 : ERROR 'Lane' OID 'parent:a'\n"
                            "\t\tGenerate errors:\n\t\t\tNo rule file\n", encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No rule file.*geometry.log'):
            exporter.batch_file_map(str(self.log), ['parent:a'])

    def test_empty_geometry_is_reported_without_losing_valid_objects(self):
        self.write_log()
        contents = self.log.read_text(encoding='utf-8').replace(
            'Initial shapes:\n',
            "Initial shapes:\n\t9 : ERROR 'Empty' OID 'parent:empty'\n"
            "\t\tGenerate errors:\n\t\t\tInternal error: no valid meshes remain in geometry after cleanup\n",
            1)
        self.log.write_text(contents, encoding='utf-8')
        skipped = []
        mapping = exporter.batch_file_map(str(self.log), ['parent:a', 'parent:2', 'parent:empty'], skipped)
        self.assertEqual(set(mapping), {'parent:a', 'parent:2'})
        self.assertEqual(skipped[0]['id'], 'parent:empty')
        self.assertEqual(skipped[0]['code'], 'empty_geometry_after_cleanup')
        self.assertNotIn("OID", skipped[0]['reason'])

    def test_skip_empty_does_not_hide_unrelated_generation_errors(self):
        self.log.write_text("Initial shapes:\n\t0 : ERROR 'Lane' OID 'parent:a'\n"
                            "\t\tGenerate errors:\n\t\t\tNo rule file\n", encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'No rule file'):
            exporter.batch_file_map(str(self.log), ['parent:a'], [])

    def test_all_empty_batch_returns_no_geometry_with_report(self):
        self.log.write_text("Initial shapes:\n\t0 : ERROR 'Empty' OID 'parent:a'\n"
                            "\t\tGenerate errors:\n\t\t\tno valid meshes remain in geometry after cleanup\n",
                            encoding='utf-8')
        skipped = []
        self.assertEqual(exporter.batch_file_map(str(self.log), ['parent:a'], skipped), {})
        self.assertEqual(len(skipped), 1)

    def test_6300_objects_trigger_one_native_export(self):
        class CE:
            def __init__(self):
                self.calls = []

            def export(self, objects, settings, interactive):
                self.calls.append((objects, settings, interactive))

        objects = ['obj-%d' % i for i in range(6300)]
        items = [{'id': oid, 'name': 'Same name'} for oid in objects]
        mapping = {oid: [str(self.root / (oid + '.obj'))] for oid in objects}
        ce = CE()
        with patch.object(exporter, 'batch_file_map', return_value=mapping):
            exporter.export_batch(ce, Settings, objects, items, str(self.root), 'MODEL_GEOMETRY')
        self.assertEqual(len(ce.calls), 1)
        self.assertEqual(len(ce.calls[0][0]), 6300)
        self.assertFalse(ce.calls[0][2])
        values = ce.calls[0][1].values
        self.assertEqual(values['setFileGranularity'], 'START_SHAPE')
        self.assertEqual(values['setTextureCoordinates'], 'NONE')
        self.assertEqual(values['setVertexNormals'], 'NONE')
        self.assertEqual(items[6299]['obj'], mapping['obj-6299'])

    def test_auto_retries_missing_rules_and_ok_models_without_obj_in_one_shape_batch(self):
        class CE:
            def __init__(self):
                self.calls = []

            def export(self, objects, settings, interactive):
                mode = settings.values['setExportGeometry']
                self.calls.append((list(objects), mode))
                root = Path(settings.values['setOutputPath'])
                lines = ['Initial shapes:']
                files = ['Files created:']
                for index, oid in enumerate(objects):
                    if mode == 'MODEL_GEOMETRY' and oid == 'fence':
                        lines.append("%d : OK 'Fence_On_Polygon' OID '%s'" % (index, oid))
                    elif mode == 'MODEL_GEOMETRY' and oid != 'good':
                        reason = 'Unknown rule' if oid == 'cableway' else 'No rule file'
                        lines.extend(["%d : ERROR 'Shape' OID '%s'" % (index, oid),
                                      '\tGenerate errors:', '\t\t' + reason])
                    else:
                        lines.append("%d : OK 'Shape' OID '%s'" % (index, oid))
                        filename = 'geometry_%d.obj' % index
                        (root / filename).touch()
                        files.extend(["'%s':" % filename, '\tInitial shapes:', '\t\t%d,' % index,
                                      '\tGEOMETRY:'])
                (root / 'geometry.log').write_text('\n'.join(lines + files), encoding='utf-8')

        ce = CE()
        items = [{'id': oid, 'name': 'Object', 'kind': 'model'}
                 for oid in ['good', 'lane:a', 'lane:b', 'fence', 'cableway']]
        timings = []
        skipped = exporter.export_batch(ce, Settings, [i['id'] for i in items], items,
                                        str(self.root), 'MODEL_GEOMETRY', allow_shape_fallback=True,
                                        timings=timings)
        self.assertEqual([v['count'] for v in timings], [5, 4])
        self.assertEqual(timings[1]['batch'], 'shape_fallback')
        self.assertTrue(all(v['nativeSeconds'] >= 0 and v['mappingSeconds'] >= 0 for v in timings))
        self.assertEqual(ce.calls, [(['good', 'lane:a', 'lane:b', 'fence', 'cableway'], 'MODEL_GEOMETRY'),
                                    (['lane:a', 'lane:b', 'fence', 'cableway'], 'SHAPE_GEOMETRY')])
        self.assertEqual(skipped, [])
        self.assertEqual(items[0]['kind'], 'model')
        self.assertEqual(items[1]['kind'], 'shape')
        self.assertEqual(items[2]['fallback']['code'], 'no_rule_file_shape_fallback')
        self.assertEqual(items[3]['kind'], 'shape')
        self.assertEqual(items[3]['fallback']['id'], 'fence')
        self.assertEqual(items[3]['fallback']['code'], 'model_missing_obj_shape_fallback')
        self.assertEqual(items[4]['fallback']['code'], 'unknown_rule_shape_fallback')
        self.assertTrue(all('obj' in item for item in items))

    def test_retry_mode_does_not_hide_unrelated_errors(self):
        self.log.write_text("Initial shapes:\n0 : ERROR 'Broken' OID 'x'\n"
                            '\tGenerate errors:\n\t\tUnexpected compiler error\n', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'Unexpected compiler error'):
            exporter.batch_file_map(str(self.log), ['x'], [], [])


if __name__ == '__main__':
    unittest.main()
