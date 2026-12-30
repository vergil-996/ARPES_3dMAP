"""Check explicit scalar sums and differences in short numerical previews."""
from __future__ import annotations

from decimal import Decimal, localcontext
import re


# Never evaluate arbitrary expressions, convert units, infer a physical model or
# substitute a number into a response. Ambiguous lines are outside this check.
_NUMBER = r"[+-]?\s*\d{1,16}(?:\.\d{1,12})?"
_UNIT = r"(?:meV|eV|µeV|keV|fs|ps|ns|ms|Hz|kHz|GHz|THz|nm|µm|mm|Å|K|mV|V)"
_START = r"(?<![0-9a-zA-Z_.+*/^−-])"
_END = r"(?![0-9a-zA-Z_/^])"
_EXPRESSION = (rf"(?P<a>{_NUMBER})\s*(?P<u>{_UNIT})?\s*(?P<op>[+-])"
               rf"\s*(?P<b>{_NUMBER})\s*(?P<v>{_UNIT})?")
_VALUE = rf"(?P<result>{_NUMBER})\s*(?P<unit>{_UNIT}){_END}"
_EQUAL = re.compile(_START + _EXPRESSION + r"\s*=\s*" + _VALUE)
_FOLLOWED_BY_WORK = re.compile(_START + _VALUE + r"\s*[(（]\s*" + _EXPRESSION + r"\s*[)）；;，,]")
_SKIP = re.compile(r"错误|有误|误写|误算|反例|不等|不对|纠正|原答案|^\s*>|[≈~≠]")


def inconsistent_preview(text: str) -> bool:
    """Return true only for a clear mismatch with a displayed calculation."""
    if len(text) > 8192 or chr(96) in text:
        return False
    normalized = text.replace("**", "").translate(str.maketrans("−＋＝", "-+="))
    for line in normalized.splitlines():
        if len(line) > 1000 or _SKIP.search(line):
            continue
        line = " ".join(line.split())
        for pattern in (_EQUAL, _FOLLOWED_BY_WORK):
            for match in pattern.finditer(line):
                if any(unit and unit != match["unit"] for unit in (match["u"], match["v"])):
                    continue
                prefix = line[:match.start()].rstrip()
                if prefix.endswith(("+", "-", "*", "/", "^", "×", "÷", "±")):
                    continue
                if (prefix and prefix[-1].isdigit() and match[0].lstrip().startswith(("+", "-"))):
                    continue
                if line[match.end():].lstrip().startswith(("*", "/", "^", "×", "÷")):
                    continue
                with localcontext() as ctx:
                    ctx.prec = 40
                    a, b, result = (Decimal("".join(match[k].split())) for k in ("a", "b", "result"))
                    expected = a + b if match["op"] == "+" else a - b
                    rounding = Decimal(5).scaleb(result.as_tuple().exponent - 1)
                    if abs(expected - result) > rounding:
                        return True
    return False
