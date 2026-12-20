# -*- coding: utf-8 -*-
"""Linear-time abortable regex search, line splitting, snippet cropping, and literal edits.

Pure standard library (no Qt, no external regex packages). The regex engine uses a
Pike VM over a Thompson NFA so worst-case patterns cannot trigger catastrophic
backtracking and single-line matching aborts promptly on timeout or cancellation.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from bandscope.kernel.projects import (
    MAX_TEXT_FILE_BYTES,
    ProjectError,
    decode_strict_utf8,
)

from .jobs import cancel_requested

MAX_RECEIPT_BYTES = 32 * 1024
DEFAULT_REGEX_BUDGET_S = 2.0
MAX_READ_RANGE_LINES = 200
MAX_CONTEXT_LINE_CHARS = 240
MAX_NFA_STATES = 2048
MAX_QUANTIFIER_REPEAT = 256

_LINE_SPLIT_RE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+")
_BARE_LF_RE = re.compile(r"(?<!\r)\n")
_WORD_CHAR_RE = re.compile(r"\w")
_DIGIT_CHAR_RE = re.compile(r"\d")


class RegexCompileError(ValueError):
    """Invalid or unsupported regex pattern."""


class RegexTimeout(Exception):
    """Raised when regex matching exceeds its time budget."""


class RegexCancelled(Exception):
    """Raised when regex matching is cancelled."""


def compact_json_bytes(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def split_lines_keepends(text: str) -> List[str]:
    """Split on CRLF/LF/CR preserving endings; a trailing newline does not add an extra line."""
    if not text:
        return []
    return _LINE_SPLIT_RE.findall(text)


def strip_line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


def crop_line(
    line_text: str,
    match_start: Optional[int] = None,
    match_end: Optional[int] = None,
    max_chars: int = MAX_CONTEXT_LINE_CHARS,
) -> str:
    """Crop one line to at most max_chars, centering around the match when provided."""
    if len(line_text) <= max_chars:
        return line_text
    if max_chars <= 1:
        return "…"[:max_chars]
    if match_start is None or match_end is None:
        return line_text[: max_chars - 1] + "…"
    m_start = max(0, min(len(line_text), int(match_start)))
    m_end = max(m_start, min(len(line_text), int(match_end)))
    budget = max_chars - 2  # reserve room for leading/trailing ellipsis
    match_len = m_end - m_start
    if match_len >= budget:
        left = m_start
        right = left + budget
    else:
        pad = budget - match_len
        left = m_start - (pad // 2)
        right = m_end + (pad - pad // 2)
        if left < 0:
            right = min(len(line_text), right - left)
            left = 0
        if right > len(line_text):
            left = max(0, left - (right - len(line_text)))
            right = len(line_text)
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(line_text) else ""
    room = max_chars - len(prefix) - len(suffix)
    body = line_text[left : left + room]
    return prefix + body + suffix


# --------------------------------------------------------------------------- Character matchers
def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum() or bool(_WORD_CHAR_RE.fullmatch(ch))


def _is_digit_char(ch: str) -> bool:
    return ("0" <= ch <= "9") or bool(_DIGIT_CHAR_RE.fullmatch(ch))


def _make_shorthand(code: str) -> Callable[[str], bool]:
    if code == "d":
        return _is_digit_char
    if code == "D":
        return lambda ch: not _is_digit_char(ch)
    if code == "w":
        return _is_word_char
    if code == "W":
        return lambda ch: not _is_word_char(ch)
    if code == "s":
        return str.isspace
    if code == "S":
        return lambda ch: not ch.isspace()
    raise RegexCompileError(f"未知转义类：\\{code}")


# --------------------------------------------------------------------------- NFA instructions
_OP_MATCH = "match"
_OP_CHAR = "char"
_OP_PRED = "pred"
_OP_ANY = "any"
_OP_SPLIT = "split"
_OP_JMP = "jmp"
_OP_ASSERT = "assert"
_OP_SAVE = "save"


@dataclass
class _Inst:
    op: str
    arg: Any = None
    out: int = -1
    out2: int = -1


# --------------------------------------------------------------------------- AST nodes
@dataclass
class _Node:
    kind: str
    value: Any = None


def _is_quantifier_start(ch: str) -> bool:
    return ch in "*+?{"


class _RegexParser:
    def __init__(self, pattern: str) -> None:
        self.pattern = pattern
        self.pos = 0
        self.length = len(pattern)
        self.state_estimate = 0

    def _bump(self, n: int = 1) -> None:
        self.state_estimate += n
        if self.state_estimate > MAX_NFA_STATES * 4:
            raise RegexCompileError("正则表达式过于复杂。")

    def _peek(self) -> str:
        return self.pattern[self.pos] if self.pos < self.length else ""

    def _advance(self) -> str:
        ch = self.pattern[self.pos]
        self.pos += 1
        return ch

    def parse(self) -> _Node:
        if "\n" in self.pattern or "\r" in self.pattern:
            raise RegexCompileError("不支持跨行正则表达式。")
        node = self._parse_alt()
        if self.pos != self.length:
            ch = self._peek()
            if ch == ")":
                raise RegexCompileError("未匹配的右括号 ')'。")
            raise RegexCompileError(f"无法解析的字符：{ch!r}")
        return node

    def _parse_alt(self) -> _Node:
        branches = [self._parse_seq()]
        while self._peek() == "|":
            self._advance()
            branches.append(self._parse_seq())
        if len(branches) == 1:
            return branches[0]
        return _Node("alt", branches)

    def _parse_seq(self) -> _Node:
        items: List[_Node] = []
        while self.pos < self.length and self._peek() not in "|)":
            items.append(self._parse_repeat())
        if not items:
            return _Node("empty")
        if len(items) == 1:
            return items[0]
        return _Node("seq", items)

    def _parse_repeat(self) -> _Node:
        atom = self._parse_atom()
        ch = self._peek()
        if ch == "":
            return atom
        min_r: Optional[int] = None
        max_r: Optional[int] = None
        if ch == "*":
            self._advance()
            min_r, max_r = 0, None
        elif ch == "+":
            self._advance()
            min_r, max_r = 1, None
        elif ch == "?":
            self._advance()
            min_r, max_r = 0, 1
        elif ch == "{":
            parsed = self._try_parse_brace()
            if parsed is not None:
                min_r, max_r = parsed
        if min_r is None:
            return atom
        if atom.kind == "assert":
            raise RegexCompileError("不能对零宽断言使用量词。")
        lazy = False
        nxt = self._peek()
        if nxt == "?":
            self._advance()
            lazy = True
        elif nxt and nxt in "*+{":
            raise RegexCompileError("不支持的连续或占有量词。")
        if min_r > MAX_QUANTIFIER_REPEAT or (max_r is not None and max_r > MAX_QUANTIFIER_REPEAT):
            raise RegexCompileError(f"量词重复次数不能超过 {MAX_QUANTIFIER_REPEAT}。")
        if max_r is not None and max_r < min_r:
            raise RegexCompileError("量词范围非法（上限小于下限）。")
        self._bump(max(min_r, max_r or min_r, 1))
        return _Node("repeat", (atom, min_r, max_r, lazy))

    def _try_parse_brace(self) -> Optional[Tuple[int, Optional[int]]]:
        saved = self.pos
        self._advance()  # '{'
        start = self.pos
        while self.pos < self.length and self.pattern[self.pos].isascii() and self.pattern[self.pos].isdigit():
            self.pos += 1
        if self.pos == start:
            self.pos = saved
            raise RegexCompileError("非法的 '{' 量词。")
        min_val = int(self.pattern[start : self.pos])
        max_val: Optional[int] = min_val
        if self._peek() == ",":
            self._advance()
            m_start = self.pos
            while self.pos < self.length and self.pattern[self.pos].isascii() and self.pattern[self.pos].isdigit():
                self.pos += 1
            if self.pos == m_start:
                max_val = None
            else:
                max_val = int(self.pattern[m_start : self.pos])
        if self._peek() != "}":
            self.pos = saved
            raise RegexCompileError("未闭合的 '{' 量词。")
        self._advance()  # '}'
        return min_val, max_val

    def _parse_atom(self) -> _Node:
        ch = self._peek()
        if ch and ch in "*+?":
            raise RegexCompileError(f"量词 '{ch}' 前缺少匹配项。")
        if ch == ".":
            self._advance()
            return _Node("any")
        if ch == "^":
            self._advance()
            return _Node("assert", "start")
        if ch == "$":
            self._advance()
            return _Node("assert", "end")
        if ch == "(":
            return self._parse_group()
        if ch == "[":
            return self._parse_class()
        if ch == "\\":
            return self._parse_escape()
        if ch == "{":
            raise RegexCompileError("量词 '{' 前缺少匹配项。")
        self._advance()
        return _Node("char", ch)

    def _parse_group(self) -> _Node:
        self._advance()  # '('
        if self._peek() == "?":
            self._advance()
            nxt = self._peek()
            if nxt == ":":
                self._advance()
            else:
                raise RegexCompileError("不支持环视、命名分组或内联标志。")
        inner = self._parse_alt()
        if self._peek() != ")":
            raise RegexCompileError("未闭合的分组 '('。")
        self._advance()
        return inner

    def _parse_escape(self) -> _Node:
        self._advance()  # '\\'
        if self.pos >= self.length:
            raise RegexCompileError("模式不能以单个反斜杠结尾。")
        code = self._advance()
        if code in "nrvf":
            if code in "nr":
                raise RegexCompileError("不支持跨行转义 \\n / \\r。")
            return _Node("char", {"v": "\v", "f": "\f"}[code])
        if code == "t":
            return _Node("char", "\t")
        if code in "dDwWsS":
            return _Node("pred", _make_shorthand(code))
        if code == "A":
            return _Node("assert", "start")
        if code == "Z":
            return _Node("assert", "end")
        if code == "b":
            return _Node("assert", "word_boundary")
        if code == "B":
            return _Node("assert", "not_word_boundary")
        if code.isascii() and code.isdigit():
            raise RegexCompileError("不支持反向引用。")
        if code in "xXuU":
            return _Node("char", self._parse_hex_escape(code))
        return _Node("char", code)

    def _parse_hex_escape(self, kind: str) -> str:
        width = {"x": 2, "u": 4, "U": 8}.get(kind, 0)
        if width == 0 or self.pos + width > self.length:
            raise RegexCompileError(f"非法的 \\{kind} 转义。")
        digits = self.pattern[self.pos : self.pos + width]
        try:
            codepoint = int(digits, 16)
            if codepoint > 0x10FFFF:
                raise ValueError("out of range")
            ch = chr(codepoint)
        except ValueError as exc:
            raise RegexCompileError(f"非法的 \\{kind} 转义。") from exc
        if ch in ("\n", "\r"):
            raise RegexCompileError("不支持跨行转义。")
        self.pos += width
        return ch

    def _parse_class(self) -> _Node:
        self._advance()  # '['
        negated = False
        if self._peek() == "^":
            negated = True
            self._advance()
        chars = set()
        ranges: List[Tuple[str, str]] = []
        preds: List[Callable[[str], bool]] = []
        first = True
        while self.pos < self.length:
            ch = self._peek()
            if ch == "]" and not first:
                self._advance()
                break
            first = False
            start_item = self._parse_class_item()
            if start_item[0] == "pred":
                preds.append(start_item[1])
                continue
            start_ch = start_item[1]
            if self._peek() == "-" and self.pos + 1 < self.length and self.pattern[self.pos + 1] != "]":
                self._advance()  # '-'
                end_item = self._parse_class_item()
                if end_item[0] != "char":
                    raise RegexCompileError("字符类范围端点不能是转义类别。")
                end_ch = end_item[1]
                if ord(start_ch) > ord(end_ch):
                    raise RegexCompileError("字符类范围顺序非法。")
                ranges.append((start_ch, end_ch))
            else:
                chars.add(start_ch)
        else:
            raise RegexCompileError("未闭合的字符类 '['。")
        frozen_chars = frozenset(chars)
        frozen_ranges = tuple(ranges)
        frozen_preds = tuple(preds)

        def _match(candidate: str) -> bool:
            hit = candidate in frozen_chars
            if not hit and frozen_ranges:
                code = ord(candidate)
                for low, high in frozen_ranges:
                    if ord(low) <= code <= ord(high):
                        hit = True
                        break
            if not hit and frozen_preds:
                for fn in frozen_preds:
                    if fn(candidate):
                        hit = True
                        break
            return (not hit) if negated else hit

        return _Node("pred", _match)

    def _parse_class_item(self) -> Tuple[str, Any]:
        ch = self._advance()
        if ch == "\\":
            if self.pos >= self.length:
                raise RegexCompileError("字符类内反斜杠不完整。")
            code = self._advance()
            if code in "dDwWsS":
                return ("pred", _make_shorthand(code))
            if code == "t":
                return ("char", "\t")
            if code == "n":
                return ("char", "\n")
            if code == "r":
                return ("char", "\r")
            if code in "xXuU":
                return ("char", self._parse_hex_escape(code))
            return ("char", code)
        return ("char", ch)


class _Compiler:
    def __init__(self) -> None:
        self.code: List[_Inst] = []

    def _emit(self, inst: _Inst) -> int:
        if len(self.code) >= MAX_NFA_STATES:
            raise RegexCompileError("正则表达式过于复杂（状态数超过上限）。")
        idx = len(self.code)
        self.code.append(inst)
        return idx

    def compile(self, ast_node: _Node) -> List[_Inst]:
        # Unanchored leftmost-first prefix: (?:.*?)(<pattern>)
        # Implement via: save(0), <pattern>, save(1), match
        # Wait: prepend lazy .*? loop and save(0)/save(1) around the actual pattern.
        prefix_split = self._emit(_Inst(_OP_SPLIT, out=-1, out2=-1))
        prefix_any = self._emit(_Inst(_OP_ANY, out=prefix_split))
        save0 = self._emit(_Inst(_OP_SAVE, arg=0, out=-1))
        self.code[prefix_split].out = save0
        self.code[prefix_split].out2 = prefix_any

        body_start, body_exits = self._compile_node(ast_node)
        self.code[save0].out = body_start
        save1 = self._emit(_Inst(_OP_SAVE, arg=1, out=-1))
        self._patch(body_exits, save1)
        match_idx = self._emit(_Inst(_OP_MATCH))
        self.code[save1].out = match_idx
        return self.code

    def _patch(self, exits: Sequence[Tuple[int, str]], target: int) -> None:
        for idx, attr in exits:
            setattr(self.code[idx], attr, target)

    def _compile_node(self, node: _Node) -> Tuple[int, List[Tuple[int, str]]]:
        kind = node.kind
        if kind == "empty":
            idx = self._emit(_Inst(_OP_JMP, out=-1))
            return idx, [(idx, "out")]
        if kind == "char":
            idx = self._emit(_Inst(_OP_CHAR, arg=node.value, out=-1))
            return idx, [(idx, "out")]
        if kind == "any":
            idx = self._emit(_Inst(_OP_ANY, out=-1))
            return idx, [(idx, "out")]
        if kind == "pred":
            idx = self._emit(_Inst(_OP_PRED, arg=node.value, out=-1))
            return idx, [(idx, "out")]
        if kind == "assert":
            idx = self._emit(_Inst(_OP_ASSERT, arg=node.value, out=-1))
            return idx, [(idx, "out")]
        if kind == "seq":
            start = -1
            prev_exits: List[Tuple[int, str]] = []
            for item in node.value:
                s, exits = self._compile_node(item)
                if start == -1:
                    start = s
                else:
                    self._patch(prev_exits, s)
                prev_exits = exits
            return start, prev_exits
        if kind == "alt":
            branches = node.value
            all_exits: List[Tuple[int, str]] = []
            cur_start, cur_exits = self._compile_node(branches[-1])
            all_exits.extend(cur_exits)
            for branch in reversed(branches[:-1]):
                b_start, b_exits = self._compile_node(branch)
                split_idx = self._emit(_Inst(_OP_SPLIT, out=b_start, out2=cur_start))
                all_exits.extend(b_exits)
                cur_start = split_idx
            return cur_start, all_exits
        if kind == "repeat":
            atom, min_r, max_r, lazy = node.value
            return self._compile_repeat(atom, min_r, max_r, lazy)
        raise RegexCompileError(f"未知语法节点：{kind}")

    def _compile_repeat(
        self,
        atom: _Node,
        min_r: int,
        max_r: Optional[int],
        lazy: bool,
    ) -> Tuple[int, List[Tuple[int, str]]]:
        start = -1
        prev_exits: List[Tuple[int, str]] = []

        def _append_seq(s: int, exits: List[Tuple[int, str]]) -> None:
            nonlocal start, prev_exits
            if start == -1:
                start = s
            else:
                self._patch(prev_exits, s)
            prev_exits = exits

        for _ in range(min_r):
            s, exits = self._compile_node(atom)
            _append_seq(s, exits)

        if max_r is None:
            # Unbounded tail: (atom)* or (atom)*?
            split_idx = self._emit(_Inst(_OP_SPLIT, out=-1, out2=-1))
            a_start, a_exits = self._compile_node(atom)
            self._patch(a_exits, split_idx)
            if lazy:
                self.code[split_idx].out2 = a_start
                tail_exits = [(split_idx, "out")]
            else:
                self.code[split_idx].out = a_start
                tail_exits = [(split_idx, "out2")]
            _append_seq(split_idx, tail_exits)
        else:
            for _ in range(max_r - min_r):
                split_idx = self._emit(_Inst(_OP_SPLIT, out=-1, out2=-1))
                a_start, a_exits = self._compile_node(atom)
                if lazy:
                    self.code[split_idx].out2 = a_start
                    tail_exits = [(split_idx, "out")] + a_exits
                else:
                    self.code[split_idx].out = a_start
                    tail_exits = a_exits + [(split_idx, "out2")]
                _append_seq(split_idx, tail_exits)

        if start == -1:
            idx = self._emit(_Inst(_OP_JMP, out=-1))
            return idx, [(idx, "out")]
        return start, prev_exits


def _check_assert(kind: str, text: str, pos: int) -> bool:
    if kind == "start":
        return pos == 0
    if kind == "end":
        return pos == len(text)
    if kind == "word_boundary":
        left = _is_word_char(text[pos - 1]) if pos > 0 else False
        right = _is_word_char(text[pos]) if pos < len(text) else False
        return left != right
    if kind == "not_word_boundary":
        left = _is_word_char(text[pos - 1]) if pos > 0 else False
        right = _is_word_char(text[pos]) if pos < len(text) else False
        return left == right
    return False


class _PikeMatcher:
    def __init__(self, program: List[_Inst]) -> None:
        self._program = program

    def search_line(
        self,
        line: str,
        *,
        deadline: Optional[float] = None,
        cancel_token: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Optional[Tuple[int, int]]:
        program = self._program
        n = len(line)
        ops_since_check = 0

        def _guard() -> None:
            nonlocal ops_since_check
            ops_since_check += 1
            if ops_since_check < 64:
                return
            ops_since_check = 0
            if cancel_requested(cancel_token):
                raise RegexCancelled()
            if deadline is not None and clock() >= deadline:
                raise RegexTimeout()

        def _add_thread(
            threads: List[Tuple[int, Tuple[int, int]]],
            seen: set,
            pc: int,
            saved: Tuple[int, int],
            pos: int,
        ) -> None:
            # Explicit stack avoids Python recursion limits on large alternations.
            stack: List[Tuple[int, Tuple[int, int]]] = [(pc, saved)]
            while stack:
                _guard()
                cur_pc, cur_saved = stack.pop()
                if cur_pc in seen:
                    continue
                seen.add(cur_pc)
                inst = program[cur_pc]
                op = inst.op
                if op == _OP_JMP:
                    stack.append((inst.out, cur_saved))
                elif op == _OP_SPLIT:
                    # Push out2 first so out is processed with higher priority (leftmost-first).
                    stack.append((inst.out2, cur_saved))
                    stack.append((inst.out, cur_saved))
                elif op == _OP_SAVE:
                    if inst.arg == 0:
                        nxt_saved = (pos, cur_saved[1])
                    else:
                        nxt_saved = (cur_saved[0], pos)
                    stack.append((inst.out, nxt_saved))
                elif op == _OP_ASSERT:
                    if _check_assert(inst.arg, line, pos):
                        stack.append((inst.out, cur_saved))
                else:
                    threads.append((cur_pc, cur_saved))

        # Check cancel/deadline at the start of every line too.
        if cancel_requested(cancel_token):
            raise RegexCancelled()
        if deadline is not None and clock() >= deadline:
            raise RegexTimeout()

        current: List[Tuple[int, Tuple[int, int]]] = []
        seen_cur: set = set()
        _add_thread(current, seen_cur, 0, (-1, -1), 0)
        best: Optional[Tuple[int, int]] = None

        for pos in range(n + 1):
            if cancel_requested(cancel_token):
                raise RegexCancelled()
            if deadline is not None and clock() >= deadline:
                raise RegexTimeout()
            ch = line[pos] if pos < n else ""
            nxt: List[Tuple[int, Tuple[int, int]]] = []
            seen_nxt: set = set()
            for pc, saved in current:
                _guard()
                inst = program[pc]
                op = inst.op
                if op == _OP_MATCH:
                    best = saved
                    # In leftmost-first Pike VM, any lower-priority thread is discarded.
                    break
                if pos == n:
                    continue
                if op == _OP_CHAR:
                    if ch == inst.arg:
                        _add_thread(nxt, seen_nxt, inst.out, saved, pos + 1)
                elif op == _OP_ANY:
                    if ch not in ("\n", "\r"):
                        _add_thread(nxt, seen_nxt, inst.out, saved, pos + 1)
                elif op == _OP_PRED:
                    if inst.arg(ch):
                        _add_thread(nxt, seen_nxt, inst.out, saved, pos + 1)
            if best is not None:
                # If no higher-priority thread remains ahead of the match, wait — we already
                # broke out of current on the highest-priority MATCH, but threads in `nxt` came
                # from HIGHER-priority threads earlier in `current` and might find an earlier/longer match.
                if not nxt:
                    return best
            if not nxt and best is not None:
                return best
            if not nxt:
                break
            current = nxt
        return best


class LineMatcher:
    """Line-by-line literal or linear-time regex matcher with timeout & cancellation."""

    def __init__(self, query: str, *, regex: bool = False) -> None:
        self.query = query
        self.regex = bool(regex)
        self._pike: Optional[_PikeMatcher] = None
        if self.regex:
            # First syntax validation via Python's parser helper? Use our own strict parser
            # so unsupported constructs fail cleanly and compiled NFA matches exact semantics.
            ast_node = _RegexParser(query).parse()
            program = _Compiler().compile(ast_node)
            self._pike = _PikeMatcher(program)

    def search_line(
        self,
        line: str,
        *,
        deadline: Optional[float] = None,
        cancel_token: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Optional[Tuple[int, int]]:
        if cancel_requested(cancel_token):
            raise RegexCancelled()
        if deadline is not None and clock() >= deadline:
            raise RegexTimeout()
        if not self.regex:
            pos = line.find(self.query)
            if pos < 0:
                return None
            return pos, pos + len(self.query)
        assert self._pike is not None
        return self._pike.search_line(line, deadline=deadline, cancel_token=cancel_token, clock=clock)


def compile_line_matcher(query: str, *, regex: bool = False) -> LineMatcher:
    return LineMatcher(query, regex=regex)


# --------------------------------------------------------------------------- Literal edits
def _first_eol(text: str) -> str:
    idx_n = text.find("\n")
    idx_r = text.find("\r")
    if idx_n < 0 and idx_r < 0:
        return "\n"
    if idx_r >= 0 and (idx_n < 0 or idx_r < idx_n):
        if idx_r + 1 < len(text) and text[idx_r + 1] == "\n":
            return "\r\n"
        return "\r"
    return "\n"


def _local_eol(old_text: str, default_eol: str) -> str:
    if "\r\n" in old_text:
        return "\r\n"
    if "\n" in old_text:
        return "\n"
    if "\r" in old_text:
        return "\r"
    return default_eol


def _normalize_inserted_eol(new_text: str, eol: str) -> str:
    if eol == "\r\n":
        return _BARE_LF_RE.sub("\r\n", new_text)
    return new_text


def apply_literal_edits(
    raw_bytes: bytes,
    edits: Sequence[Mapping[str, Any]],
    *,
    max_bytes: int = MAX_TEXT_FILE_BYTES,
) -> Tuple[bytes, int]:
    """Apply 1..8 non-overlapping unique literal edits simultaneously against original bytes."""
    text, has_bom = decode_strict_utf8(raw_bytes)
    default_eol = _first_eol(text)
    spans: List[Tuple[int, int, str, int]] = []
    for idx, edit in enumerate(edits, 1):
        old_text = str(edit.get("old_text") or "")
        new_text = str(edit.get("new_text") if edit.get("new_text") is not None else "")
        if not old_text.strip():
            raise ProjectError(
                "invalid_arguments",
                "old_text 必须包含非空白字符。",
                details={"reason": "no_match", "edit_index": idx, "field": "edits"},
            )
        if old_text == new_text:
            raise ProjectError(
                "invalid_arguments",
                f"第 {idx} 项替换前后内容完全相同。",
                details={
                    "reason": "no_change",
                    "edit_index": idx,
                    "field": "edits",
                    "next_action": "请检查并修正该替换项，不要提交无变化的编辑。",
                },
            )
        first = text.find(old_text)
        if first < 0:
            raise ProjectError(
                "invalid_arguments",
                f"第 {idx} 项旧文本未精确匹配。",
                details={
                    "reason": "no_match",
                    "edit_index": idx,
                    "field": "edits",
                    "next_action": "请重读目标行并扩大上下文后重试（区分大小写、缩进与行尾）。",
                },
            )
        second = text.find(old_text, first + 1)
        if second >= 0:
            raise ProjectError(
                "invalid_arguments",
                f"第 {idx} 项旧文本匹配到多处。",
                details={
                    "reason": "multiple_matches",
                    "edit_index": idx,
                    "field": "edits",
                    "next_action": "请扩大旧文本上下文（例如包含函数签名）以唯一确定修改位置。",
                },
            )
        eol = _local_eol(old_text, default_eol)
        replacement = _normalize_inserted_eol(new_text, eol)
        spans.append((first, first + len(old_text), replacement, idx))

    spans.sort(key=lambda item: (item[0], item[1]))
    for prev, curr in zip(spans, spans[1:]):
        if prev[1] > curr[0]:
            raise ProjectError(
                "invalid_arguments",
                f"第 {prev[3]} 项与第 {curr[3]} 项编辑区间重叠。",
                details={
                    "reason": "overlap",
                    "edit_index": max(prev[3], curr[3]),
                    "field": "edits",
                    "next_action": "请合并重叠的编辑或调整上下文范围后重试。",
                },
            )

    parts: List[str] = []
    cursor = 0
    for start, end, replacement, _idx in spans:
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    updated_text = "".join(parts)
    new_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + updated_text.encode("utf-8")
    if len(new_bytes) > int(max_bytes):
        raise ProjectError(
            "limit",
            f"修改后文件大小超过编辑上限（{int(max_bytes)} 字节）。",
            details={"reason": "file_too_large"},
        )
    return new_bytes, len(edits)


__all__ = [
    "DEFAULT_REGEX_BUDGET_S",
    "MAX_CONTEXT_LINE_CHARS",
    "MAX_READ_RANGE_LINES",
    "MAX_RECEIPT_BYTES",
    "LineMatcher",
    "RegexCancelled",
    "RegexCompileError",
    "RegexTimeout",
    "apply_literal_edits",
    "compact_json_bytes",
    "compile_line_matcher",
    "crop_line",
    "split_lines_keepends",
    "strip_line_ending",
]
