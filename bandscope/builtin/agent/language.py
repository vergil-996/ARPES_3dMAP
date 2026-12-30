"""Turn-local reply language. Do not rewrite history or the tool protocol."""
from __future__ import annotations

import re

from bandscope.core.i18n import current_language, tr


def ui(source, **values):
    return tr(source, scope="builtin.agent", **values)


_LANGUAGES = {
    "zh": r"(?:简体)?中文|汉语|普通话|chinese|chinesisch",
    "en": r"英文|英语|english|englisch",
    "de": r"德文|德语|deutsch|german",
}
_NAMES = {"zh": "中文", "en": "英语", "de": "德语"}
_QUOTED = re.compile(
    r'\x60{3}.*?\x60{3}|[“「『„«"]([^”」』“»"\n]+)[”」』“»"]|(?<!\w)‘[^’\n]*’|(?<!\w)\'[^\'\n]*\'|'
    r'\x60[^\x60]+\x60|https?://\S+', re.S,
)
_REQUEST = re.compile(
    r"(?:用|以|使用|改用|切换到|请用)\s*(?P<zh>简体中文|中文|汉语|普通话|英文|英语|德文|德语|english|german|deutsch)"
    r"\s*(?:来)?(?:回答|回复|答复|解释|交流|说明|作答|输出|写|讲解|说|[，,。.!！]|$)"
    r"|(?:回答|回复|答复|请说|请讲|请使用|语言)[：:\s]*(?:用|为)?\s*(?P<post>中文|汉语|英文|英语|德文|德语)"
    r"|(?:\b(?:answer|respond|reply|explain|write|speak|output|use|antworte(?:n)?|erklär[et]?|schreib[et]?|sprich)"
    r"(?:\s+(?:me|to me|mir|sie|bitte|please|this|es|das|dies|it|in|auf)){0,5}\s+"
    r"|(?:^|[,;.!?，。]\s*)(?:please\s+|bitte\s+)?(?:in|auf)\s+)"
    r"(?P<latin>english|german|chinese|englisch|deutsch|chinesisch)\b"
    r"|(?P<only>english|german|chinese|englisch|deutsch|chinesisch)\s+(?:please|bitte|only|antworten|schreiben)\b",
    re.I,
)
_GERMAN = re.compile(
    r"\b(?:der|das|die|dem|den|ein|eine[nrm]?|mein|meine|ist|sind|wie|warum|was|wo|wer|welche\w*|"
    r"wieso|wieviel|und|oder|von|zu[mr]?|aus|auf|bitte|für|mit|mir|ich|du|dein|haben|kannst|können|"
    r"erklär\w*|zeig\w*|gib|berechn\w*|analysier\w*|exportier\w*|öffne\w*|bestimme\w*|erstelle\w*|"
    r"weiter|fortsetzen|hilfe|danke|hallo|ja|nein|daten|spektr\w*|energie|intensität|abbildung|kurve[n]?|"
    r"aufgabe|überspring\w*|vergleiche|nicht|mach\w*|antworte\w*|fertig|schritt)\b|[äöüß]", re.I,
)
_ENGLISH = re.compile(
    r"\b(?:the|an|this|that|these|a|is|are|would|can|could|how|when|why|where|which|what|who|"
    r"please|show|explain|me|i|my|you|your|to|in|of|for|by|from|and|on|or|with|do|does|did|not|"
    r"make|create|plot|load|open|draw|compare|analy[sz]e|calculate|compute|find|fit|measure|slice|save|"
    r"export|integrate|select|give|list|write|help|data|spectrum|spectra|intensity|energy|axis|continue|"
    r"resume|cancel|pause|stop|skip|task|yes|no|hello|hi|thanks|thank|done|progress)\b", re.I,
)


def explicit_language(text):
    """Only use an explicit language request from user prose, never quoted data."""
    value = _QUOTED.sub(" ", str(text or ""))
    requested = ""
    for match in _REQUEST.finditer(value):
        if re.search(r"(?:不要|不用|不|别|勿|do not|don't|not|nicht|kein)\s*$",
                     value[:match.start()], re.I):
            continue
        name = match.group(match.lastgroup)
        for code, pattern in _LANGUAGES.items():
            if re.fullmatch(pattern, name, re.I):
                requested = code
    return requested


def reply_language(question, fallback=None):
    """Provide a deterministic hint, leaving ambiguous scientific notation to the UI locale."""
    requested = explicit_language(question)
    if requested:
        return requested
    prose = _QUOTED.sub(" ", str(question or ""))
    prose = re.sub(r"\b[\w.-]+\.(?:csv|py|npz|mat|pdf|svg|png|txt|json|h5)\b", "", prose, flags=re.I)
    if re.search(r"[\u3400-\u9fff]", prose):
        return "zh"
    german = len(_GERMAN.findall(prose))
    english = len(_ENGLISH.findall(prose))
    if german and german >= english:
        return "de"
    if english:
        return "en"
    return fallback if fallback in _NAMES else current_language()


def language_instruction(code):
    return (
        "回复语言：优先遵循用户明确指定的语言，否则跟随本轮用户提问的语言，无法判断时使用界面语言。"
        f"本轮建议使用{_NAMES[code]}。提问卡、计划和解释遵循相同规则。"
        "不翻译用户原文、文件名、单位、工具名、参数键、枚举值及 ID。"
    )


def language_name(code):
    return _NAMES[code]
