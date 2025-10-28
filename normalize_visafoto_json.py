#!/usr/bin/env python3
"""
Normalize visafoto_docs.json into a stricter, structured JSON.

For each element in visafoto_docs.json, produce a dict with:
- idx (1-based index in input list)
- country
- document_name (derived from h1_text)
- document_type
- passport_picture_size: { width: {value, type}, height: {value, type} }
- dpi
- required_size_in_kilobytes: { from: number, to: number } | null
- background_color: str | null (e.g., "#eeeeee")
- printable: bool
- suitable_for_online_submission: bool
- web_links_to_official_documents: str
- comments: str
- img_definition_parameters: { head_height: {value, type}, bottom_to_eye|top_to_hair: {value, type} }

Strict mode (default):
- Only accept doc_table keys from allowed set (ignoring 'Background color' and 'Document Type').
- Image definition parameters must match one of two supported patterns; else raise error.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


# ---------- Helpers ----------

RE_DIM_PAIR = re.compile(
    r"(?P<w>\d+(?:\.\d+)?)\s*[x×]\s*(?P<h>\d+(?:\.\d+)?)(?:\s*(?P<u>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel))?",
    re.IGNORECASE,
)
RE_DIM_WH = re.compile(
    r"Width\s*:\s*(?P<w>\d+(?:\.\d+)?)(?P<uw>\s*(?:mm|cm|inch(?:es)?|in\.?|px|pixels|pixel))\b.*?Height\s*:\s*(?P<h>\d+(?:\.\d+)?)(?P<uh>\s*(?:mm|cm|inch(?:es)?|in\.?|px|pixels|pixel))\b",
    re.IGNORECASE | re.DOTALL,
)


def parse_document_name(h1_text: Optional[str], country: str) -> str:
    if not h1_text:
        raise ValueError("Missing h1_text for deriving document name")
    text = h1_text.strip()
    text = re.sub(r"^Get photo for\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+in\s+\d+\s+seconds?$", "", text, flags=re.IGNORECASE)
    # remove country prefix once
    if text.startswith(country + " "):
        text = text[len(country) + 1 :]
    # drop trailing size/units annotations like "3x4 cm", "35x45 mm", "2x2 inch", "354x472 pixels"
    text = re.sub(r"\s*(\(?\d+(?:\.\d+)?\s*[x×]\s*\d+(?:\.\d+)?\s*(?:mm|cm|inch(?:es)?|px|pixels)\)?)(.*)$",
                  "",
                  text,
                  flags=re.IGNORECASE).strip()
    return text


def to_bool(value: Optional[str], field: str) -> bool:
    if value is None:
        raise ValueError(f"Missing required boolean field: {field}")
    v = str(value).strip().lower()
    if any(tok in v for tok in ["yes", "true", "printable", "online"]):
        return True
    if any(tok in v for tok in ["no", "false", "not printable", "offline"]):
        return False
    raise ValueError(f"Cannot parse boolean for {field}: {value!r}")


def _dim(value: float, unit: str) -> Dict[str, Any]:
    unit_norm = unit.lower()
    if unit_norm in ("pixels",):
        unit_norm = "px"
    if unit_norm == "inch":
        unit_norm = "inches"
    return {"value": value, "type": unit_norm}


def parse_passport_picture_size(s: Optional[str]) -> Dict[str, Dict[str, Any]]:
    if not s:
        raise ValueError("Passport picture size is required")
    text = s.strip()

    # Strategy: prefer mm; then inches; then px; if only cm is present, convert to mm.
    def find_for_unit(unit_pattern: str) -> Optional[Tuple[float, float, str]]:
        for m in RE_DIM_PAIR.finditer(text):
            u = m.group("u") or ""
            if re.fullmatch(unit_pattern, u, re.IGNORECASE):
                w = float(m.group("w"))
                h = float(m.group("h"))
                unit = u.lower() if u else unit_pattern
                return (w, h, unit)
        return None

    # First try explicit Width/Height format
    mwh = RE_DIM_WH.search(text)
    if mwh:
        w = float(mwh.group("w"))
        uw = mwh.group("uw").strip()
        h = float(mwh.group("h"))
        uh = mwh.group("uh").strip()
        return {"width": _dim(w, _normalize_unit(uw)), "height": _dim(h, _normalize_unit(uh))}

    # mm
    mm = find_for_unit(r"mm")
    if mm:
        w, h, _ = mm
        return {"width": _dim(w, "mm"), "height": _dim(h, "mm")}

    # inches
    inch = find_for_unit(r"inch(?:es)?")
    if inch:
        w, h, _ = inch
        return {"width": _dim(w, "inches"), "height": _dim(h, "inches")}

    # pixels
    px = find_for_unit(r"px|pixels")
    if px:
        w, h, _ = px
        return {"width": _dim(w, "px"), "height": _dim(h, "px")}

    # cm -> convert to mm if present
    cm = find_for_unit(r"cm")
    if cm:
        w, h, _ = cm
        return {"width": _dim(w * 10.0, "mm"), "height": _dim(h * 10.0, "mm")}

    raise ValueError(f"Could not parse 'Passport picture size' from: {s!r}")


def parse_dpi(s: Optional[str]) -> Optional[int]:
    if not s:
        return None
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def parse_required_size_kb(s: Optional[str]) -> Optional[Dict[str, float]]:
    """Parse values like 'From: 0 to: 240' into {from: 0.0, to: 240.0}.
    Returns None if input is falsy or can't be parsed.
    """
    if not s:
        return None
    text = s.strip()
    # Accept with or without colons, tolerant spacing and case
    m = re.search(r"from\s*:??\s*(?P<lo>-?\d+(?:\.\d+)?)\s*to\s*:??\s*(?P<hi>-?\d+(?:\.\d+)?)", text, flags=re.IGNORECASE)
    if m:
        lo = float(m.group("lo"))
        hi = float(m.group("hi"))
        return {"from": lo, "to": hi}
    # Fallback: if there are exactly two numbers, use them in order
    nums = re.findall(r"-?\d+(?:\.\d+)?", text)
    if len(nums) == 2:
        lo, hi = map(float, nums)
        return {"from": lo, "to": hi}
    return None


def parse_background_color(s: Optional[str]) -> Optional[str]:
    """Return a normalized background color string.
    - If hex 6-digit (e.g., #aabbcc): return lowercased
    - If hex 3-digit (e.g., #abc): expand to 6-digit (#aabbcc)
    - Else return stripped string or None if empty
    """
    if not s:
        return None
    v = s.strip()
    if not v:
        return None
    m6 = re.fullmatch(r"#([0-9a-fA-F]{6})", v)
    if m6:
        return "#" + m6.group(1).lower()
    m3 = re.fullmatch(r"#([0-9a-fA-F]{3})", v)
    if m3:
        tri = m3.group(1)
        exp = "".join(ch * 2 for ch in tri)
        return "#" + exp.lower()
    return v


def parse_img_definition_params(s: Optional[str]) -> Dict[str, Dict[str, Any]]:
    if not s:
        raise ValueError("Image definition parameters are required")
    text = s.strip()

    # Accept both wordings for head height label
    HEAD_LABEL = r"Head\s+height\s*\((?:up to the top of the hair|up to the crown of the head)\)"

    # Pattern A:
    # "Head height (up to the top of the hair): 1.29in; Distance from the bottom of the photo to the eye line: 1.18in"
    pat_a = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        rf"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*(?P<eu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)",
        re.IGNORECASE,
    )
    m = pat_a.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        ev = float(m.group("ev"))
        eu = _normalize_unit(m.group("eu"))
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv if hu != "cm" else hv * 10.0, "type": _unit_out(hu)},
                "bottom_to_eye": {"value": ev if eu != "cm" else ev * 10.0, "type": _unit_out(eu)},
            }
        }

    # Pattern B:
    # "Head height (up to the top of the hair): 30mm; Distance from top the of the photo to the top of the hair: 2.5mm"
    pat_b = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        rf"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<tv>[0-9]+(?:\.[0-9]+)?)\s*(?P<tu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)",
        re.IGNORECASE,
    )
    m = pat_b.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        tv = float(m.group("tv"))
        tu = _normalize_unit(m.group("tu"))
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv if hu != "cm" else hv * 10.0, "type": _unit_out(hu)},
                "top_to_hair": {"value": tv if tu != "cm" else tv * 10.0, "type": _unit_out(tu)},
            }
        }

    # Pattern C (percent):
    # "Head height (up to the top of the hair): 73%; Distance from the bottom of the photo to the eye line: 55%"
    pat_c = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        rf"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_c.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        ev = float(m.group("ev"))
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv, "type": "percent"},
                "bottom_to_eye": {"value": ev, "type": "percent"},
            }
        }

    # Pattern D (percent):
    # "Head height (up to the top of the hair): 73%; Distance from top the of the photo to the top of the hair: 8%"
    pat_d = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        rf"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<tv>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_d.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        tv = float(m.group("tv"))
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv, "type": "percent"},
                "top_to_hair": {"value": tv, "type": "percent"},
            }
        }

    # Pattern G (mixed): head_height numeric unit; top_to_hair percent
    pat_g = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        rf"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<tv>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_g.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        hv_val = hv if hu != "cm" else hv * 10.0
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv_val, "type": _unit_out(hu)},
                "top_to_hair": {"value": float(m.group("tv")), "type": "percent"},
            }
        }

    # Pattern H (mixed): head_height percent; top_to_hair numeric unit
    pat_h = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        rf"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<tv>[0-9]+(?:\.[0-9]+)?)\s*(?P<tu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_h.fullmatch(text)
    if m:
        tv = float(m.group("tv"))
        tu = _normalize_unit(m.group("tu"))
        tv_val = tv if tu != "cm" else tv * 10.0
        return {
            "img_definition_parameters": {
                "head_height": {"value": float(m.group("hv")), "type": "percent"},
                "top_to_hair": {"value": tv_val, "type": _unit_out(tu)},
            }
        }

    # Pattern I (mixed): head_height numeric unit; bottom_to_eye percent
    pat_i = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        rf"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_i.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        hv_val = hv if hu != "cm" else hv * 10.0
        return {
            "img_definition_parameters": {
                "head_height": {"value": hv_val, "type": _unit_out(hu)},
                "bottom_to_eye": {"value": float(m.group("ev")), "type": "percent"},
            }
        }

    # Pattern J (mixed): head_height percent; bottom_to_eye numeric unit
    pat_j = re.compile(
        rf"{HEAD_LABEL}\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        rf"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*(?P<eu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_j.fullmatch(text)
    if m:
        ev = float(m.group("ev"))
        eu = _normalize_unit(m.group("eu"))
        ev_val = ev if eu != "cm" else ev * 10.0
        return {
            "img_definition_parameters": {
                "head_height": {"value": float(m.group("hv")), "type": "percent"},
                "bottom_to_eye": {"value": ev_val, "type": _unit_out(eu)},
            }
        }

    # Pattern K: chin_to_eye + top_to_hair (both measurable units)
    pat_k = re.compile(
        r"Distance\s+from\s+the\s+bottom\s+of\s+chin\s+to\s+the\s+eye\s+line\s*:\s*(?P<cv>[0-9]+(?:\.[0-9]+)?)\s*(?P<cu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        r"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_k.fullmatch(text)
    if m:
        cv = float(m.group("cv"))
        cu = _normalize_unit(m.group("cu"))
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        cv_val = cv if cu != "cm" else cv * 10.0
        hv_val = hv if hu != "cm" else hv * 10.0
        return {
            "img_definition_parameters": {
                "chin_to_eye": {"value": cv_val, "type": _unit_out(cu)},
                "top_to_hair": {"value": hv_val, "type": _unit_out(hu)},
            }
        }

    # Pattern L: chin_to_eye + top_to_hair (both percent)
    pat_l = re.compile(
        r"Distance\s+from\s+the\s+bottom\s+of\s+chin\s+to\s+the\s+eye\s+line\s*:\s*(?P<cv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        r"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_l.fullmatch(text)
    if m:
        return {
            "img_definition_parameters": {
                "chin_to_eye": {"value": float(m.group("cv")), "type": "percent"},
                "top_to_hair": {"value": float(m.group("hv")), "type": "percent"},
            }
        }

    # Pattern M (mixed): chin_to_eye units; top_to_hair percent
    pat_m = re.compile(
        r"Distance\s+from\s+the\s+bottom\s+of\s+chin\s+to\s+the\s+eye\s+line\s*:\s*(?P<cv>[0-9]+(?:\.[0-9]+)?)\s*(?P<cu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        r"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_m.fullmatch(text)
    if m:
        cv = float(m.group("cv"))
        cu = _normalize_unit(m.group("cu"))
        cv_val = cv if cu != "cm" else cv * 10.0
        return {
            "img_definition_parameters": {
                "chin_to_eye": {"value": cv_val, "type": _unit_out(cu)},
                "top_to_hair": {"value": float(m.group("hv")), "type": "percent"},
            }
        }

    # Pattern N (mixed): chin_to_eye percent; top_to_hair units
    pat_n = re.compile(
        r"Distance\s+from\s+the\s+bottom\s+of\s+chin\s+to\s+the\s+eye\s+line\s*:\s*(?P<cv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        r"Distance\s+from\s+top\s+the\s+of\s+the\s+photo\s+to\s+the\s+top\s+of\s+the\s+hair\s*:\s*(?P<hv>[0-9]+(?:\.[0-9]+)?)\s*(?P<hu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_n.fullmatch(text)
    if m:
        hv = float(m.group("hv"))
        hu = _normalize_unit(m.group("hu"))
        hv_val = hv if hu != "cm" else hv * 10.0
        return {
            "img_definition_parameters": {
                "chin_to_eye": {"value": float(m.group("cv")), "type": "percent"},
                "top_to_hair": {"value": hv_val, "type": _unit_out(hu)},
            }
        }

    # Pattern O (distance between eyes percent + bottom_to_eye percent)
    pat_o = re.compile(
        r"Distance\s+between\s+eyes\s*:\s*(?P<dv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        r"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_o.fullmatch(text)
    if m:
        return {
            "img_definition_parameters": {
                "distance_between_eyes": {"value": float(m.group("dv")), "type": "percent"},
                "bottom_to_eye": {"value": float(m.group("ev")), "type": "percent"},
            }
        }

    # Pattern P (distance between eyes percent + bottom_to_eye unit)
    pat_p = re.compile(
        r"Distance\s+between\s+eyes\s*:\s*(?P<dv>[0-9]+(?:\.[0-9]+)?)\s*%\s*;\s*"
        r"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*(?P<eu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_p.fullmatch(text)
    if m:
        ev = float(m.group("ev"))
        eu = _normalize_unit(m.group("eu"))
        ev_val = ev if eu != "cm" else ev * 10.0
        return {
            "img_definition_parameters": {
                "distance_between_eyes": {"value": float(m.group("dv")), "type": "percent"},
                "bottom_to_eye": {"value": ev_val, "type": _unit_out(eu)},
            }
        }

    # Pattern Q (distance between eyes unit + bottom_to_eye percent)
    pat_q = re.compile(
        r"Distance\s+between\s+eyes\s*:\s*(?P<dv>[0-9]+(?:\.[0-9]+)?)\s*(?P<du>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        r"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*%\s*",
        re.IGNORECASE,
    )
    m = pat_q.fullmatch(text)
    if m:
        dv = float(m.group("dv"))
        du = _normalize_unit(m.group("du"))
        dv_val = dv if du != "cm" else dv * 10.0
        return {
            "img_definition_parameters": {
                "distance_between_eyes": {"value": dv_val, "type": _unit_out(du)},
                "bottom_to_eye": {"value": float(m.group("ev")), "type": "percent"},
            }
        }
    # Pattern E (face width + bottom_to_eye with measurable units):
    # "Face width: 211pixel; Distance from the bottom of the photo to the eye line: 262pixel"
    pat_e = re.compile(
        r"Face\s+width\s*:\s*(?P<fv>[0-9]+(?:\.[0-9]+)?)\s*(?P<fu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        r"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*(?P<eu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_e.fullmatch(text)
    if m:
        fv = float(m.group("fv"))
        fu = _normalize_unit(m.group("fu"))
        ev = float(m.group("ev"))
        eu = _normalize_unit(m.group("eu"))
        # Convert cm to mm for output consistency
        fv_val = fv if fu != "cm" else fv * 10.0
        ev_val = ev if eu != "cm" else ev * 10.0
        return {
            "img_definition_parameters": {
                "face_width": {"value": fv_val, "type": _unit_out(fu)},
                "bottom_to_eye": {"value": ev_val, "type": _unit_out(eu)},
            }
        }

    # Pattern F (distance between eyes + bottom_to_eye):
    # "Distance between eyes: 94pixel; Distance from the bottom of the photo to the eye line: 262pixel"
    pat_f = re.compile(
        r"Distance\s+between\s+eyes\s*:\s*(?P<dv>[0-9]+(?:\.[0-9]+)?)\s*(?P<du>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*;\s*"
        r"Distance\s+from\s+the\s+bottom\s+of\s+the\s+photo\s+to\s+the\s+eye\s+line\s*:\s*(?P<ev>[0-9]+(?:\.[0-9]+)?)\s*(?P<eu>mm|cm|inch(?:es)?|in\.?|px|pixels|pixel)\s*",
        re.IGNORECASE,
    )
    m = pat_f.fullmatch(text)
    if m:
        dv = float(m.group("dv"))
        du = _normalize_unit(m.group("du"))
        ev = float(m.group("ev"))
        eu = _normalize_unit(m.group("eu"))
        dv_val = dv if du != "cm" else dv * 10.0
        ev_val = ev if eu != "cm" else ev * 10.0
        return {
            "img_definition_parameters": {
                "distance_between_eyes": {"value": dv_val, "type": _unit_out(du)},
                "bottom_to_eye": {"value": ev_val, "type": _unit_out(eu)},
            }
        }

    raise ValueError(f"Unsupported 'Image definition parameters' format: {s!r}")


def _normalize_unit(u: str) -> str:
    u = u.lower()
    if u in ("inch", "in", "in."):
        return "inches"
    if u in ("px", "pixels", "pixel"):
        return "px"
    return u


def _unit_out(u: str) -> str:
    # Only allowed output units
    if u == "cm":
        return "mm"  # we convert cm->mm above
    return u


def transform_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    country = rec.get("country")
    h1_text = rec.get("h1_text")
    doc_type = rec.get("document_type")
    raw_table: Dict[str, str] = rec.get("doc_table") or {}
    table: Dict[str, str] = {}
    # Normalize keys: trim spaces, collapse whitespace, strip trailing '?', then apply aliases
    aliases_lower = {
        "size": "Passport picture size",
        "photo size": "Passport picture size",
        "picture size": "Passport picture size",
        "image size": "Passport picture size",
        "resolution": "Resolution (dpi)",
        "web-links to official documents": "Web links to official documents",
        "required size in kilobytes": "Required Size in Kilobytes",
    }
    for k, v in raw_table.items():
        k_norm = re.sub(r"\s+", " ", k).strip()
        k_norm = re.sub(r"\?+$", "", k_norm).strip()
        k_norm = aliases_lower.get(k_norm.lower(), k_norm)
        table[k_norm] = v

    # Allowed keys (we still ignore Background color and Document Type when present):
    allowed = {
        "Country",
        "Document Type",  # ignored (already in document_type)
        "Passport picture size",
        "Resolution (dpi)",
        "Image definition parameters",
        "Printable",
        "Suitable for online submission",
        "Web links to official documents",
        "Comments",
        "Background color",  # ignored
        "Required Size in Kilobytes",
    }
    for k in table.keys():
        if k in ("Background color", "Document Type"):
            continue
        if k not in allowed:
            raise ValueError(f"Unexpected field in doc_table: {k!r}")

    document_name = parse_document_name(h1_text, country)

    # Parse fields
    size = parse_passport_picture_size(table.get("Passport picture size"))
    dpi = parse_dpi(table.get("Resolution (dpi)"))
    img_def = parse_img_definition_params(table.get("Image definition parameters"))
    printable = to_bool(table.get("Printable"), "Printable") if "Printable" in table else False
    suitable_online = (
        to_bool(table.get("Suitable for online submission"), "Suitable for online submission")
        if "Suitable for online submission" in table
        else False
    )
    required_kb = parse_required_size_kb(table.get("Required Size in Kilobytes"))
    links_official = table.get("Web links to official documents", "")
    comments = table.get("Comments", "")
    background_color = parse_background_color(table.get("Background color"))

    out = {
        "country": country,
        "document_name": document_name,
        "document_type": doc_type,
        "passport_picture_size": size,
        "dpi": dpi,
        "required_size_in_kilobytes": required_kb,
        "background_color": background_color,
        "printable": printable,
        "suitable_for_online_submission": suitable_online,
        "web_links_to_official_documents": links_official,
        "comments": comments,
    }
    out.update(img_def)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Normalize visafoto_docs.json into structured JSON")
    p.add_argument("--input", default="visafoto_docs.json")
    p.add_argument("--output", default="visafoto_docs.normalized.json")
    p.add_argument("--limit", type=int, default=None, help="Process only first N records (for testing)")
    p.add_argument("--skip-unsupported", action="store_true", help="Skip records with unsupported formats instead of failing")
    args = p.parse_args(argv)

    with open(args.input, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("Input JSON must be a list of records")

    if args.limit is not None:
        data = data[: args.limit]

    out: List[Dict[str, Any]] = []
    skipped = 0
    for i, rec in enumerate(data, start=1):
        try:
            item = transform_record(rec)
            item["idx"] = i
            out.append(item)
        except ValueError as e:
            if args.skip_unsupported:
                skipped += 1
                continue
            raise

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

    msg = f"Wrote {len(out)} records to {args.output}"
    if skipped:
        msg += f" (skipped {skipped})"
    print(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
