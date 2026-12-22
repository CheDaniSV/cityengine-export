# -*- coding: utf-8 -*-
"""One-time Khab_City migration. Run from Scripts with an explicit request file."""
from __future__ import print_function
import io
import json
import os
import sys
import traceback
import shutil

ORIGINAL = u'сцена для кодекса.cej'
COPY = u'cards-trial-20261222.cej'


def migrate(ce, ex, folder, note, verify):
    with io.open(os.path.join(folder, 'plan.json'), encoding='utf8') as f:
        plan = json.load(f)
    if len(plan['cards']) != 38 or len(plan['links']) != 165:
        raise ValueError('Unexpected plan size')
    names = dict((label, key) for _, fields in ex.CARD_FIELDS for key, label in fields)
    rows = {}
    for row in plan['cards']:
        cid, src = row['card_id'], row['source']
        props = src['properties']
        attrs = dict(row['photos'], card_id=cid, name=src['name'])
        attrs.update({u'ЭТАП': props['stage'], u'ПОДЭТАП': props['substage'],
                      u'Название_этапа': props['stageName']})
        if props['substageName'] != src['name']:
            attrs[u'Название_подэтапа'] = props['substageName']
        order = []
        for section in src['detailSections']:
            for entry in section['items']:
                key = names[entry['label']]
                order.append(key)
                attrs[key] = entry['value']
        attrs['card_order'] = u','.join(order)
        if cid in rows or not all(isinstance(v, ex.string_types) for v in attrs.values()):
            raise ValueError(cid)
        rows[cid] = (attrs, row['xz'])
    layers = list(ce.getObjectsFrom(ce.scene, ce.isLayer))
    masters = [l for l in layers if ex.as_text(ce.getName(l)) == ex.CARD_LAYER]
    if len(masters) > 1 or (verify and not masters):
        raise ValueError('Unexpected service layers')
    current, additions = {}, []
    if masters:
        for obj in ce.getObjectsFrom(masters[0], ce.isShape):
            cid = ex.as_text(ce.getAttribute(obj, 'card_id'))
            if cid not in rows or cid in current:
                raise ValueError('Unexpected card ' + cid)
            available = set(ex.as_text(k) for k in ce.getAttributeList(obj))
            for k, v in rows[cid][0].items():
                if not verify and k == u'Название_подэтапа' and k not in available:
                    additions.append((obj, k, v))
                    continue
                if ex.json_value(ce.getAttribute(obj, k)) != v:
                    raise ValueError('Changed card: ' + cid + ' ' + k)
            current[cid] = obj
    pending = []
    for oid, link in plan['links'].items():
        obj = ce.findByOID(oid)
        if not obj or ex.object_id(ce, obj) != oid or link['card_id'] not in rows:
            raise ValueError('Missing object: ' + oid)
        if (ex.as_text(ce.getName(obj)) != link['object'] or
                ex.json_value(ce.getAttribute(obj, 'name')) != link['name'] or
                ex.json_value(ce.getAttribute(obj, u'ЭТАП')) != link['stage']):
            raise ValueError('Changed object: ' + oid)
        if 'card_id' in [ex.as_text(k) for k in ce.getAttributeList(obj)]:
            if ex.json_value(ce.getAttribute(obj, 'card_id')) != link['card_id']:
                raise ValueError('Changed link: ' + oid)
        else:
            pending.append((obj, link['card_id']))
    note(u'Preflight: %d new cards, %d new links' % (len(rows)-len(current), len(pending)))
    if verify and (pending or len(rows) != len(current)):
        raise ValueError('Incomplete import')
    layer = masters[0] if masters else ce.addShapeLayer(ex.CARD_LAYER)
    for obj, k, v in additions:
        ce.setAttribute(obj, k, v)
        if ex.json_value(ce.getAttribute(obj, k)) != v:
            raise ValueError('Substage mismatch')
    for cid in sorted(rows):
        if cid in current:
            continue
        attrs, (x, z) = rows[cid]
        obj = ce.createShape(layer, [x-2,0,z-2, x-2,0,z+2, x+2,0,z+2, x+2,0,z-2])
        ce.setName(obj, cid + u' | ' + attrs['name'])
        for k, v in attrs.items():
            ce.setAttribute(obj, k, v)
        for k, v in attrs.items():
            if ex.json_value(ce.getAttribute(obj, k)) != v:
                raise ValueError('Write mismatch: ' + cid + ' ' + k)
    if not masters:
        ce.setLayerPreferences(layer, 'Visible', False)
    # isVisible may reflect the previous frame until the script exits.
    if verify and (ce.isVisible(layer) or ce.getLayerPreferences(layer, 'Visible')):
        raise ValueError('Service layer is visible')
    for obj, cid in pending:
        ce.setAttribute(obj, 'card_id', cid)
        if ex.json_value(ce.getAttribute(obj, 'card_id')) != cid:
            raise ValueError('Link write mismatch: ' + cid)
    cards, _ = ex.read_cards(ce, [layer])
    if set(cards) != set(rows):
        raise ValueError('Card export mismatch')
    if additions or pending or len(current) != len(rows):
        ce.saveFile()
    result = dict(cards=[cards[c['card_id']] for c in plan['cards']], links=plan['links'])
    path = 'trial.json' if ex.as_text(ce.scene()) == COPY else 'exported.json'
    with io.open(os.path.join(folder, path), 'w', encoding='utf8') as f:
        f.write(ex.text_type(json.dumps(result, ensure_ascii=False)))
    note(u'Checked 38 cards and 165 links: ' + path)


def run():
    from scripting import CE
    directory = os.path.dirname(os.path.abspath(globals().get('__file__') or sys._getframe().f_code.co_filename))
    sys.path.insert(0, directory)
    import export_cityengine as ex
    reload(ex)
    root = os.path.dirname(os.path.dirname(directory))
    folder = os.path.join(root, 'data', 'khb-cards')
    request = os.path.join(folder, 'request.txt')
    if not os.path.isfile(request):
        raise RuntimeError('No import request')
    with io.open(request, encoding='utf-8-sig') as f:
        action = f.read().strip()
    os.remove(request)
    with io.open(os.path.join(folder, 'import.log'), 'a', encoding='utf8') as log:
        def note(text):
            log.write(ex.as_text(text) + u'\n')
            log.flush()
        try:
            ce = CE()
            scene = ex.as_text(ce.scene())
            note(action + u': ' + scene)
            if action == 'trial-copy' and scene == ORIGINAL:
                target = os.path.join(root, 'scenes', COPY)
                backup = os.path.join(folder, 'before-import.cej')
                if os.path.exists(target) or os.path.exists(backup):
                    raise RuntimeError('Copy already exists')
                ce.saveFile()
                shutil.copyfile(os.path.join(root, 'scenes', ORIGINAL), backup)
                shutil.copyfile(backup, target)
                note(u'Copied saved scene')
                ce.refreshFolder('/Khab_City/scenes')
                ce.openFile('/Khab_City/scenes/' + COPY)
                note(ex.as_text(ce.scene()))
            elif action == 'open-trial' and scene == ORIGINAL:
                ce.refreshFolder('/Khab_City/scenes')
                ce.openFile('/Khab_City/scenes/' + COPY)
                note(ex.as_text(ce.scene()))
            elif action == 'open-original' and scene == COPY:
                ce.openFile(u'/Khab_City/scenes/' + ORIGINAL)
                note(ex.as_text(ce.scene()))
            elif ((action in ('trial', 'verify-trial') and scene == COPY) or
                  (action in ('apply', 'verify-original', 'add-substages') and scene == ORIGINAL)):
                if action == 'add-substages':
                    target = os.path.join(folder, 'before-substages.cej')
                    if os.path.exists(target):
                        raise RuntimeError('Substage backup already exists')
                    shutil.copyfile(os.path.join(root, 'scenes', ORIGINAL), target)
                if action == 'apply':
                    import filecmp
                    if not os.path.isfile(os.path.join(folder, 'trial.json')) or not filecmp.cmp(
                            os.path.join(folder, 'before-import.cej'), os.path.join(root, 'scenes', ORIGINAL), False):
                        raise RuntimeError('No verified trial or scene has changed')
                migrate(ce, ex, folder, note, action.startswith('verify'))
            else:
                raise RuntimeError('Unexpected scene or command')
            note(u'OK')
        except:
            note(traceback.format_exc())
            raise
        finally:
            sys.path.remove(directory)


if __name__ == '__main__':
    run()
