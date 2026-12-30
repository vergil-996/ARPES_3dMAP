"""Offline control phrases and stable action/target bindings for cancelled task steps."""
from __future__ import annotations

import re


def phrase(text):
    """Match a whole, affirmative statement. Questions and quotes are not consent."""
    value = " ".join(str(text or "").casefold().split()).strip(".!。！ ").replace("’", "'")
    return re.sub(r"^(?:please|bitte)[, ]+|[, ]+(?:please|bitte|now|jetzt)$", "", value)


_TASK = r"(?:(?:the|this|current|entire|whole|my|all) ){0,3}(?:task|job|operation|process|execution|work)"
_AUFGABE = r"(?:(?:die|den|diese|diesen|aktuelle[n]?|ganze[n]?|gesamte[n]?) ){0,3}(?:aufgabe|auftrag|vorgang|prozess|ausführung)"
_STOP = re.compile(
    rf"(?:(?:stop|cancel|abort|end|terminate)(?: (?:{_TASK}|everything|all|it|working|running))?"
    rf"|(?:stopp|stoppe|beende|stoppen|abbrechen|abbruch|halt)(?: (?:{_AUFGABE}|alles))?"
    rf"|(?:brich|brechen sie) (?:{_AUFGABE} |alles )?ab|(?:{_AUFGABE}|alles) (?:stoppen|beenden|abbrechen))"
)
_PAUSE = re.compile(
    rf"(?:pause|hold on|wait|pause for now|pause for a moment|pause {_TASK}"
    rf"|pausieren|pausiere(?: {_AUFGABE})?|{_AUFGABE} pausieren|warte(?: kurz)?|kurz warten|unterbrechen)"
)
_RESUME = re.compile(
    rf"(?:resume|continue|go on|keep going|carry on|(?:resume|continue) {_TASK}|weiter|weiter bitte|mach weiter"
    rf"|weitermachen|fortfahren|fortsetzen|{_AUFGABE} fortsetzen|fahre? (?:mit der aufgabe )?fort|setze {_AUFGABE} fort)"
)
_SKIP = re.compile(
    r"(?:(?:skip|omit|cancel|abort|überspring(?:e|en)?) (?:only |just |nur )?"
    r"(?:(?:the|den|die|das) )?(.+?)|(?:den |die |das )?(.+?) (?:überspringen|auslassen|abbrechen)"
    r"|(?:brich|lasse?) (?:den |die |das )?(.+?) (?:ab|aus))"
)
_NEGATIVE = re.compile(r"\b(?:don't|do not|not|never|kein\w*|nicht|nie|unless|wenn|falls|if|whether|why|warum)\b")
_QUOTES = re.compile(r'["„“”«»「」『』‘\x60]|(?<!\w)\'|\'(?!\w)')
_GENERIC = {"step", "this", "this step", "current step", "it", "this one", "schritt",
            "diesen schritt", "aktuellen schritt", "diesen", "diesen schritt bitte"}
AFFIRMATIVE = {"yes", "ok", "okay", "sure", "confirm", "confirmed", "i agree", "yes please",
               "ja", "einverstanden", "bestätigen", "bestätigt", "ich bestätige", "in ordnung"}
NEGATIVE = {"no", "no thanks", "decline", "reject", "don't", "do not", "don't switch", "do not switch",
            "keep it", "leave it", "nein", "nein danke", "ablehnen", "nicht wechseln", "so lassen"}


def control(text):
    """Return command and operand, never guess from a verb embedded in user data."""
    value = phrase(text)
    if not value or len(value) > 500 or _QUOTES.search(value) or "?" in value or "？" in value:
        return "", ""
    if value.startswith(("do not export ", "don't export ")) or value in ("do not export", "don't export"):
        if re.search(r"\b(?:if|unless|until|when|whether)\b", value):
            return "", ""
        return "cancel_step", value[value.index("export"):]
    if value in ("nicht exportieren", "kein export"):
        return "cancel_step", "export"
    if _NEGATIVE.search(value):
        return "", ""
    if _STOP.fullmatch(value):
        return "stop", ""
    if _PAUSE.fullmatch(value):
        return "pause", ""
    if _RESUME.fullmatch(value):
        return "resume", ""
    value = re.sub(r"[,; ]+(?:and |und )?(?:continue(?: with the rest)?|weiter(?:machen)?|mach weiter)$", "", value)
    if value in ("skip", "skip this step", "überspringen", "auslassen", "nur diesen schritt"):
        return "cancel_step", ""
    found = _SKIP.fullmatch(value)
    if found:
        operand = next(part for part in found.groups() if part)
        return "cancel_step", "" if operand in _GENERIC else operand
    return "", ""


# Canonical actions describe execution, never translated labels or protocol strings.
_ACTIONS = {
    "export": r"导出|存为|\b(?:export(?:s|ing|ieren|iere|ier)?|ausgabe|speichern)\b",
    "denoise": r"去噪|降噪|平滑|滤波|归一化|背景扣除|拟合|\b(?:denois\w*|smooth\w*|filter\w*|normaliz\w*|"
               r"normalis\w*|fit(?:ting)?|entrausch\w*|glätt\w*|rauschunterdrückung)\b",
    "slice": r"切片|\b(?:slic\w*|schnitt\w*|schneiden)\b",
    "crop": r"裁剪|\b(?:cropp?\w*|zuschneid\w*|zuschnitt)\b",
    "integrate": r"积分|\b(?:edc|integr\w*)\b",
    "derivative": r"二阶导|\b(?:second derivative|zweite ableitung)\b",
    "levels": r"色阶|对比度|亮度|伽马|\b(?:levels?|contrast|brightness|gamma|kontrast|helligkeit|farbstufen)\b",
    "enhance": r"增强|\b(?:enhanc\w*|verstärk\w*)\b",
    "rotate": r"旋转|\b(?:rotat\w*|dreh\w*)\b",
    "select": r"选区|\b(?:select\w*|auswahl|auswählen)\b",
    "path": r"路径|折线|\b(?:path|polyline|pfad|linienzug)\b",
    "duplicate": r"复制页面|\b(?:duplicate|copy page|seite kopieren|duplizier\w*)\b",
}
_ACTION_PATTERNS = {key: re.compile(pattern, re.I) for key, pattern in _ACTIONS.items()}
_FILE = re.compile(r"([\w.-]+\.(?:csv|pdf|txt|mat|npz|svg|png|json|ai|h5))\b", re.I)
_FORMAT = re.compile(r"\b(csv|pdf|txt|mat|npz|svg|png|json|ai|h5)\b", re.I)
_PAGE = re.compile(r"(?:\bpage_id\s*[=:：#]?\s*|(?:\b(?:page|seite)|页面?)\s*[=:：#]\s*)([a-z0-9_-]+)\b", re.I)


def action_for(text):
    value = str(text or "")
    for key, pattern in _ACTION_PATTERNS.items():
        if pattern.search(value):
            return key
    return "export" if _FILE.search(value) else ""


def _target(text):
    value = str(text or "").casefold()
    filename = _FILE.search(re.sub(r"^(?:导出|存为|保存为)", "", value))
    fmt = _FORMAT.search(value)
    page = _PAGE.search(value)
    return {key: match[1] for key, match in (("filename", filename), ("fmt", fmt), ("page_id", page)) if match}


def resolve(operand, steps):
    """Use a step ID or unique target first. Never choose the first of two exports."""
    label = str(operand).strip().casefold()
    normalized = re.sub(r"^(?:step|schritt|步骤)\s*#?\s*", "", label)
    action = action_for(label)
    target = _target(label)
    matches = []
    for item in steps:
        sid = str(item.get("id") or "")
        text = str(item.get("text") or item.get("title") or "").strip()
        if not text:
            continue
        if sid and sid.casefold() == normalized:
            return [item]
        if target and any(_target(text).get(k) != v for k, v in target.items()):
            continue
        if (action and action_for(text) == action) or (label and label in text.casefold()) or not label:
            matches.append(item)
    return matches


def binding(label, *, step_id="", task_id="", scope_version=1, target=None):
    """Store immutable target keys separately from the original wording."""
    return {
        "task_id": str(task_id), "scope_version": scope_version, "step_id": str(step_id),
        "label": str(label)[:1000], "action": action_for(label),
        **(_target(label) if target is None else target),
    }


def matches_target(record, args):
    values = args.get("params") if isinstance(args.get("params"), dict) else args
    filename = str(values.get("filename") or values.get("target_path") or values.get("path") or "")
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    fmt = str(values.get("fmt") or values.get("format_id") or filename.rsplit(".", 1)[-1]).casefold()
    page = str(values.get("page_id") or "").casefold()
    for key, actual in (("filename", filename), ("fmt", fmt), ("page_id", page)):
        # Missing target information cannot establish that this is a different action.
        if record.get(key) and actual and record[key] != actual:
            return False
    return True
