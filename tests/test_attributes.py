import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from export_cityengine import as_text, json_value, collect_attributes, attribute_filter


class AttributeTests(unittest.TestCase):
    def test_boulevard_coordinates(self):
        from export_cityengine import boulevard_ring
        class CE(object):
            def getRuleFile(self, shape): return '/Khab_City/rules/' + shape + '.cga'
            def getVertices(self, shape): return [2, 10, -5, 6, 8, -9, 10, 4, -7]
        self.assertIsNone(boulevard_ring(CE(), 'Other'))
        self.assertEqual(boulevard_ring(CE(), 'Boulevard_Optional_Lawn'), [[2, 5], [6, 9], [10, 7]])

    def test_graph_3d_uses_actual_children_and_preserves_selection(self):
        from export_cityengine import graph_3d_shapes, split_3d_layer
        class CE(object):
            isGraphSegment, isGraphNode, isShape = 'segment', 'node', 'shape'
            def isGraphLayer(self, layer): return layer == 'roads'
            def getObjectsFrom(self, parent, predicate):
                return {('roads','segment'): ['bridge','road'], ('roads','node'): ['node'],
                        ('bridge','shape'): ['lane:0','side:a'], ('node','shape'): ['junction:2']}[parent,predicate]
            def getAttributeList(self, obj): return ['always_3d']
            def getAttribute(self, obj, key): return 0 if obj == 'road' else 1
            def getOID(self, obj): return obj
        self.assertEqual(graph_3d_shapes(CE(), 'houses'), set())
        marked = graph_3d_shapes(CE(), 'roads')
        self.assertEqual(marked, set(['lane:0','side:a','junction:2']))
        selected = [dict(id=oid, always3d=oid in marked) for oid in ['lane:0','road:0']]
        roads, bridge = split_3d_layer(dict(id='r', name='Roads', objects=selected,
                                            components=dict(model3d='omit', render2d='on')))
        self.assertEqual(roads['objects'], selected[1:])
        self.assertEqual(bridge['objects'], selected[:1])
        self.assertEqual(bridge['components'], dict(model3d='on',render2d='omit'))

    def test_always_3d_is_private_and_independent_of_allowlist(self):
        class CE(object):
            def getAttributeList(self, obj): return ['always_3d', 'card_id']
            def getAttribute(self, obj, key): return obj if key == 'always_3d' else 'C-1'
        for names in (None, [], ['always_3d']):
            for value in (True, 1, 1.0, ' TRUE ', '1', False, 0, 'false', '0', ''):
                item = {'id': 'bridge', 'name': 'Bridge', 'attributes': {}}
                collect_attributes(CE(), value, names, item, 'roads', [])
                self.assertEqual(item['attributes'], {'card_id': 'C-1'})
                self.assertEqual(item.get('always3d', False), value in (True, ' TRUE ', '1'))

    def test_card_audit_reads_stage_and_center_without_models(self):
        import card_audit
        import export_cityengine
        stage = u'\u042d\u0422\u0410\u041f'

        class CE(object):
            def scene(self): return 'scene'
            def getObjectsFrom(self, parent, predicate):
                if predicate == self.isLayer: return ['layer']
                if predicate == self.isShape: return ['house', 'road']
                return []
            def isLayer(self, obj): return obj == 'layer'
            def isShapeLayer(self, obj): return True
            def isShape(self, obj): return True
            def isStaticModel(self, obj): return False
            def getName(self, obj): return obj
            def getOID(self, obj): return obj + '-id'
            def getAttributeList(self, obj): return [stage, 'name', 'building'] if obj == 'house' else []
            def getAttribute(self, obj, key): return {stage: '3', 'name': 'House'}[key]
            def getVertices(self, obj): return [4, 1, -8, 8, 3, -2]

        result = card_audit.audit(CE(), export_cityengine)
        self.assertEqual(result['errors'], [])
        rows = {r['id']: r for r in result['objects']}
        self.assertEqual(rows['house-id'][stage], '3')
        self.assertEqual(rows['house-id']['xz'], [6, -5])
        self.assertNotIn(stage, rows['road-id'])

    def test_cancellation_scoped_to_one_export(self):
        import tempfile
        import shutil
        from export_cityengine import ExportStatus, ExportCancelled
        first, second = ExportStatus(), ExportStatus()
        root = tempfile.mkdtemp()
        try:
            first.staging = root
            with open(os.path.join(root, 'cancel.request'), 'w'):
                pass
            self.assertRaises(ExportCancelled, first.check)
            second.check()
            self.assertRaises(RuntimeError, first.cleanup)
        finally:
            shutil.rmtree(root)

    def test_automatic_and_legacy_selection(self):
        class CE(object):
            def getAttributeList(self, obj):
                return list(obj) + ['broken']

            def getAttribute(self, obj, key):
                return obj[key]

        obj = {'name': 'School', 'image_10': 'images/b.jpg', 'image_2': 'images/a.jpg',
               u'\u041a\u043e\u0434': 0, 'custom': False, 'nested': {'list': [1, 2]}}
        for config in ({'exportAllAttributes': True}, {'exportAllAttributes': True, 'attributes': ['name']},
                       {'exportAllAttributes': False, 'attributes': ['name', 'image_2']}, {'attributes': ['name']}):
            item = {'id': '1', 'name': 'School', 'attributes': {}}
            warnings = []
            collect_attributes(CE(), obj, attribute_filter(config), item, 'schools', warnings)
            self.assertEqual(item['photos'], [['image_2', 'images/a.jpg'], ['image_10', 'images/b.jpg']])
            if config.get('exportAllAttributes'):
                self.assertEqual(item['attributes'], dict((k,v) for k,v in obj.items() if not k.startswith('image_')))
                self.assertEqual([w['code'] for w in warnings], ['attribute_read_failed'])
            else:
                self.assertEqual(item['attributes'], {'name': 'School'})
                self.assertEqual(warnings, [])

    def test_invalid_export_mode(self):
        self.assertRaises(ValueError, attribute_filter, {'exportAllAttributes': 'false'})
        self.assertRaises(ValueError, attribute_filter, {'attributes': 'name'})
        self.assertEqual(attribute_filter({}), [])

    def test_utf8_bytes_and_unicode_preserve_names_and_keys(self):
        name = u'\u0416\u0438\u043b\u043e\u0439 \u0434\u043e\u043c'
        self.assertEqual(as_text(name), name)
        self.assertEqual(as_text(name.encode('utf-8')), name)
        value = json_value({name.encode('utf-8'): [name.encode('utf-8'), name]})
        self.assertEqual(value, {name: [name, name]})
        self.assertEqual(json.loads(json.dumps(value, ensure_ascii=False)), value)

    def test_utf8_attribute_names_and_values(self):
        name = u'\u0438\u043c\u044f'
        value = u'\u0416\u0438\u043b\u043e\u0439'
        class CE(object):
            def getAttributeList(self, obj):
                return [name.encode('utf-8')]
            def getAttribute(self, obj, key):
                return value.encode('utf-8')
        item = {'id': 'id:a', 'name': value, 'attributes': {}}
        warnings = []
        collect_attributes(CE(), object(), [name], item, 'layer', warnings)
        self.assertEqual(item['attributes'], {name: value})
        self.assertEqual(warnings, [])

    @unittest.skipUnless(sys.platform.startswith('java'), 'Requires real Jython')
    def test_wide_jython_strings(self):
        from java.lang import String
        from org.python.core import PyString
        name = u'\u0416\u0438\u043b\u043e\u0439 \u0434\u043e\u043c'
        wide = PyString(String(name))
        with self.assertRaises(UnicodeDecodeError):
            unicode(wide)
        self.assertEqual(as_text(wide), name)
        self.assertEqual(as_text(PyString(String(u'Caf\u00e9'))), u'Caf\u00e9')
        self.assertEqual(json_value({wide: [wide]}), {name: [name]})
        self.assertEqual(json.loads(json.dumps(json_value(wide), ensure_ascii=False)), name)

    def test_native_values(self):
        value = {'name': u'\u0414\u043e\u0440\u043e\u0433\u0430', 'height': 12.5,
                 'values': [None, False, 42, (1, 2)]}
        converted = json_value(value)
        self.assertEqual(json.loads(json.dumps(converted)), converted)

    def test_bad_attribute_keeps_other_attributes(self):
        class CE(object):
            def getAttributeList(self, obj):
                return ['name', 'height']
            def getAttribute(self, obj, name):
                return object() if name == 'name' else 12.5
        item = {'id': 'id:a', 'name': 'Road', 'attributes': {}}
        warnings = []
        collect_attributes(CE(), object(), ['name', 'height'], item, 'roads', warnings)
        self.assertEqual(item['attributes'], {'height': 12.5})
        self.assertEqual(warnings[0]['attribute'], 'name')
        self.assertEqual(warnings[0]['id'], 'id:a')
        json.dumps(warnings)

    def test_nonfinite_and_cycles_rejected(self):
        for value in [float('nan'), float('inf')]:
            with self.assertRaises(ValueError):
                json_value(value)
        value = []
        value.append(value)
        with self.assertRaises(ValueError):
            json_value(value)

    @unittest.skipUnless(sys.platform.startswith('java'), 'Requires real Jython')
    def test_java_values(self):
        from java.lang import String, Boolean, Long, Double, Object
        from java.math import BigDecimal
        from java.util import ArrayList, HashMap
        import jarray
        values = ArrayList()
        values.add(String(u'\u0414\u043e\u0440\u043e\u0433\u0430'))
        values.add(Boolean(False))
        values.add(Long('9223372036854775807'))
        values.add(Double(12.5))
        mapping = HashMap()
        mapping.put('values', values)
        converted = json_value(mapping)
        self.assertEqual(converted['values'], [u'\u0414\u043e\u0440\u043e\u0433\u0430', False, 9223372036854775807, 12.5])
        self.assertEqual(json.loads(json.dumps(converted)), converted)
        self.assertEqual(json_value(jarray.array([1, 2], 'i')), [1, 2])
        self.assertEqual(json_value(BigDecimal('1.234567890123456789')), '1.234567890123456789')
        with self.assertRaises(TypeError):
            json_value(Object())


if __name__ == '__main__':
    unittest.main()
