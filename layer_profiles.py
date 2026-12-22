"""Scene-local export layouts. Never discard layers absent from a partial selection."""
from pathlib import Path
from uuid import uuid4
import json

KEYS = ("geometry", "shadows", "render2d", "model3d")
LIMITS = {"percent": 100, "errorCm": 1000, "maxZoom2d": 21}


def sources(nodes):
    for node in nodes:
        yield from node.get("children", [node])


def group(title, children):
    defaults = dict(children[0]["options"])
    for child in children:
        child["options"] = overrides(child["options"], defaults)
    return dict(id="group-" + uuid4().hex, title=title, options=defaults, children=children)


def overrides(values, defaults):
    return {k: v for k, v in values.items() if v != defaults.get(k)}


class Profiles:
    def __init__(self, rows):
        first = rows[0]
        self.path = None
        self.rows = {r["id"]: r for r in rows}
        self.new = set()
        self.active = "Основная карта"
        self.data = {self.active: dict(nodes=[], workers=first.get("parallelism") or 0)}
        if first.get("presetRoot") and first.get("scene"):
            self.path = (Path(first["presetRoot"]) / "data" / "export-presets"
                         / (Path(first["scene"]).stem + ".json"))
            if self.path.exists():
                saved = json.loads(self.path.read_bytes())
                self.data = saved["profiles"]
                self.active = saved["active"]
        for profile in self.data.values():
            known = {n["id"] for n in sources(profile["nodes"])}
            for key, row in self.rows.items():
                if key not in known:
                    options = dict(row["states"], percent=100, errorCm=5, maxZoom2d=row.get("maxZoom2d", 20))
                    options.update(row.get("simplification", {}))
                    profile["nodes"].append(dict(id=key, options=options))
                    if known:
                        self.new.add((id(profile), key))

    @property
    def nodes(self):
        return self.data[self.active]["nodes"]

    def title(self, node):
        return node.get("title") or self.rows[node["id"]]["name"]

    def result(self):
        result = []
        for node in self.nodes:
            for source in sources([node]):
                key = source["id"]
                if key not in self.rows:
                    continue
                opts = {**node["options"], **source["options"]}
                result.append(dict(id=key, name=self.rows[key]["name"],
                                   states={k: opts[k] for k in KEYS},
                                   simplification=dict(percent=opts["percent"], errorCm=opts["errorCm"]),
                                   maxZoom2d=opts["maxZoom2d"],
                                   display=dict(id=node["id"], title=self.title(node), label=self.title(source))))
        if {r["id"] for r in result} != self.rows.keys() or len(result) != len(self.rows):
            raise ValueError("Повтор или потеря слоя в профиле")
        result[0]["parallelism"] = self.data[self.active]["workers"]
        return result

    def save(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix("." + uuid4().hex + ".tmp")
        tmp.write_text(json.dumps(dict(active=self.active, profiles=self.data),
                                  ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def move(self, node, parent, target, destination, after=False):
        """Insert next to target, or append inside destination if target is None."""
        if node is target or node is destination or (destination and "children" in node):
            return False
        old = parent["children"] if parent else self.nodes
        new = destination["children"] if destination else self.nodes
        if parent is not destination:
            options = {**(parent["options"] if parent else {}), **node["options"]}
            node["options"] = overrides(options, destination["options"] if destination else {})
        old.remove(node)
        new.insert(new.index(target) + int(after) if target else len(new), node)
        if not old and parent:
            self.nodes.remove(parent)
        return True

    def split(self, node):
        index = self.nodes.index(node)
        for child in node["children"]:
            child["options"] = {**node["options"], **child["options"]}
        self.nodes[index:index+1] = node["children"]
