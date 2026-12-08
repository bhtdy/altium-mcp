"""PCB design rules: every rule of a board with its scope, priority and parameters (values keep Altium's units, e.g. ``7mil``)."""

from __future__ import annotations

import re

# Bookkeeping of the rule record that says nothing about the rule itself.
_HIDDEN = {
    "SELECTION", "LAYER", "LOCKED", "POLYGONOUTLINE", "USERROUTED", "KEEPOUT", "UNIONINDEX", "UNIQUEID",
    "DEFINEDBYLOGICALDOCUMENT", "OBJECTCLEARANCES",  # the per-object-pair table of a Clearance rule: large, and the generic value is shown
}
_HEADER = {
    "RULEKIND": "kind", "ENABLED": "enabled", "PRIORITY": "priority", "SCOPE1EXPRESSION": "scope",
    "SCOPE2EXPRESSION": "scope2", "NETSCOPE": "net scope", "LAYERKIND": "layer kind", "COMMENT": "comment",
}
MAX_VALUE = 300
_LAYER_KEY = re.compile(r"^([a-z]+)(\d+)_(\w+)$")


def _text(value) -> str:
    text = str(value).strip()
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE] + "..."


def _collapse_layers(props: dict[str, str]) -> dict[str, str]:
    """midlayer2_minwidth ... midlayer30_minwidth with one value become `midlayer*_minwidth` (a 32-layer board repeats each value ~30 times)."""
    groups: dict[tuple[str, str], list[str]] = {}
    for key in props:
        match = _LAYER_KEY.match(key)
        if match:
            groups.setdefault((match.group(1), match.group(3)), []).append(key)
    for (prefix, suffix), keys in groups.items():
        values = {props[k] for k in keys}
        if len(keys) >= 3 and len(values) == 1:
            first = keys[0]
            value = props[first]
            for key in keys:
                del props[key]
            props[f"{prefix}*_{suffix}"] = f"{value} ({len(keys)} layers)"
    return props


def rule_props(rule) -> dict[str, str]:
    """Header fields first (kind, enabled, priority, scope, scope2, ...), then the rule's own parameters; empty values are left out."""
    record = {str(k).upper(): v for k, v in (getattr(rule, "raw_record", None) or {}).items()}
    props: dict[str, str] = {}
    for key, label in _HEADER.items():
        value = record.get(key)
        if value in (None, ""):
            continue
        props[label] = _text(value).lower() if key == "ENABLED" else _text(value)
    if "kind" not in props and getattr(rule, "rule_kind", ""):
        props["kind"] = rule.rule_kind
    for key, value in record.items():
        if key in _HIDDEN or key in _HEADER or key == "NAME" or value in (None, ""):
            continue
        props[key.lower()] = _text(value)
    return _collapse_layers(props)


def section(doc) -> dict[str, dict]:
    """Snapshot section of a board's rules, keyed by (unique) rule name."""
    table: dict[str, dict] = {}
    for rule in doc.rules:
        name = rule.name or "?"
        key, n = name, 2
        while key in table:
            key, n = f"{name}#{n}", n + 1
        table[key] = {"label": name, "props": rule_props(rule)}
    return table
