"""Native checks of the single-object design rules (width, via size, hole size, annular ring) against a board's geometry.

Only what can be verified exactly is checked. Rules whose scope uses something this module does not evaluate, and objects that a
higher-priority rule with such a scope might govern, are reported as unchecked instead of guessed. Clearance, short-circuit,
unrouted nets and the other relational rules need Altium's engine: use its DRC report for those (see drcreport).
"""

from __future__ import annotations

import re
from collections import defaultdict

from .drcreport import to_mils

CHECKED_KINDS = ("Width", "RoutingVias", "HoleSize", "MinimumAnnularRing")
_TOKEN = re.compile(r"\s*(?:(?P<open>\()|(?P<close>\))|'(?P<text>[^']*)'|(?P<name>[A-Za-z_]\w*)|(?P<op>[<>=!]+|[-+*/])|(?P<num>\d+(?:\.\d+)?)|(?P<comma>,))")
NO_NET = 0xFFFF


class Unsupported(Exception):
    pass


def _tokens(text: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if not match or match.end() == pos:
            raise Unsupported(f"cannot read scope {text!r}")
        kind = match.lastgroup
        out.append((kind, match.group(kind)))
        pos = match.end()
    return out


class _Parser:
    def __init__(self, tokens, env):
        self.tokens, self.pos, self.env = tokens, 0, env

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def take(self):
        token = self.peek()
        self.pos += 1
        return token

    def expression(self):
        left = self.conjunction()
        while self.peek()[0] == "name" and self.peek()[1].casefold() == "or":
            self.take()
            left = (lambda a, b: lambda obj: a(obj) or b(obj))(left, self.conjunction())
        return left

    def conjunction(self):
        left = self.negation()
        while self.peek()[0] == "name" and self.peek()[1].casefold() == "and":
            self.take()
            left = (lambda a, b: lambda obj: a(obj) and b(obj))(left, self.negation())
        return left

    def negation(self):
        if self.peek()[0] == "name" and self.peek()[1].casefold() == "not":
            self.take()
            inner = self.negation()
            return lambda obj: not inner(obj)
        return self.atom()

    def atom(self):
        kind, value = self.take()
        if kind == "open":
            inner = self.expression()
            if self.take()[0] != "close":
                raise Unsupported("unbalanced parentheses")
            return inner
        if kind != "name":
            raise Unsupported(f"unexpected {value!r}")
        name = value.casefold()
        if self.peek()[0] == "open":
            self.take()
            args = []
            while self.peek()[0] not in ("close", None):
                token = self.take()
                if token[0] == "text":
                    args.append(token[1])
                elif token[0] != "comma":
                    raise Unsupported(f"unsupported argument in {value}(...)")
            if self.take()[0] != "close":
                raise Unsupported(f"unterminated {value}(...)")
            return self.env.function(name, args)
        if self.peek()[0] == "op":
            raise Unsupported(f"comparison on {value}")
        return self.env.constant(name)


class Env:
    """Net and class membership of a board, for evaluating scope expressions."""

    def __init__(self, doc):
        self.pair_nets = {p.name.casefold(): {n.casefold() for n in p.net_names} for p in doc.differential_pairs}
        self.all_pair_nets = set().union(*self.pair_nets.values()) if self.pair_nets else set()
        self.net_classes = {c.name.casefold(): {m.casefold() for m in c.members} for c in doc.net_classes}
        self.pair_classes = {c.name.casefold(): {m.casefold() for m in c.members} for c in doc.differential_pair_classes}

    def constant(self, name):
        if name == "all":
            return lambda obj: True
        kinds = {"istrack": "track", "isvia": "via", "ispad": "pad", "isarc": "arc"}
        if name in kinds:
            return lambda obj: obj["kind"] == kinds[name]
        raise Unsupported(name)

    def function(self, name, args):
        if len(args) != 1:
            raise Unsupported(name)
        wanted = args[0].casefold()
        if name == "innet":
            return lambda obj: obj["net"].casefold() == wanted
        if name == "innetclass":
            members = self.net_classes.get(wanted, set())
            return lambda obj: wanted == "all nets" or obj["net"].casefold() in members
        if name == "indifferentialpair":
            nets = self.pair_nets.get(wanted, set())
            return lambda obj: obj["net"].casefold() in nets
        if name == "indifferentialpairclass":
            if wanted == "all differential pairs":
                return lambda obj: obj["net"].casefold() in self.all_pair_nets
            nets = set().union(*(self.pair_nets.get(m, set()) for m in self.pair_classes.get(wanted, set()))) if self.pair_classes.get(wanted) else set()
            return lambda obj: obj["net"].casefold() in nets
        raise Unsupported(name)

    def compile(self, text: str):
        parser = _Parser(_tokens(text), self)
        match = parser.expression()
        if parser.peek()[0] is not None:
            raise Unsupported(f"trailing text in {text!r}")
        return match


def _layer_name(layer: int) -> str:
    return {1: "Top", 32: "Bottom"}.get(layer, f"Mid{layer - 1}" if 1 < layer < 32 else str(layer))


def _objects(doc) -> dict[str, list[dict]]:
    nets = [n.name for n in doc.nets]

    def net_of(item) -> str:
        index = getattr(item, "net_index", None)
        return nets[index] if isinstance(index, int) and 0 <= index < len(nets) else ""

    def at(item):
        return [round(item.x_mils, 3), round(item.y_mils, 3)]

    tracks, vias, pads = [], [], []
    for kind, items in (("track", doc.tracks), ("arc", doc.arcs)):
        for item in items:
            layer = _int(getattr(item, "layer", None))
            owned = getattr(item, "polygon_index", None) not in (None, NO_NET)
            if layer is None or not 1 <= layer <= 32 or getattr(item, "is_keepout", False) or getattr(item, "is_polygon_outline", False) or owned:
                continue
            width = getattr(item, "width_mils", None)
            if width is None:
                continue
            location = [round((item.start_x_mils + item.end_x_mils) / 2, 3), round((item.start_y_mils + item.end_y_mils) / 2, 3)] if kind == "track" else [round(getattr(item, "x_mils", 0), 3), round(getattr(item, "y_mils", 0), 3)]
            tracks.append({"kind": kind, "net": net_of(item), "layer": layer, "width": width, "at": location})
    for item in doc.vias:
        vias.append({"kind": "via", "net": net_of(item), "layer": 0, "dia": item.diameter_mils, "hole": item.hole_size_mils, "at": at(item)})
    for item in doc.pads:
        hole = getattr(item, "hole_size_mils", 0) or 0
        if hole > 0:
            pads.append({"kind": "pad", "net": net_of(item), "layer": 0, "hole": hole, "at": at(item), "name": getattr(item, "designator", "")})
    return {"Width": tracks, "RoutingVias": vias, "HoleSize": vias + pads, "MinimumAnnularRing": vias}


def _out_of_range(label: str, value, low, high):
    if value is None:
        return None
    if low is not None and value < low - 1e-6:
        return f"{label} {value:g}mil below minimum {low:g}mil"
    if high is not None and value > high + 1e-6:
        return f"{label} {value:g}mil above maximum {high:g}mil"
    return None


class Skip(Exception):
    """The object's limits depend on something that cannot be verified exactly."""


def _violations(kind: str, rule, obj: dict) -> list[str]:
    record = {str(k).upper(): v for k, v in rule.raw_record.items()}
    num = lambda key: to_mils(record.get(key)) if record.get(key) not in (None, "") else None
    found = []
    if kind == "Width":
        layer = obj["layer"]
        if 1 < layer < 32 and any(k.startswith("MIDLAYER") for k in record):
            raise Skip  # how the per-layer limits map to the stackup is not verified, so inner-layer widths are not judged
        found.append(_out_of_range("width", obj["width"], num("MINLIMIT"), num("MAXLIMIT")))
    elif kind == "RoutingVias":
        found.append(_out_of_range("diameter", obj["dia"], num("MINWIDTH"), num("MAXWIDTH")))
        found.append(_out_of_range("hole", obj["hole"], num("MINHOLEWIDTH"), num("MAXHOLEWIDTH")))
    elif kind == "HoleSize":
        found.append(_out_of_range("hole", obj["hole"], num("MINLIMIT"), num("MAXLIMIT")))
    elif kind == "MinimumAnnularRing":
        ring = (obj["dia"] - obj["hole"]) / 2
        minimum = num("MINIMUM")
        if minimum is not None and ring < minimum - 1e-6:
            found.append(f"annular ring {ring:.3f}mil below minimum {minimum:g}mil")
    return [f for f in found if f]


def _supported(kind: str, rule) -> str:
    """Why a rule cannot be checked natively ('' when it can)."""
    record = {str(k).upper(): v for k, v in rule.raw_record.items()}
    if kind == "HoleSize" and str(record.get("ABSOLUTEVALUES", "TRUE")).upper() != "TRUE":
        return "percentage-based hole size limits are not evaluated"
    if kind == "RoutingVias" and not any(record.get(k) for k in ("MINWIDTH", "MAXWIDTH", "MINHOLEWIDTH", "MAXHOLEWIDTH")):
        return "no size limits in the rule"
    return ""


def check(doc, max_samples: int = 10) -> dict:
    """Verify the single-object rules of a board against its primitives."""
    env = Env(doc)
    objects = _objects(doc)
    report_rules, unsupported = [], []
    uncertain = defaultdict(int)
    for kind in CHECKED_KINDS:
        rules = sorted((r for r in doc.rules if r.rule_kind == kind and r.enabled is not False), key=lambda r: (r.priority if r.priority is not None else 1 << 30, r.index))
        compiled = []
        for rule in rules:
            reason = _supported(kind, rule)
            match = None
            if not reason:
                try:
                    match = env.compile(rule.scope1_expression or "All")
                except Unsupported as exc:
                    reason = f"scope not evaluated ({exc})"
            if reason:
                unsupported.append({"rule": rule.name, "kind": kind, "reason": reason})
            compiled.append((rule, None if reason else match))
        stats = {id(rule): {"rule": rule.name, "kind": kind, "priority": rule.priority, "applies_to": rule.scope1_expression, "checked": 0, "violations": 0, "samples": []} for rule, _ in compiled}
        for obj in objects[kind]:
            for rule, match in compiled:
                if match is None:
                    uncertain[kind] += 1  # a higher-priority rule that is not evaluated might govern this object
                    break
                if not match(obj):
                    continue
                entry = stats[id(rule)]
                try:
                    details = _violations(kind, rule, obj)
                except Skip:
                    entry["unchecked_inner_layer_objects"] = entry.get("unchecked_inner_layer_objects", 0) + 1
                    break
                entry["checked"] += 1
                for detail in details:
                    entry["violations"] += 1
                    if len(entry["samples"]) < max_samples:
                        where = _layer_name(obj["layer"]) if obj["layer"] else obj["kind"]
                        entry["samples"].append({"object": f"{obj['kind']} ({where})", "net": obj["net"], "at_mils": obj["at"], "detail": detail})
                break
        report_rules += list(stats.values())
    return {
        "checked_kinds": list(CHECKED_KINDS),
        "rules": report_rules,
        "violations": sum(r["violations"] for r in report_rules),
        "objects_with_uncertain_rule": dict(uncertain),
        "unsupported_rules": unsupported,
    }


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
