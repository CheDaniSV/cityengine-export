# -*- coding: utf-8 -*-
"""Run inside CityEngine (Jython 2.7 or Python 3), not from a system terminal."""
from __future__ import print_function

import io
import array
import glob
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time

try:
    text_type = unicode
except NameError:
    text_type = str
try:
    integer_types = (int, long)
    string_types = (basestring,)
except NameError:
    integer_types = (int,)
    string_types = (str,)


def progress(message):
    print(u'[{0}] {1}'.format(time.strftime('%H:%M:%S'), message))
    sys.stdout.flush()


def as_text(value):
    """Preserve Unicode, UTF-8 bytes and CityEngine's wide Jython PyString."""
    if isinstance(value, text_type):
        return value
    if isinstance(value, bytes):
        if sys.platform.startswith('java'):
            # Old Jython permits Java UTF-16 characters inside a Python str.
            # unicode(str) and str.decode() treat them as bytes and fail, e.g.
            # U+0416 is reported as byte 0x16. Go through Java without a codec.
            from java.lang import String
            if any(ord(char) > 255 for char in value):
                return text_type(String(value))
            try:
                return value.decode('utf-8')
            except UnicodeDecodeError:
                # A wide PyString can also contain only Latin-1 characters.
                return text_type(String(value))
        return value.decode('utf-8')
    return text_type(value)


def canonical_path(path):
    """Avoid old Jython ntpath.abspath's Latin-1 encoding of wide strings."""
    path = as_text(path)
    if sys.platform.startswith('java'):
        from java.io import File
        return as_text(File(path).getCanonicalPath())
    return os.path.realpath(path)


# CityEngine's Scripts menu compiles the file with its path and may omit __file__.
ROOT = os.path.dirname(canonical_path(globals().get('__file__') or sys._getframe().f_code.co_filename))


def json_value(value, depth=0):
    """Normalize native/Java attribute values without serializing opaque objects."""
    if depth > 32:
        raise ValueError('Attribute is cyclic or nested more than 32 levels')
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, string_types + (bytes,)):
        return as_text(value)
    if isinstance(value, integer_types):
        return int(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError('Non-finite attribute number')
        return float(value)
    if isinstance(value, dict):
        return dict((as_text(k), json_value(v, depth + 1)) for k, v in value.items())
    if isinstance(value, (list, tuple, array.array)):
        return [json_value(v, depth + 1) for v in value]
    if sys.platform.startswith('java'):
        from java.lang import Boolean, Byte, Short, Integer, Long, Float, Double, CharSequence, Character
        from java.math import BigInteger, BigDecimal
        from java.util import Map, Collection
        if isinstance(value, (CharSequence, Character)):
            return as_text(value)
        if isinstance(value, Boolean):
            return bool(value.booleanValue())
        if isinstance(value, (Byte, Short, Integer, Long, BigInteger)):
            return int(text_type(value))
        if isinstance(value, (Float, Double)):
            return json_value(float(value.doubleValue()), depth + 1)
        if isinstance(value, BigDecimal):
            return text_type(value.toPlainString())  # Preserve decimal precision.
        if isinstance(value, Map):
            return dict((as_text(e.getKey()), json_value(e.getValue(), depth + 1))
                        for e in value.entrySet())
        if isinstance(value, Collection):
            return [json_value(v, depth + 1) for v in value]
        if hasattr(value, 'getClass') and value.getClass().isArray():
            from java.lang.reflect import Array
            return [json_value(Array.get(value, i), depth + 1) for i in range(Array.getLength(value))]
    raise TypeError('Unsupported attribute type: ' + text_type(type(value)))


def attribute_filter(config):
    """None selects the object's own fields. Older configs retain their allowlist."""
    export_all = config.get('exportAllAttributes', False)
    if not isinstance(export_all, bool):
        raise ValueError('exportAllAttributes must be true or false')
    if export_all:
        return None
    names = config.get('attributes', [])
    if not isinstance(names, list) or not all(isinstance(key, string_types) for key in names):
        raise ValueError('attributes must be a list of field names')
    return names


CARD_LAYER = u'Карточки'
BUILDING_FIELDS = ('card_id', 'building', 'building__levels', 'floors', 'height', 'area_m2',
                   'year_built', 'address', 'description', 'name')


def public_building(attributes):
    return dict((key, attributes[key]) for key in BUILDING_FIELDS if key in attributes)


CARD_FIELDS = [
    (u'О комплексе', [
        (u'Сроки_реализации', u'Сроки реализации'), (u'Площадь_ГНС', u'Общая площадь ГНС'),
        (u'Полезная_площадь', u'Полезная площадь'), (u'Жилая_площадь', u'Общая жилая площадь'),
        (u'Общественная_площадь', u'Общественная площадь'), (u'Вместимость', u'Вместимость'),
        (u'Площадь_участка', u'Площадь участка'), (u'Объем_насыпи', u'Объем насыпи'),
        (u'Сроки_засыпки', u'Сроки засыпки'), (u'Общая_площадь', u'Общая площадь'),
        (u'Снятие_ограничений', u'Снятие ограничений'), (u'Этажность', u'Этажность'),
        (u'Парковочные_места', u'Количество м/м'), (u'Этажность_высота', u'Этажность/высота')]),
    (u'Потребности ресурсов', [
        (u'Электроснабжение', u'Электроснабжение'),
        (u'Водоснабжение', u'Водоснабжение и водоотведение (водопотребление)'),
        (u'Теплоснабжение', u'Теплоснабжение')]),
    (u'Участник/инвестор', [(u'Инвестор', u'Участник/инвестор')])]


def read_cards(ce, layers):
    masters = [layer for layer in layers if as_text(ce.getName(layer)) == CARD_LAYER]
    if not masters:
        return {}, layers
    if len(masters) != 1 or not ce.isShapeLayer(masters[0]):
        raise ValueError('Expected a single Cards shape layer')
    cards = {}
    keys = [u'card_id', u'name', u'ЭТАП', u'ПОДЭТАП', u'Название_этапа', u'Название_подэтапа', 'card_order']
    keys.extend(key for _, fields in CARD_FIELDS for key, _ in fields)
    for obj in ce.getObjectsFrom(masters[0], ce.isShape):
        item = dict(id=object_id(ce, obj), name=as_text(ce.getName(obj)), attributes={})
        warnings = []
        collect_attributes(ce, obj, keys, item, CARD_LAYER, warnings)
        a = item['attributes']
        if warnings or any(not isinstance(a.get(k), string_types) or not a[k].strip() for k in keys[:4]):
            raise ValueError('Missing or invalid card attributes: ' + item['id'])
        cid = a['card_id']
        if cid in cards or not re.match(r'^[A-Za-z0-9_-]{1,80}\Z', cid):
            raise ValueError('Invalid or duplicate card_id: ' + cid)
        order = a.get('card_order', '').split(',')
        sections = []
        for title, fields in CARD_FIELDS:
            ordered = sorted(fields, key=lambda pair: order.index(pair[0]) if pair[0] in order else len(order))
            rows = [dict(label=label, value=text_type(a[k])) for k, label in ordered
                    if k in a and a[k] is not None and a[k] != '']
            if rows:
                sections.append(dict(title=title, items=rows))
        cards[cid] = dict(id=cid, name=a['name'], stage=a[u'ЭТАП'], substage=a[u'ПОДЭТАП'],
                          stageName=a.get(u'Название_этапа', ''), substageName=a.get(u'Название_подэтапа', a['name']),
                          sections=sections, photos=item.get('photos', []))
    return cards, [layer for layer in layers if layer is not masters[0]]


def force_3d(value):
    return value == 1 or (isinstance(value, string_types) and value.strip().lower() in ('true', '1'))


def graph_3d_shapes(ce, layer, status=None):
    """Graph attributes are not inherited by the generated start shapes."""
    marked = set()
    if ce.isGraphLayer(layer):
        for predicate in (ce.isGraphSegment, ce.isGraphNode):
            for index, parent in enumerate(ce.getObjectsFrom(layer, predicate)):
                if status and index % 32 == 0:
                    status.check()
                if 'always_3d' not in ce.getAttributeList(parent):
                    continue
                if force_3d(json_value(ce.getAttribute(parent, 'always_3d'))):
                    for shape in ce.getObjectsFrom(parent, ce.isShape):
                        marked.add(object_id(ce, shape))
    return marked


def collect_attributes(ce, obj, names, item, layer_id, warnings):
    available = set(as_text(name) for name in ce.getAttributeList(obj))
    photos = sorted((key for key in available if re.match(r'^image_[1-9][0-9]*$', key)),
                    key=lambda key: (len(key), key))
    fields = available.difference(photos)
    selected = sorted(fields) if names is None else [key for key in names if key in fields]
    for key in ('card_id', 'always_3d'):
        if key in fields and key not in selected:
            selected.append(key)
    for name in selected + photos:
        try:
            value = ce.getAttribute(obj, name)
        except Exception as error:
            warnings.append({'id': item['id'], 'name': item['name'], 'layerId': layer_id,
                             'attribute': name, 'code': 'attribute_read_failed', 'reason': as_text(error)})
            continue
        try:
            converted = json_value(value)
            json.dumps(converted, ensure_ascii=False, allow_nan=False)
            if name == 'always_3d':
                if force_3d(converted):
                    item['always3d'] = True
            elif name in photos:
                if converted is not None and converted != '':
                    item.setdefault('photos', []).append([name, converted])
            else:
                item['attributes'][name] = converted
        except (TypeError, ValueError, OverflowError) as error:
            warning = {'id': item['id'], 'name': item['name'], 'layerId': layer_id,
                       'attribute': name, 'code': 'unsupported_attribute_value', 'reason': text_type(error)}
            warnings.append(warning)
            print(u'WARNING: attribute {0} omitted for {1} ({2}): {3}'.format(
                name, item['name'], item['id'], text_type(error)))


def load_config():
    with io.open(os.path.join(ROOT, 'export_config.json'), encoding='utf-8-sig') as f:
        return json.load(f)


def runtime(config):
    if config.get('osgeoRoot'):
        candidates = [config['osgeoRoot']]
    else:
        candidates = [
            os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'OSGeo4W'),
            os.path.join(os.environ.get('USERPROFILE', ''), 'AppData', 'Local', 'Programs', 'OSGeo4W'),
            r'C:\OSGeo4W']
        program_files = os.environ.get('ProgramW6432') or os.environ.get('ProgramFiles', r'C:\Program Files')
        standalone = glob.glob(os.path.join(program_files, 'QGIS *'))
        candidates.extend(sorted(standalone, reverse=True, key=lambda path: tuple(
            int(part) for part in re.findall(r'\d+', os.path.basename(path)))))
    root = next((p for p in candidates if os.path.isfile(os.path.join(p, 'bin', 'python.exe'))), None)
    if not root:
        raise RuntimeError('QGIS/OSGeo4W Python not found. Set osgeoRoot in export_config.json.')
    exe = os.path.join(root, 'bin', 'python.exe')
    apps = os.path.join(root, 'apps')
    homes = sorted([os.path.join(apps, n) for n in os.listdir(apps)
                    if n.startswith('Python') and os.path.isdir(os.path.join(apps, n))])
    if not os.path.isfile(exe) or not homes:
        raise RuntimeError('QGIS/OSGeo4W Python not found. Set osgeoRoot in export_config.json.')
    env = dict(os.environ)
    env['PYTHONHOME'] = homes[-1]
    env.pop('PYTHONPATH', None)
    env['PYTHONNOUSERSITE'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PATH'] = os.path.join(root, 'bin') + os.pathsep + env.get('PATH', '')
    env['PROJ_DATA'] = os.path.join(root, 'share', 'proj')
    env['GDAL_DATA'] = os.path.join(root, 'share', 'gdal')
    return exe, env


class ExportCancelled(Exception):
    pass


class ExportStatus(object):
    """Keep the UI responsive even while a blocking CityEngine export is running."""
    process = None
    staging = None
    keep = False

    def check(self):
        if self.staging and os.path.isfile(os.path.join(self.staging, 'cancel.request')):
            raise ExportCancelled()

    def cleanup(self):
        if self.keep or not self.staging:
            return
        import shutil
        resolved = os.path.normcase(canonical_path(self.staging))
        if os.path.dirname(resolved) != os.path.normcase(canonical_path(os.path.join(ROOT, 'exports'))):
            raise RuntimeError('Refusing to remove intermediate directory outside exports: ' + self.staging)
        shutil.rmtree(self.staging)

    def start(self, exe, env):
        self.process = subprocess.Popen([exe, '-u', os.path.join(ROOT, 'component_dialog.py'), '--progress',
                                         os.path.join(self.staging, 'cancel.request')],
                                        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        if self.process.stdout.readline().strip() != b'ready':
            raise RuntimeError('Could not open the export progress window.')

    def send(self, message, state='working'):
        if self.process is None:
            return
        try:
            line = json.dumps([state, message], ensure_ascii=True)
            self.process.stdin.write((line + '\n').encode('ascii'))
            self.process.stdin.flush()
        except (IOError, OSError):
            progress('Progress window unavailable. Check the console for the final export status.')

    def close(self):
        if self.process is not None:
            try:
                self.process.stdin.close()
            except (IOError, OSError):
                pass
            self.process.stdout.close()


def worker(exe, env, args, status=None):
    if '--job' in args:
        log_path = os.path.join(os.path.dirname(args[args.index('--job') + 1]), 'build.log')
        with io.open(log_path, 'w', encoding='utf-8') as log:
            return run_builder(exe, env, args, status, log)
    return run_builder(exe, env, args, status, None)


def run_builder(exe, env, args, status, log):
    # No shell: paths, spaces and Cyrillic are passed as separate arguments.
    process = subprocess.Popen([exe, '-u', os.path.join(ROOT, 'build_package.py')] + args,
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    last = u''
    for line in iter(process.stdout.readline, b''):
        text = line.decode('utf-8', 'replace').rstrip()
        if text:
            last = text
        if log:
            log.write(text + u'\n')
            log.flush()
        print(text)
        sys.stdout.flush()
        if status:
            if text.startswith('Progress: '):
                status.send(json.loads(text[10:]), 'progress')
            elif text.startswith('Stage: '):
                status.send(text[7:])
            elif text.startswith('Processing '):
                status.send(u'Обработка слоя «' + text[11:].rsplit(': ', 1)[0] + u'»')
            elif text.startswith('2D tiles: '):
                status.send(u'2D-рендер · тайлы ' + text[10:])
            elif text.startswith('ZIP written.'):
                status.send(u'Проверка целостности ZIP')
            elif text.startswith('ZIP integrity OK.'):
                status.send(u'Сохранение проверенного ZIP', 'saving')
    process.stdout.close()
    code = process.wait()
    if code == 20 and status:
        raise ExportCancelled()
    if code:
        message = u'Сборка остановлена (код {0}).\n{1}'.format(code, last[:900])
        if log:
            message += u'\n\nЖурнал сборки\n' + as_text(log.name)
        raise RuntimeError(message)


def object_id(ce, obj):
    value = ce.getOID(obj)
    if not value:
        raise RuntimeError('Object has no CityEngine OID: ' + as_text(ce.getName(obj)))
    # getOID already includes the full sub-object suffix. Treat it as opaque:
    # CityEngine 2025.0 getSubOID attempts int(suffix), which fails for ':a'.
    # Appending getSubOID would also duplicate numeric suffixes (':2:2').
    return as_text(value)


def export_roots(ce, obj, static_root_ids=None):
    # Native OBJ logs identify a static model by its associated start shape.
    if ce.isStaticModel(obj):
        roots = ce.getObjectsFrom(obj, ce.isShape)
        if roots:
            if static_root_ids is not None:
                static_root_ids.update(object_id(ce, root) for root in roots)
            return roots
    return [obj]


def selected_objects(ce, selection, objects_by_id=None, static_root_ids=None):
    found = set()
    for selection_index, selected in enumerate(selection):
        number = selection_index + 1
        if number == 1 or number % 100 == 0:
            progress('Reading selection: %d / %d entries; %d object IDs found' %
                     (number, len(selection), len(found)))
        candidates = []
        for predicate in (ce.isShape, ce.isStaticModel):
            if predicate(selected):
                candidates.append(selected)
            candidates.extend(ce.getObjectsFrom(selected, predicate))
        for candidate in candidates:
            for obj in export_roots(ce, candidate, static_root_ids):
                oid = object_id(ce, obj)
                found.add(oid)
                if objects_by_id is not None:
                    objects_by_id[oid] = obj
    progress('Selection ready: %d unique objects' % len(found))
    return found


def objects_by_layer(ce, objects):
    grouped = {}
    for obj in objects:
        layer = ce.getLayer(obj)
        if layer is None:
            raise RuntimeError('Cannot determine layer for selected object: ' + object_id(ce, obj))
        grouped.setdefault(object_id(ce, layer), []).append(obj)
    return grouped


def layer_objects(ce, layer, selected_by_layer=None, static_root_ids=None):
    if selected_by_layer is not None:
        return selected_by_layer.get(object_id(ce, layer), [])
    found = {}
    for predicate in (ce.isShape, ce.isStaticModel):
        for obj in ce.getObjectsFrom(layer, predicate):
            for root in export_roots(ce, obj, static_root_ids):
                found[object_id(ce, root)] = root
    return list(found.values())


def geometry_kind(ce, obj, mode, static_root=False):
    return geometry_and_batch(ce, obj, mode, static_root)[0]


def geometry_and_batch(ce, obj, mode, static_root):
    if static_root or ce.isStaticModel(obj):
        if mode == 'shapes':
            raise RuntimeError('Static models require auto/models mode, not shapes.')
        return 'model', 'static'
    kind = 'shape' if mode == 'shapes' or (mode == 'auto' and not ce.getRuleFile(obj)) else 'model'
    return kind, kind


def obj_settings(settings_class, directory, geometry):
    settings = settings_class()
    settings.setOutputPath(directory)
    settings.setBaseName('geometry')
    settings.setExportGeometry(geometry)
    settings.setGlobalOffset([0, 0, 0])
    settings.setLocalOffset('NONE')
    settings.setTerrainLayers(settings.TERRAIN_NONE)
    settings.setTriangulateMeshes(True)
    settings.setFacesWithHoles('TRIANGULATE_FACES_WITH_HOLES')
    settings.setIncludeMaterials(False)
    settings.setCollectTextures(False)
    settings.setCreateTextureAtlases(False)
    settings.setTextureCoordinates('NONE')
    settings.setVertexNormals('NONE')
    settings.setVertexPrecision(0.001)
    settings.setWriteLog(True)
    return settings


def export_obj(ce, settings_class, obj, directory, geometry):
    settings = obj_settings(settings_class, directory, geometry)
    ce.export([obj], settings, False)
    paths = []
    for folder, _, names in os.walk(directory):
        paths.extend(os.path.join(as_text(folder), as_text(n))
                     for n in names if n.lower().endswith('.obj'))
    if not paths:
        raise RuntimeError('No OBJ produced for ' + as_text(ce.getName(obj)))
    return sorted(paths)


def read_native_log(log_path):
    with open(log_path, 'rb') as source:
        raw_log = source.read()
    try:
        return raw_log.decode('utf-8-sig')
    except UnicodeDecodeError:
        # CityEngine also writes logs in the Windows code page. Jython's UTF-8
        # replacement decoder can drop the rest of a line after invalid bytes.
        if sys.platform.startswith('java'):
            from java.lang import System
            encoding = System.getProperty('native.encoding') or System.getProperty('file.encoding')
        else:
            import locale
            encoding = locale.getpreferredencoding(False)
        try:
            return raw_log.decode(encoding or 'latin-1')
        except (UnicodeDecodeError, LookupError):
            # Keep the ASCII log structure for mesh matching if the code page is unknown.
            return raw_log.decode('latin-1')


def batch_file_map(log_path, expected_ids, skipped=None, retry_shapes=None):
    """Use native log OIDs, never output filename order or non-unique names.

    The text layout is verified against CityEngine 2025.0 export logs.
    Refuse incomplete, merged or unknown mappings rather than mislabel polygons.
    """
    progress('Reading native export log: ' + log_path)
    lines = read_native_log(log_path).split('\n')
    initial = {}
    successful_names = {}
    unavailable_rules = (
        ('no rule file', 'no_rule_file_shape_fallback'),
        ('unknown rule', 'unknown_rule_shape_fallback'),
    )
    empty_ids = set()
    placeholder_ids = set()
    expected = set(expected_ids)
    file_records = []
    section = None
    current_file = None
    collecting = False
    for line_index, line in enumerate(lines):
        if line_index and line_index % 10000 == 0:
            progress('Parsing export log: %d / %d lines' % (line_index, len(lines)))
        stripped = line.strip()
        if stripped == 'Files created:':
            section = 'files'
            continue
        if stripped == 'Initial shapes:' and section != 'files':
            section = 'initial'
            continue
        if section == 'initial':
            match = re.match(r"^\s*(\d+)\s*:\s*(.*?)\s+'(.*)'\s+OID\s+'([^']+)'\s*$", line)
            if match:
                index, status, name, oid = match.groups()
                for following in lines[line_index + 1:]:
                    if re.match(r'^\s*\d+\s*:', following) or not following.strip():
                        break
                    if not following[0].isspace():
                        break
                    if 'builtin:unknownasset' in following.lower():
                        if skipped is None or oid not in expected:
                            raise RuntimeError('CityEngine substituted a missing/unreadable asset with '
                                               'builtin:unknownasset for OID ' + oid + '. Log: ' + log_path)
                        if oid not in placeholder_ids:
                            skipped.append({'id': oid, 'name': name, 'code': 'missing_asset_placeholder',
                                            'reason': following.strip()})
                        placeholder_ids.add(oid)
                if status.strip() == 'OK':
                    successful_names[oid] = name
                else:
                    details = []
                    for following in lines[line_index + 1:]:
                        if not following.strip() or re.match(r'^\s*\d+\s*:', following):
                            break
                        if not following[0].isspace():
                            break
                        details.append(following.strip())
                    detail = ' '.join(details)
                    empty_reason = 'no valid meshes remain in geometry after cleanup'
                    error_lines = [s.lower() for s in details if s != 'Generate errors:']
                    fallback_code = next((code for reason, code in unavailable_rules
                                          if error_lines and all(reason in s for s in error_lines)), None)
                    if (skipped is not None and oid in expected and error_lines and
                            all(empty_reason in s for s in error_lines)):
                        empty_ids.add(oid)
                        skipped.append({'id': oid, 'name': name,
                                        'code': 'empty_geometry_after_cleanup', 'reason': detail})
                    elif retry_shapes is not None and oid in expected and fallback_code:
                        empty_ids.add(oid)
                        retry_shapes.append({'id': oid, 'name': name, 'code': fallback_code,
                                             'reason': detail})
                    else:
                        raise RuntimeError('CityEngine export failed for ' + oid + ': ' + status +
                                           '. ' + detail + '. Log: ' + log_path)
                if index in initial:
                    raise RuntimeError('Duplicate shape index in native export log')
                initial[index] = oid
        elif section == 'files':
            match = re.match(r"^\s*'(.+)':\s*$", line)
            if match:
                filename = match.group(1)
                current_file = None
                collecting = False
                if filename.lower().endswith('.obj'):
                    # The native text log can replace Cyrillic with '?', making
                    # distinct filenames look identical. Keep each file record.
                    current_file = {'filename': filename, 'indices': [], 'meshes': []}
                    file_records.append(current_file)
                continue
            if stripped == 'Initial shapes:':
                collecting = current_file is not None
                continue
            if collecting:
                if re.match(r'^[\d,\s]+$', stripped) and stripped:
                    current_file['indices'].extend(re.findall(r'\d+', stripped))
                elif stripped:
                    collecting = False
            if current_file is not None:
                mesh = re.match(r"^\s*\d+\s+'([^']*)'\s+'[^']*'\s+\d+\s*$", line)
                if mesh:
                    current_file['meshes'].append(mesh.group(1))
    result = dict((oid, []) for oid in expected - empty_ids - placeholder_ids)
    ignored_paths = set()
    root = os.path.normcase(canonical_path(os.path.dirname(log_path)))
    progress('Matching %d OBJ records to object IDs' % len(file_records))
    paths = resolve_log_files(file_records, root, log_path)
    for record, path in zip(file_records, paths):
        filename, indices = record['filename'], record['indices']
        if len(set(indices)) != 1 or indices[0] not in initial:
            raise RuntimeError('OBJ does not identify exactly one start shape: ' + filename)
        oid = initial[indices[0]]
        if oid not in expected:
            raise RuntimeError('Unexpected exported object ID: ' + oid)
        if oid in placeholder_ids:
            ignored_paths.add(os.path.normcase(path))
            continue
        if oid in empty_ids:
            raise RuntimeError('Unexpected OBJ for a failed object: ' + oid)
        result[oid].append(path)
    # Unlisted files must fail before retrying shapes reported OK without an OBJ.
    actual = set()
    for folder, _, names in os.walk(root):
        actual.update(os.path.normcase(canonical_path(os.path.join(as_text(folder), as_text(n))))
                      for n in names if n.lower().endswith('.obj'))
    mapped = set(os.path.normcase(p) for paths in result.values() for p in paths)
    if actual != mapped | ignored_paths:
        raise RuntimeError('OBJ files differ from native export log: ' + log_path)
    missing = sorted(oid for oid, paths in result.items() if not paths)
    if retry_shapes is not None and section == 'files':
        for oid in missing:
            if oid in successful_names:
                retry_shapes.append({'id': oid, 'name': successful_names[oid],
                                     'code': 'model_missing_obj_shape_fallback',
                                     'reason': 'CityEngine reported OK without an OBJ for this start shape.'})
                del result[oid]
        missing = [oid for oid in missing if oid in result]
    if missing:
        raise RuntimeError('No unambiguous OBJ mapping for %d objects (first: %s). Log: %s' %
                           (len(missing), missing[0], log_path))
    progress('File mapping ready: %d objects' % len(result))
    return result


def resolve_log_files(records, root, log_path):
    """Recover lossy native filenames only from an exact, unique mesh signature."""
    paths = []
    missing = []
    used = set()
    for record in records:
        # A lossy native filename may contain '?' (illegal on Windows).
        # Java getCanonicalPath can throw for it, so first do a purely lexical
        # containment check and test existence without canonicalizing the name.
        path = os.path.normpath(os.path.join(root, record['filename']))
        if not os.path.normcase(path).startswith(root + os.sep):
            raise RuntimeError('Invalid OBJ path in export log: ' + record['filename'])
        if os.path.isfile(path):
            path = canonical_path(path)
            if not os.path.normcase(path).startswith(root + os.sep):
                raise RuntimeError('Invalid OBJ path in export log: ' + record['filename'])
            key = os.path.normcase(path)
            if key in used:
                raise RuntimeError('Duplicate file in native export log: ' + record['filename'])
            used.add(key)
            paths.append(path)
        else:
            missing.append(len(paths))
            paths.append(None)
    if not missing:
        return paths
    progress('Recovering %d log filenames: reading OBJ mesh signatures' % len(missing))
    signatures = {}
    scanned = 0
    for folder, _, names in os.walk(root):
        for name in names:
            path = canonical_path(os.path.join(as_text(folder), as_text(name)))
            if not name.lower().endswith('.obj') or os.path.normcase(path) in used:
                continue
            meshes = []
            with io.open(path, encoding='utf-8-sig', errors='replace') as source:
                for line in source:
                    match = re.match(r"^# mesh '(.+)' from geometry '", line)
                    if match:
                        meshes.append(match.group(1))
            if meshes:
                signatures.setdefault(tuple(sorted(meshes)), []).append(path)
            scanned += 1
            if scanned % 100 == 0:
                progress('Read mesh signatures from %d OBJ files' % scanned)
    for index in missing:
        record = records[index]
        signature = tuple(sorted(record['meshes']))
        candidates = signatures.get(signature, []) if signature else []
        if len(candidates) != 1 or os.path.normcase(candidates[0]) in used:
            raise RuntimeError('No unique OBJ mesh match for native log filename: ' +
                               record['filename'] + '. Log: ' + log_path)
        paths[index] = candidates[0]
        used.add(os.path.normcase(paths[index]))
    progress('Recovered %d native log filenames by unique OBJ mesh signatures.' % len(missing))
    return paths


def export_batch(ce, settings_class, objects, items, directory, geometry, allow_shape_fallback=False,
                 materials=False, timings=None, status=None):
    settings = obj_settings(settings_class, directory, geometry)
    if materials:
        settings.setIncludeMaterials(True)
        settings.setCollectTextures(True)
        settings.setTextureCoordinates('FIRST')
        settings.setTexcoordPrecision(0.00000001)
    # Native exporter handles all objects in one operation, producing a file per
    # start shape. IDs come from geometry.log, not names or assumed sort order.
    settings.setFileGranularity('START_SHAPE')
    progress('CityEngine native export started: %d objects (%s). This call may take several minutes; '
             'the next message appears when CityEngine returns.' % (len(objects), geometry))
    started = time.time()
    if status:
        status.check()
    ce.export(objects, settings, False)
    if status:
        status.check()
    returned = time.time()
    progress('CityEngine native export returned after %.1f s; checking files' % (returned - started))
    skipped = []
    retry_shapes = [] if allow_shape_fallback and geometry == 'MODEL_GEOMETRY' else None
    mapping = batch_file_map(os.path.join(directory, 'geometry.log'),
                             [item['id'] for item in items], skipped, retry_shapes)
    if timings is not None:
        timings.append(dict(batch=as_text(os.path.basename(directory)), geometry=geometry,
                            count=len(objects), nativeSeconds=round(returned - started, 3),
                            mappingSeconds=round(time.time() - returned, 3)))
    for item in items:
        if item['id'] in mapping:
            item['obj'] = mapping[item['id']]
    if retry_shapes:
        retry_by_id = dict((item['id'], item) for item in retry_shapes)
        retry_pairs = [(obj, item) for obj, item in zip(objects, items) if item['id'] in retry_by_id]
        retry_directory = os.path.join(directory, 'shape_fallback')
        os.makedirs(retry_directory)
        print('WARNING: %d models produced no OBJ; exporting their start shapes in one batch.' % len(retry_pairs))
        skipped.extend(export_batch(ce, settings_class, [p[0] for p in retry_pairs],
                                    [p[1] for p in retry_pairs], retry_directory, 'SHAPE_GEOMETRY',
                                    materials=materials, timings=timings, status=status))
        for obj, item in retry_pairs:
            if 'obj' in item:
                item['kind'] = 'shape'
                item['fallback'] = retry_by_id[item['id']]
    return skipped


def export_shp(ce, settings_class, obj, path):
    settings = settings_class()
    settings.setFilename(path)
    settings.set3DOptions('NONE')
    ce.export([obj], settings, False)
    if not os.path.isfile(path):
        raise RuntimeError('No SHP produced for ' + as_text(ce.getName(obj)))


def export_terrain_basemap(ce, settings_class, config, staging, crs):
    if not config or 'terrainLayer' not in config:
        return config
    name = as_text(config['terrainLayer'])
    layers = [layer for layer in ce.getObjectsFrom(ce.scene, ce.isMapLayer)
              if as_text(ce.getName(layer)) == name]
    if len(layers) != 1:
        raise RuntimeError('Basemap needs exactly one map layer named: ' + name)
    directory = os.path.join(staging, 'terrain_basemap')
    os.makedirs(directory)
    settings = obj_settings(settings_class, directory, 'MODEL_GEOMETRY')
    settings.setTerrainLayers('TERRAIN_ALL_SELECTED')
    settings.setTerrainMeshResolution([512, 512])
    settings.setSimplifyTerrainMeshes(False)
    settings.setFileGranularity('MEMORY_BUDGET')
    settings.setMemoryBudget(0)
    settings.setIncludeMaterials(True)
    settings.setCollectTextures(True)
    settings.setTextureCoordinates('FIRST')
    settings.setTexcoordPrecision(0.00000001)
    progress(u'Exporting terrain basemap with texture: {0}'.format(name))
    ce.export(layers, settings, False)
    paths = []
    for folder, _, names in os.walk(directory):
        paths.extend(os.path.join(as_text(folder), as_text(filename)) for filename in names
                     if filename.lower().endswith('.obj'))
    if len(paths) != 1:
        raise RuntimeError('Terrain basemap requires one OBJ; got %d. Files: %s' % (len(paths), directory))
    progress('Terrain texture exported; GDAL will prepare it during ZIP build')
    return {'terrainObj': paths[0], 'sourceCrs': as_text(crs), 'layerName': name,
            'includeGeoTiff': config.get('includeGeoTiff', False),
            'maxSize': config.get('maxSize', 4096), 'attribution': config.get('attribution', '')}


def boulevard_ring(ce, obj):
    """Only take the start shape of the known boulevard rules, never all Lots."""
    rule = as_text(ce.getRuleFile(obj) or '').replace('\\', '/').split('/')[-1]
    if rule not in ('Boulevard_Optional_Lawn.cga', 'Boulevard_From_Shape.cga'):
        return None
    try:
        points = list(ce.getVertices(obj))
    except Exception as error:
        progress('Cannot read boulevard start shape; using model outline: ' + as_text(error))
        return None
    if len(points) >= 9 and len(points) % 3 == 0:
        return [[float(x), -float(z)] for x, z in zip(points[::3], points[2::3])]


def shadow_height(ce, obj):
    # Optional fallback for planar start shapes, independent of the card attributes.
    for key in ('height', '/ce/rule/towerHeight', '/ce/rule/height', '/ce/rule/roofHeight'):
        try:
            value = float(ce.getAttribute(obj, key))
            if value > 0 and not math.isinf(value):
                return value
        except Exception:
            continue
    return None


def component_options(config, identifier, name):
    states = dict(geometry='on', shadows='omit', render2d='omit', model3d='omit')
    overrides = config.get('layerComponents', {})
    for options in (config.get('components', {}), overrides.get(name, {}), overrides.get(identifier, {})):
        for key, state in options.items():
            if key not in states or state not in ('on', 'hidden', 'omit'):
                raise ValueError('Invalid component setting: ' + key)
            states[key] = state
    return states


def split_3d_layer(entry):
    """Split before rasterization so a tagged object never leaves a flat copy."""
    regular, models = [], []
    for item in entry['objects']:
        (models if item.get('always3d') else regular).append(item)
    if not models:
        return [entry]
    states = dict(entry['components'], render2d='omit', model3d='on')
    extra = dict(entry, id=entry['id'] + '-always-3d', name=entry['name'] + u' — 3D',
                 objects=models, components=states)
    return [dict(entry, objects=regular), extra] if regular else [extra]


def run():
    status = ExportStatus()
    try:
        output = run_export(status)
        if output:
            status.send(output, 'done')
        return output
    except ExportCancelled:
        message = u'Предыдущий ZIP не изменён.'
        try:
            status.cleanup()
        except (OSError, IOError, RuntimeError) as error:
            message += u' Не удалось удалить временные файлы: ' + as_text(error)
        progress('Export cancelled. ' + message)
        status.send(message, 'cancelled')
        return None
    except BaseException as error:
        status.send(as_text(error), 'error')
        raise
    finally:
        status.close()


def run_export(status):
    output_dir = os.path.join(ROOT, 'exports')
    output = os.path.join(output_dir, 'citymap-' + time.strftime('%Y-%m-%d') + '.zip')
    if sys.platform.startswith('java'):
        from scripting import CE, OBJExportModelSettings, SHPExportShapeSettings
    else:
        from cityengine import CE, OBJExportModelSettings, SHPExportShapeSettings
    config = load_config()
    attribute_names = attribute_filter(config)
    if config['scope'] not in ('selection', 'scene'):
        raise ValueError('scope must be selection or scene')
    if config['geometryMode'] not in ('auto', 'shapes', 'models'):
        raise ValueError('geometryMode must be auto, shapes or models')
    exe, env = runtime(config)
    progress('Checking QGIS processing environment...')
    worker(exe, env, ['--check'])
    progress('QGIS check complete. Export continues: reading CityEngine scene and selection...')
    ce = CE()
    scene = ce.scene()
    if not scene:
        raise RuntimeError('Open a scene first.')
    coord = ce.getSceneCoordSystem()
    crs = config.get('sourceCrs') or (coord[0] if coord else None)
    if not crs:
        raise RuntimeError('Scene has no georeferenced CRS. Set it correctly before exporting.')
    selection = ce.selection()
    if config['scope'] == 'selection' and not selection:
        raise RuntimeError('Select objects or layers, or set scope to scene in export_config.json.')
    selection_started = time.time()
    selected_by_id = {}
    static_root_ids = set()
    wanted = selected_objects(ce, selection, selected_by_id, static_root_ids) if config['scope'] == 'selection' else None
    selected_by_layer = objects_by_layer(ce, selected_by_id.values()) if wanted is not None else None
    stages = dict(selectionSeconds=round(time.time() - selection_started, 3),
                  batches=[], metadataSeconds=0., shadowHeightSeconds=0.)
    job = {'scene': as_text(scene), 'sourceCrs': as_text(crs), 'layers': [], 'skippedLayers': [], 'skippedObjects': [],
           'attributeWarnings': [], 'projectRoot': os.path.dirname(os.path.dirname(ROOT)),
           'geometryMode': config['geometryMode'], 'scope': config['scope'],
           'simplifyMeters': config['simplifyMeters'], 'calibration': None,
           'basemap': config.get('basemap')}
    if not os.path.isdir(output_dir):
        try:
            os.makedirs(output_dir)
        except OSError:
            if not os.path.isdir(output_dir):
                raise
    layers = list(ce.getObjectsFrom(ce.scene, ce.isLayer))
    cards, layers = read_cards(ce, layers)
    if cards:
        job['cards'] = list(cards.values())
    if selected_by_layer is not None:
        for layer in ce.getObjectsFrom(ce.scene, ce.isLayer):
            if as_text(ce.getName(layer)) == CARD_LAYER:
                wanted.difference_update(object_id(ce, obj) for obj in selected_by_layer.get(object_id(ce, layer), []))
    choices = []
    for layer in layers:
        identifier = object_id(ce, layer)
        if selected_by_layer is not None:
            if identifier not in selected_by_layer:
                continue
        elif not (ce.isStaticModelLayer(layer) or ce.isShapeLayer(layer) or ce.isGraphLayer(layer)):
            continue
        name = as_text(ce.getName(layer))
        options = dict(percent=100, errorCm=5)
        options.update(config.get('modelSimplification', {}))
        overrides = config.get('layerSimplification', {})
        options.update(overrides.get(name, {}))
        options.update(overrides.get(identifier, {}))
        zooms = config.get('layerMaxZoom2d', {})
        zoom = zooms.get(identifier, zooms.get(name, config.get('maxZoom2d', 20)))
        choices.append(dict(id=identifier, name=name, states=component_options(config, identifier, name),
                            simplification=options, maxZoom2d=zoom))
    if choices and config.get('showComponentDialog'):
        choices[0]['presetRoot'] = job['projectRoot']
        choices[0]['scene'] = job['scene']
        choices[0]['parallelism'] = config.get('workers', 0)
        fd, path = tempfile.mkstemp(suffix='.json', dir=output_dir)
        os.close(fd)
        try:
            with io.open(path, 'w', encoding='utf-8') as stream:
                stream.write(json.dumps(choices, ensure_ascii=False))
            worker(exe, env, ['--components', path])
            with io.open(path, encoding='utf-8') as stream:
                choices = json.load(stream)
            if choices is None:
                progress('Export cancelled. Previous ZIP is unchanged.')
                return
            parallelism = choices[0].pop('parallelism', 0)
            if parallelism != config.get('workers', 0):
                config['workers'] = config['processes'] = parallelism
        finally:
            os.unlink(path)
    staging = status.staging = tempfile.mkdtemp(prefix='citymap-', dir=output_dir)
    status.keep = config.get('keepIntermediate', False)
    if config.get('showProgressDialog', config.get('showComponentDialog', True)):
        status.start(exe, env)
    settings_by_id = dict((row['id'], row) for row in choices)
    positions = dict((row['id'], i) for i, row in enumerate(choices))
    layers.sort(key=lambda layer: positions.get(object_id(ce, layer), len(choices)))
    export_started = time.time()
    job['workers'] = config.get('workers', 0)
    job['processes'] = config.get('processes', 0)
    job['cityEngineStages'] = stages
    job['cache'] = config.get('cache', True)
    progress('Intermediate files (kept on failure): ' + staging)
    status.send(u'Подготовка подложки')
    status.check()
    job['basemap'] = export_terrain_basemap(ce, OBJExportModelSettings, config.get('basemap'), staging, crs)
    stages['terrainSeconds'] = round(time.time() - export_started, 3)
    calibration_object = None
    count = 0
    progress('Reading scene layer list...')
    progress('Scene contains %d layers' % len(layers))
    for layer_number, layer in enumerate(layers):
        status.check()
        progress(u'Layer {0}/{1}: {2}; reading objects...'.format(
            layer_number + 1, len(layers), as_text(ce.getName(layer))))
        layer_id = object_id(ce, layer)
        supported = (ce.isStaticModelLayer(layer) or ce.isShapeLayer(layer) or ce.isGraphLayer(layer)
                     or (selected_by_layer is not None and layer_id in selected_by_layer))
        if not supported:
            job['skippedLayers'].append({'name': as_text(ce.getName(layer)), 'reason': 'Non-polygon layer'})
            continue
        if layer_id not in settings_by_id:
            continue
        states = settings_by_id[layer_id]['states']
        if all(state == 'omit' for state in states.values()):
            if selected_by_layer is not None:
                count += len(selected_by_layer[layer_id])
            job['skippedLayers'].append(dict(id=layer_id, name=as_text(ce.getName(layer)), reason='Excluded'))
            continue
        status.send(u'Экспорт слоя «{0}»'.format(as_text(ce.getName(layer))))
        metadata_started = time.time()
        objects = layer_objects(ce, layer, selected_by_layer, static_root_ids)
        marked = graph_3d_shapes(ce, layer, status) if objects else set()
        entry = {'id': layer_id, 'name': as_text(ce.getName(layer)), 'visible': bool(ce.isVisible(layer)),
                 'objects': [], 'components': states,
                 'maxZoom2d': settings_by_id[layer_id]['maxZoom2d'],
                 'simplification': settings_by_id[layer_id]['simplification']}
        if 'display' in settings_by_id[layer_id]:
            entry['display'] = settings_by_id[layer_id]['display']
        batches = {'shape': ([], []), 'model': ([], []), 'static': ([], [])}
        seen = set()
        progress('Reading metadata: 0 / %d layer objects' % len(objects))
        last_metadata_progress = time.time()
        for object_index, obj in enumerate(objects):
            if object_index % 32 == 0:
                status.check()
            object_number = object_index + 1
            if time.time() - last_metadata_progress >= 5:
                status.send(u'Атрибуты · {0} · {1} / {2}'.format(entry['name'], object_index, len(objects)))
                progress('Reading metadata: %d / %d layer objects; %d collected in total' %
                         (object_number - 1, len(objects), count))
                last_metadata_progress = time.time()
            oid = object_id(ce, obj)
            if oid in seen or (wanted is not None and oid not in wanted):
                continue
            seen.add(oid)
            count += 1
            mode = config['geometryMode']
            item = {'id': oid, 'name': as_text(ce.getName(obj)), 'attributes': {}}
            collect_attributes(ce, obj, attribute_names, item, layer_id, job['attributeWarnings'])
            if oid in marked:
                item['always3d'] = True
            if item.get('always3d') and mode == 'shapes':
                mode = 'auto'
            kind, batch_kind = geometry_and_batch(ce, obj, mode, oid in static_root_ids)
            item['kind'] = kind
            if (item['name'] == 'Lot' and kind == 'model' and ce.isShape(obj)
                    and config.get('boulevardFootprints', True) and not item.get('always3d')
                    and states['render2d'] != 'omit' and states['shadows'] == states['model3d'] == 'omit'):
                item['boulevardRing'] = boulevard_ring(ce, obj)
            cid = item['attributes'].get('card_id')
            if cid and cid not in cards:
                raise ValueError('Unknown card_id on ' + oid + ': ' + as_text(cid))
            if cid:
                item['attributes'] = public_building(item['attributes'])
            batches[batch_kind][0].append(obj)
            batches[batch_kind][1].append(item)
            entry['objects'].append(item)
        stages['metadataSeconds'] += round(time.time() - metadata_started, 3)
        progress('Layer metadata ready: %d objects selected for export' % len(entry['objects']))
        if entry['objects']:
            status.send(u'Выгрузка OBJ · {0} · объектов: {1}'.format(entry['name'], len(entry['objects'])))
            for kind in ('shape', 'model', 'static'):
                batch_objects, batch_items = batches[kind]
                if not batch_objects:
                    continue
                folder = os.path.join(staging, 'layer_%d_%s' % (layer_number, kind))
                os.makedirs(folder)
                progress(u'Export layer {0}: {1} objects ({2})'.format(entry['name'], len(batch_objects), kind))
                skipped = export_batch(ce, OBJExportModelSettings, batch_objects, batch_items, folder,
                                       'SHAPE_GEOMETRY' if kind == 'shape' else 'MODEL_GEOMETRY',
                                       allow_shape_fallback=config['geometryMode'] == 'auto' and kind == 'model',
                                       materials=states['render2d'] != 'omit' or states['model3d'] != 'omit'
                                       or any(item.get('always3d') for item in batch_items),
                                       timings=stages['batches'], status=status)
                for warning in skipped:
                    warning.update(layerId=layer_id, layerName=entry['name'])
                    print(u'WARNING: skipped object {0} ({1}): {2}'.format(
                        warning['name'], warning['id'], warning['code']))
                job['skippedObjects'].extend(skipped)
                if states['shadows'] != 'omit':
                    height_started = time.time()
                    for index, (obj, item) in enumerate(zip(batch_objects, batch_items)):
                        if index % 32 == 0:
                            status.check()
                        if item['kind'] == 'shape' and not item['attributes'].get('height'):
                            item['shadowHeight'] = shadow_height(ce, obj)
                    stages['shadowHeightSeconds'] += round(time.time() - height_started, 3)
                if calibration_object is None:
                    for obj, item in zip(batch_objects, batch_items):
                        if 'obj' in item and ce.isShape(obj):
                            calibration_object = obj
                            break
            entry['objects'] = [item for item in entry['objects'] if 'obj' in item]
            if entry['objects']:
                job['layers'].extend(split_3d_layer(entry))
            else:
                job['skippedLayers'].append({'id': layer_id, 'name': entry['name'],
                                             'reason': 'All objects have empty geometry after cleanup'})
    if wanted is not None and count != len(wanted):
        raise RuntimeError('Only %d of %d selected objects matched scene layers. Previous ZIP is unchanged.' %
                           (count, len(wanted)))
    if not job['layers']:
        raise RuntimeError('No exportable polygons remain. Previous ZIP is unchanged.')
    status.check()
    calibration_started = time.time()
    if any('obj' in item for layer in job['layers'] for item in layer['objects']):
        # Compare native georeferenced SHP with zero-offset OBJ of the SAME start shape.
        # Never guess offsets or flip axes silently for an arbitrary scene.
        if calibration_object is None:
            references = ce.getObjectsFrom(ce.scene, ce.isShape)
            if references:
                calibration_object = references[0]
        if calibration_object is None:
            raise RuntimeError('Model export needs one reference shape in the scene to verify OBJ georeferencing.')
        folder = os.path.join(staging, 'calibration')
        os.makedirs(folder)
        shp = os.path.join(folder, 'reference.shp')
        status.send(u'Проверка географической привязки')
        progress('Exporting reference SHP for coordinate verification...')
        export_shp(ce, SHPExportShapeSettings, calibration_object, shp)
        status.check()
        progress('Reference SHP ready. Exporting reference OBJ...')
        paths = export_obj(ce, OBJExportModelSettings, calibration_object, folder, 'SHAPE_GEOMETRY')
        progress('Reference exports ready')
        job['calibration'] = {'shp': shp, 'obj': paths}
    status.check()
    job_path = os.path.join(staging, 'job.json')
    stages['calibrationSeconds'] = round(time.time() - calibration_started, 3)
    job['cityEngineSeconds'] = round(time.time() - export_started, 3)
    progress('Writing job metadata...')
    with io.open(job_path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(job, ensure_ascii=False, allow_nan=False))
    progress('Starting GeoJSON conversion and ZIP build: %d layers, %d objects' %
             (len(job['layers']), sum(len(layer['objects']) for layer in job['layers'])))
    status.send(u'Подготовка слоёв и сборка ZIP')
    status.check()
    worker(exe, env, ['--job', job_path, '--output', output], status)
    # Only remove the exact directory created by this invocation, and only on success.
    if not status.keep:
        status.send(u'Удаление временных файлов', 'saving')
        progress('ZIP build complete. Removing intermediate files...')
        status.cleanup()
    progress('READY: ' + output)
    print('Unzip and open layers/*.geojson in QGIS to verify the real scene.')
    return output


if __name__ == '__main__':
    run()
