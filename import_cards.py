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
IZU_COPY = u'izu-trial-20261222.cej'


def izu(ce, ex, folder, action, scene, note):
    import filecmp
    scenes = os.path.join(os.path.dirname(os.path.dirname(folder)), 'scenes')
    original = os.path.join(scenes, ORIGINAL)
    trial = os.path.join(scenes, IZU_COPY)
    backup = os.path.join(folder, 'before-izu', 'saved.cej')
    if action == 'izu-copy' and scene == ORIGINAL:
        if os.path.exists(backup) or os.path.exists(trial):
            raise RuntimeError('Backup or trial already exists')
        ce.saveFile()
        shutil.copyfile(original, backup)
        shutil.copyfile(backup, trial)
        ce.refreshFolder('/Khab_City/scenes')
        ce.openFile('/Khab_City/scenes/' + IZU_COPY)
        return
    if action == 'izu-return' and scene == IZU_COPY:
        ce.openFile('/Khab_City/scenes/' + ORIGINAL)
        return
    if (action, scene) not in [('izu-trial', IZU_COPY), ('izu-apply', ORIGINAL), ('izu-verify', ORIGINAL)]:
        raise RuntimeError('Wrong scene')
    if action == 'izu-apply' and (not os.path.exists(os.path.join(folder, 'izu-trial.json'))
                                  or not filecmp.cmp(original, backup, False)):
        raise RuntimeError('Check trial and saved original')
    links = {16:(1,'C-1-2-8'),11:(2,'C-1-9-1'),14:(3,'C-2-5-3'),15:(4,'C-3-10-1'),17:(4,'C-3-10-1')}
    with io.open(os.path.join(os.path.dirname(os.path.dirname(folder)), 'scripts', 'cityengine-export',
                              'exports', 'izu.json'), encoding='utf8') as f:
        source = {int(o['attrs']['FID']):o for o in json.load(f)}
    layers = list(ce.getObjectsFrom(ce.scene,ce.isLayer))
    old, = [l for l in layers if ex.as_text(ce.getName(l)) == u'Границы Х-Сити']
    targets = [l for l in layers if ex.as_text(ce.getName(l)) == u'ИЗУ']
    masters, = [l for l in layers if ex.as_text(ce.getName(l)) == ex.CARD_LAYER]
    cards = {ex.as_text(ce.getAttribute(o,'card_id')):o for o in ce.getObjectsFrom(masters,ce.isShape)}
    def checked(layer, expected):
        found = {}
        for obj in ce.getObjectsFrom(layer,ce.isShape):
            fid = int(ce.getAttribute(obj,'FID'))
            v = list(ce.getVertices(obj))
            ref = source[fid]['vertices']
            if fid in found or len(v)!=len(ref) or max(abs(a-b) for a,b in zip(v,ref))>0.001:
                raise RuntimeError('Geometry changed: %d' % fid)
            found[fid] = obj
        if set(found)!=set(expected):
            raise RuntimeError('Unexpected FIDs: '+str(sorted(found)))
        return found
    def attributes(fid):
        number, cid = links[fid]
        name = u'ИЗУ %d' % number
        if number == 4:
            name += u' | часть %d' % (1 if fid == 15 else 2)
        attrs = {'name':name,'card_id':cid}
        for k in (u'ЭТАП',u'ПОДЭТАП'):
            attrs[k] = ex.json_value(ce.getAttribute(cards[cid],k))
        return attrs
    verify = action == 'izu-verify'
    if not verify:
        before = checked(old,source)
        if targets or len(source)!=18:
            raise RuntimeError('Unexpected layers')
        attrs = {fid:attributes(fid) for fid in links}
        target = ce.addShapeLayer(u'ИЗУ')
        ce.copy([before[fid] for fid in links],False,target)
        for fid,obj in checked(target,links).items():
            ce.setName(obj,attrs[fid]['name'])
            for key,value in attrs[fid].items():
                ce.setAttribute(obj,key,value)
        ce.setLayerPreferences(target,'Visible',True)
    else:
        target, = targets
    out = []
    for fid,obj in sorted(checked(target,links).items()):
        attrs = attributes(fid)
        if ex.as_text(ce.getName(obj))!=attrs['name'] or any(
                ex.json_value(ce.getAttribute(obj,k))!=v for k,v in attrs.items()):
            raise RuntimeError('Wrong attributes')
        out.append(dict(id=ex.object_id(ce,obj),fid=fid,vertices=list(ce.getVertices(obj)),attrs=attrs))
    if not verify:
        ce.delete([before[fid] for fid in links])
    checked(old,set(source)-set(links))
    checked(target,links)
    if not verify:
        ce.saveFile()
    with io.open(os.path.join(folder,action+'.json'),'w',encoding='utf8') as f:
        f.write(ex.as_text(json.dumps(dict(id=ex.object_id(ce,target),objects=out))))
    note('Verified 13 + 5 shapes')
    if action == 'izu-apply':
        ce.openFile('/Khab_City/scenes/' + IZU_COPY)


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
            if action.startswith('izu-'):
                izu(ce, ex, folder, action, scene, note)
            elif action == 'trial-copy' and scene == ORIGINAL:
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
