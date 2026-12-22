from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_package  # QGIS DLL search path on Windows
from processing import Processing
from visuals import draw_tile, merge_shadows, valid_world_shadow
import numpy as np
from shapely import box, union_all


class ProcessingTests(unittest.TestCase):
    def test_limits_and_ordered_refill(self):
        from processing import concurrency
        from threading import Event
        with patch('processing.os.cpu_count', return_value=28):
            self.assertEqual(concurrency(0, 16384), 16)
            self.assertEqual(concurrency(32, 16384), 24)
            self.assertEqual(concurrency(16, 3072), 1)
            p = Processing(dict(workers=2, cache=False), self.output)
        reached = Event()
        def delayed(n):
            if n == 0:
                self.assertTrue(reached.wait(5))
            if n == 5:
                reached.set()
            return n
        try:
            self.assertEqual(list(p.ordered(delayed, range(16))), list(range(16)))
            self.assertEqual(list(p.ordered(int, range(5), [p.buffer_bytes+1]*5)), list(range(5)))
        finally:
            p.close()

    def test_progress_estimates(self):
        import json
        from processing import Progress
        from component_dialog import progress_text
        with patch('processing.perf_counter', side_effect=[0, 0, 5, 10]), patch('builtins.print') as log:
            timings = {}
            phase = Progress('Lot', 10, 16, {'Lot': (12, 35)}, timings)
            phase.update(5)
            data = json.loads(log.call_args.args[0].split(': ', 1)[1])
            self.assertEqual((data['eta'], data['remaining']), (5, 40))
            title, details = progress_text(data)
            self.assertIn('5 / 10', title)
            self.assertIn('00:40', details)
            phase.update(10)
            self.assertEqual(timings['Lot'], (10, 10))

    def test_small_leaf_culling_preserves_samples(self):
        from visuals import paint
        rng = np.random.default_rng(59)
        triangles = rng.uniform(-1, 16, (512, 1, 5)) + rng.uniform(-.45, .45, (512, 3, 5))
        def image(batch):
            canvas = np.zeros((16, 16, 4), dtype=np.uint8)
            depth = np.full((16, 16), -np.inf)
            for i in range(0, len(triangles), batch):
                paint(canvas, depth, triangles[i:i+batch], (45, 99, 23, 255), None)
            return depth
        np.testing.assert_array_equal(image(512), image(1))

    def test_projected_shadow_retries_original_triangles_after_grid_error(self):
        from shapely.errors import GEOSException
        from visuals import projected_shadow
        vertices = np.array([[0., 0., 0.], [1., 0., 0.], [0., 1., 4.]])
        footprint = box(0, 0, 1, 1)

        def overlay(pieces, **kwargs):
            if kwargs.get('grid_size') == .005:
                raise GEOSException('TopologyException: unable to assign free hole to a shell')
            return union_all(pieces)

        with patch('visuals.union_all', side_effect=overlay) as merge:
            shadow = projected_shadow(vertices, footprint, None)
        self.assertEqual(merge.call_count, 2)
        self.assertIs(merge.call_args_list[0].args[0], merge.call_args_list[1].args[0])
        self.assertTrue(shadow.is_valid)
        self.assertGreater(shadow.area, 0)
        self.assertEqual(shadow.intersection(footprint).area, 0)

    def test_collapsed_shadow_after_reprojection(self):
        from shapely import Polygon, MultiPolygon
        square = box(135, 48, 135.001, 48.001)
        collapsed = Polygon([(136, 48), (136, 48), (136, 48.001), (136, 48)])
        fixed = valid_world_shadow(MultiPolygon([square, collapsed]))
        self.assertTrue(fixed.is_valid)
        self.assertTrue(fixed.equals(square))
        with self.assertRaisesRegex(ValueError, 'area change'):
            valid_world_shadow(Polygon([(0, 0), (1, 1), (0, 1), (1, 0)]))

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.output = Path(root.name) / 'test.zip'

    def test_cells_match_whole_across_edges_and_invalidate_locally(self):
        shadows = [box(500+i*40, 508, 530+i*40, 530) for i in range(70)]
        outlines = [box(510+i*40, 510, 518+i*40, 521) for i in range(70)]

        def check():
            p = Processing({}, self.output)
            try:
                result = merge_shadows(shadows, outlines, p)
                expected = union_all(shadows, grid_size=.02).difference(union_all(outlines))
                self.assertTrue(result.is_valid)
                self.assertTrue(result.equals(expected))
                return p.stats
            finally:
                p.close()

        self.assertGreater(check()['shadowCellMisses'], 4)
        shadows.reverse()
        self.assertEqual(check()['spatialShadowsHits'], 1)
        outlines[0] = box(509, 507, 519, 520)
        stats = check()
        self.assertGreater(stats['shadowCellHits'], 0)
        self.assertEqual(stats['shadowCellMisses'], 4)
        self.assertEqual(check()['spatialShadowsHits'], 1)

    def test_tile_processes_share_texture_and_keep_order(self):
        p = Processing(dict(workers=2, processes=2), self.output)
        try:
            texture = np.full((16, 16, 4), 255, np.uint8)
            triangle = np.array([[[0., 0, 0, 0, 0], [130., 0, 0, 1, 0], [0., 130., 0, 0, 1]]])
            parts = [[(triangle, (i, 10, 0, 255), texture)] for i in range(0, 240, 60)]
            actual = list(p.ordered(lambda batch: p.render(draw_tile, batch), parts))
            self.assertEqual(p.rendered, len(parts), p.process_error)
            self.assertEqual(actual, [draw_tile(batch) for batch in parts])
            self.assertEqual(len(p.shared), 1)
            p.release_textures()
            self.assertFalse(p.shared)
        finally:
            p.close()

    def test_empty_shadows_and_overlay_fallback(self):
        from shapely import Polygon
        from shapely.errors import GEOSException
        p = Processing({}, self.output)
        try:
            outlines = [box(i, 1, i+1, 2) for i in range(64)]
            self.assertTrue(merge_shadows([Polygon()]*64, outlines, p).is_empty)
            with patch('visuals.STRtree', side_effect=GEOSException('test')):
                shadows = [box(i, 0, i+1, 2) for i in range(64)]
                self.assertTrue(merge_shadows(shadows, outlines, p).equals(box(0, 0, 64, 1)))
        finally:
            p.close()

    def test_unavailable_processes_fall_back_to_local_render(self):
        p = Processing(dict(workers=2), self.output)
        try:
            with patch('processing.ProcessPoolExecutor', side_effect=OSError('unavailable')):
                self.assertEqual(p.render(draw_tile, []), b'')
            self.assertEqual(p.process_error, 'unavailable')
        finally:
            p.close()
