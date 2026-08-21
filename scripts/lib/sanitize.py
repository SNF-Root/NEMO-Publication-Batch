import html
import re
import unicodedata

TAG_RE = re.compile(r"<[^>]+>")

# The source .docx renders some special characters as their LaTeX/unicode-math
# macro name wrapped in "$...$" (Word's equation "linear format" shorthand)
LATEX_ESCAPE_MAP = {
    r"$\less$": "<",
    r"$\greater$": ">",
}

_GREEK_LETTER_NAMES = [
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta",
    "iota", "kappa", "lambda", "mu", "nu", "xi", "omicron", "pi", "rho",
    "sigma", "tau", "upsilon", "phi", "chi", "psi", "omega",
]
for _name in _GREEK_LETTER_NAMES:
    # Unicode's character name for this one is "LAMDA", not "LAMBDA".
    _unicode_letter_name = "LAMDA" if _name == "lambda" else _name.upper()
    _lower = unicodedata.lookup(f"GREEK SMALL LETTER {_unicode_letter_name}")
    _upper = unicodedata.lookup(f"GREEK CAPITAL LETTER {_unicode_letter_name}")
    LATEX_ESCAPE_MAP[rf"$\{_name}$"] = _lower
    LATEX_ESCAPE_MAP[rf"$\up{_name}$"] = _lower  # unicode-math upright variant
    LATEX_ESCAPE_MAP[rf"$\{_name.capitalize()}$"] = _upper

_VARIANT_GREEK = {
    "varepsilon": "GREEK LUNATE EPSILON SYMBOL",
    "vartheta": "GREEK THETA SYMBOL",
    "varkappa": "GREEK KAPPA SYMBOL",
    "varpi": "GREEK PI SYMBOL",
    "varrho": "GREEK RHO SYMBOL",
    "varsigma": "GREEK SMALL LETTER FINAL SIGMA",
    "varphi": "GREEK SMALL LETTER PHI",
}
for _name, _unicode_name in _VARIANT_GREEK.items():
    LATEX_ESCAPE_MAP[rf"$\{_name}$"] = unicodedata.lookup(_unicode_name)

_MATH_SYMBOLS = {
    "times": "×", "pm": "±", "mp": "∓", "cdot": "·", "circ": "∘",
    "degree": "°", "deg": "°",
    "leq": "≤", "geq": "≥", "neq": "≠", "approx": "≈", "sim": "∼",
    "equiv": "≡", "propto": "∝",
    "infty": "∞", "partial": "∂", "nabla": "∇",
    "sum": "∑", "prod": "∏", "int": "∫",
    "rightarrow": "→", "to": "→", "leftarrow": "←", "leftrightarrow": "↔",
    "Rightarrow": "⇒", "Leftarrow": "⇐", "Leftrightarrow": "⇔",
    "angle": "∠", "perp": "⊥", "parallel": "∥",
    "forall": "∀", "exists": "∃", "in": "∈", "notin": "∉",
    "subset": "⊂", "supset": "⊃", "cup": "∪", "cap": "∩", "emptyset": "∅",
    "hbar": "ℏ", "ell": "ℓ",
    "AA": "Å",  # angstrom
}
for _name, _char in _MATH_SYMBOLS.items():
    LATEX_ESCAPE_MAP[rf"$\{_name}$"] = _char

LATEX_ESCAPE_RE = re.compile("|".join(re.escape(k) for k in LATEX_ESCAPE_MAP))


def strip_markup(text: str) -> str:
    """Strip embedded XML/HTML tags (e.g. MathML in publisher titles) down
    to their text content, decode LaTeX-shorthand escapes, unescape
    entities, and collapse whitespace."""
    if not text:
        return ""
    text = LATEX_ESCAPE_RE.sub(lambda m: LATEX_ESCAPE_MAP[m.group(0)], text)
    text = TAG_RE.sub("", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()
