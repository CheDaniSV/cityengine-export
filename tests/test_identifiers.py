"""Regression for CityEngine 2025.0 sub-object OIDs, including ':a'."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from export_cityengine import object_id, selected_objects, objects_by_layer, layer_objects, geometry_kind


class CityEngineIDs:
    def getOID(self, obj):
        return obj

    def getSubOID(self, obj):
        # Implementation observed in the installed CityEngine wrapper.
        return None if ':' not in obj else int(obj.split(':')[-1])

    def getName(self, obj):
        return 'Object'

    def isShape(self, obj):
        return obj != 'layer'

    def isStaticModel(self, obj):
        return False

    def getObjectsFrom(self, obj, predicate):
        children = ['parent:a', 'parent:2', 'parent:b'] if obj == 'layer' else []
        return [child for child in children if predicate(child)]


class IdentifierTests(unittest.TestCase):
    def test_shape_and_static_model_share_one_export_root(self):
        class CE(CityEngineIDs):
            def isShape(self, obj):
                return obj.startswith('shape:')
            def isStaticModel(self, obj):
                return obj.startswith('model:')
            def getObjectsFrom(self, obj, predicate):
                if self.isStaticModel(obj) and predicate == self.isShape:
                    return ['shape:' + obj.split(':')[1]]
                if self.isShape(obj) and predicate == self.isStaticModel:
                    return ['model:' + obj.split(':')[1]]
                return []
            def getRuleFile(self, obj):
                raise AssertionError('Static roots must not use shape fallback')
        ce = CE()
        objects, static_ids = {}, set()
        selection = ['%s:%d' % (kind, i) for i in range(41) for kind in ('shape', 'model')]
        wanted = selected_objects(ce, selection, objects, static_ids)
        self.assertEqual(len(wanted), 41)
        self.assertEqual(wanted, static_ids)
        self.assertEqual(set(objects), wanted)
        self.assertTrue(all(geometry_kind(ce, obj, 'auto', obj in static_ids) == 'model'
                            for obj in objects.values()))

    def test_selected_models_survive_empty_layer_query(self):
        class CE(CityEngineIDs):
            def isShape(self, obj):
                return False
            def isStaticModel(self, obj):
                return obj.startswith('bus:')
            def getObjectsFrom(self, obj, predicate):
                return []
            def getLayer(self, obj):
                return 'bus-layer'
            def getRuleFile(self, obj):
                raise AssertionError('Do not query static model rule files')
        ce = CE()
        objects = {}
        selection = ['bus:%d' % i for i in range(82)]
        wanted = selected_objects(ce, selection, objects)
        grouped = objects_by_layer(ce, objects.values())
        exported = layer_objects(ce, 'bus-layer', grouped)
        self.assertEqual(set(exported), wanted)
        self.assertEqual(len(exported), 82)
        self.assertEqual(layer_objects(ce, 'other-layer', grouped), [])
        self.assertTrue(all(geometry_kind(ce, obj, 'auto') == 'model' for obj in exported))
        with self.assertRaises(RuntimeError):
            geometry_kind(ce, exported[0], 'shapes')

    def test_scene_layer_queries_both_object_types_and_deduplicates(self):
        class CE(CityEngineIDs):
            def getObjectsFrom(self, obj, predicate):
                return ['shape', 'shared'] if predicate == self.isShape else ['model', 'shared']
        self.assertEqual(set(layer_objects(CE(), 'mixed-layer')), {'shape', 'model', 'shared'})

    def test_complete_ids_remain_distinct_without_parsing_suffixes(self):
        ce = CityEngineIDs()
        ids = ['parent', 'parent:a', 'parent:b', 'parent:2', 'parent:02']
        self.assertEqual([object_id(ce, oid) for oid in ids], ids)

    def test_selecting_layer_and_child_deduplicates_without_losing_siblings(self):
        selected = selected_objects(CityEngineIDs(), ['layer', 'parent:a'])
        self.assertEqual(selected, {'parent:a', 'parent:b', 'parent:2'})


if __name__ == '__main__':
    unittest.main()
