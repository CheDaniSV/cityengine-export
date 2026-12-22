"""Rebuild the same slice of an existing CityEngine job, outside the live exports."""
from pathlib import Path
import sys
import json
import hashlib
import zipfile

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from build_package import build
    src, dest, workers = sys.argv[1:4]
    job = json.loads(Path(src).read_text(encoding='utf-8-sig'))
    layer = next(layer for layer in job['layers'] if layer['name'] == 'Street Network')
    layer.update(objects=layer['objects'][:160], maxZoom2d=19,
                 components=dict(geometry='hidden', render2d='on', shadows='omit', model3d='omit'))
    job.update(workers=int(workers), processes=int(workers), cache='--cache' in sys.argv, layers=[layer],
               basemap=job.get('basemap') if '--basemap' in sys.argv else None, cards=[])
    out = Path(dest)
    out.parent.mkdir(exist_ok=True, parents=True)
    build(job, str(out))
    with zipfile.ZipFile(out) as z:
        names = sorted(n for n in z.namelist() if n.endswith(('.webp', '.geojson')))
        digest = hashlib.sha256()
        for n in names:
            digest.update(n.encode())
            digest.update(z.read(n))
        print('RESULT', workers, len(names), digest.hexdigest())
