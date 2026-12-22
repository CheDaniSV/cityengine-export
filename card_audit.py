# -*- coding: utf-8 -*-
"""Read card keys from the active CityEngine scene without generating models."""
from __future__ import print_function

import io
import json
import os
import sys
import traceback


def audit(ce, exporter):
    if not ce.scene():
        raise RuntimeError('Open a scene first.')
    rows = []
    errors = []
    for layer in ce.getObjectsFrom(ce.scene, ce.isLayer):
        if not (ce.isShapeLayer(layer) or ce.isStaticModelLayer(layer) or ce.isGraphLayer(layer)):
            continue
        layer_name = exporter.as_text(ce.getName(layer))
        if layer_name == exporter.CARD_LAYER:
            continue
        for obj in exporter.layer_objects(ce, layer):
            row = dict(layer=layer_name, id=exporter.object_id(ce, obj),
                       object=exporter.as_text(ce.getName(obj)))
            try:
                keys = set(exporter.as_text(k) for k in ce.getAttributeList(obj))
                for key in (u'name', u'ЭТАП', 'card_id'):
                    if key in keys:
                        row[key] = exporter.json_value(ce.getAttribute(obj, key))
                if u'ЭТАП' in row and ce.isShape(obj):
                    vertices = list(ce.getVertices(obj))
                    if vertices:
                        row['xz'] = [round((min(axis) + max(axis)) / 2.0, 2)
                                     for axis in (vertices[0::3], vertices[2::3])]
            except Exception as error:
                errors.append(dict(id=row['id'], reason=exporter.as_text(error)))
            rows.append(row)
    return dict(objects=rows, errors=errors)


def run():
    from scripting import CE
    directory = os.path.dirname(os.path.abspath(globals().get('__file__') or sys._getframe().f_code.co_filename))
    sys.path.insert(0, directory)
    try:
        import export_cityengine as exporter
        folder = os.path.join(directory, 'exports')
        if not os.path.isdir(folder):
            os.makedirs(folder)
        with io.open(os.path.join(folder, 'card-audit.log'), 'w', encoding='utf-8') as log:
            log.write(u'Reading scene\n')
            log.flush()
            try:
                result = audit(CE(), exporter)
                path = os.path.join(folder, 'card-audit.json')
                text = json.dumps(result, ensure_ascii=False, allow_nan=False)
                with io.open(path, 'w', encoding='utf-8') as out:
                    out.write(exporter.as_text(text))
                log.write(u'%d objects, %d errors\n' % (len(result['objects']), len(result['errors'])))
            except Exception:
                log.write(exporter.as_text(traceback.format_exc()))
                raise
        print('Card audit:', path, len(result['objects']), 'objects;', len(result['errors']), 'errors')
    finally:
        sys.path.remove(directory)


if __name__ == '__main__':
    run()
