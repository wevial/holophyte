import re

_JS_QUOTED = re.compile(r"""(['"])(?:(?!\1)[^\\\n]|\\[\s\S])*\1""")
_TRIVIA = re.compile(r"\s*+(?:(?://[^\n]*+|/\*(?:[^*]|\*(?!/))*+\*/)\s*+)*+")
_JS_SKIPPED = re.compile(
    _JS_QUOTED.pattern + r"|//[^\n]*+|/\*(?:[^*]|\*(?!/))*+\*/")
_JS_REGEX = re.compile(
    r"/(?![/*])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*")
_JS_NUMBER = re.compile(
    r"0[xX][0-9a-fA-F][0-9a-fA-F_]*n?|0[bB][01][01_]*n?|0[oO][0-7][0-7_]*n?"
    r"|(?:[0-9][0-9_]*(?:\.(?:[0-9][0-9_]*)?)?|\.[0-9][0-9_]*)"
    r"(?:[eE][+-]?[0-9][0-9_]*)?n?")
_EXPR_AFTER = frozenset([*"(,=:[!&|?{};+-*%^~<>/", "=>", "...", "<<",
                         "return", "typeof", "case", "do", "else", "in", "of",
                         "new", "delete", "void", "throw", "instanceof",
                         "yield", "await", "default"])
_MULTI_OPS = ("...", "=>", "++", "--", "<<")
_CONDITIONS = frozenset(["if", "while", "for", "with"])
_IDENT = re.compile(r"(?!\d)[\w$]+")
_JS_TITLE = re.compile(
    r"(?<![.\w$])(?:it|test)\s*+\(" + _TRIVIA.pattern
    + r"(?:(['\"])((?:(?!\1)[^\\\n]|\\.)*)\1|`((?:[^`\\]|\\.)*)`)")
_MODIFIER = re.compile(
    r"\." + _TRIVIA.pattern + r"(?:only|skip|concurrent|todo|failing|serial)\b")
_DOT_EACH = re.compile(r"\." + _TRIVIA.pattern + r"each\b")
_JSX_NAME = r"(?!\d)[\w$][\w$-]*"
_JSX_TAG = re.compile(rf"{_JSX_NAME}(?:(?:\.|:){_JSX_NAME})*")
_JSX_ATTR = re.compile(rf"{_JSX_NAME}(?::{_JSX_NAME})?")
_JSX_CLOSE = re.compile(
    r"</" + _TRIVIA.pattern + r"(" + _JSX_TAG.pattern + r")?"
    + _TRIVIA.pattern + r">")
_JS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
_JSX_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".tsx"})
_TS_SUFFIXES = frozenset({".ts", ".tsx", ".mts", ".cts"})
_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_TYPE_NEVER = frozenset("*/%^~!")
_TYPE_BAD = frozenset(";+=") | _TYPE_NEVER
_TYPE_BAD_OPS = ("&&", "||", "??")
_TYPE_BAD_WORDS = frozenset({
    "as", "satisfies", "const", "let", "var", "return", "if", "else", "for",
    "while", "do", "switch", "case", "break", "continue", "throw", "try",
    "catch", "finally", "function", "class", "delete", "yield", "await",
})
_TYPE_UNARY_PREV = frozenset("<,|&?:([")


class _JsScan:
    def __init__(self, text, suffix=""):
        low = suffix.lower()
        self.text = text
        self.jsx = low in _JSX_SUFFIXES
        self.ts = low in _TS_SUFFIXES
        self.failed_jsx = set()
        self.failed_type = set()

    def skip_trivia(self, i):
        return _TRIVIA.match(self.text, i).end()

    def scan_template(self, i, patterns=None, *, jsx=None):
        text, literals, piece, i = self.text, [], [], i + 1
        use_jsx = self.jsx if jsx is None else jsx
        while i < len(text) and text[i] != "`":
            if text[i] == "\\":
                piece.append(text[i + 1:i + 2])
                i += 2
            elif text.startswith("${", i):
                literals.append("".join(piece))
                piece = []
                i = self.code_end(i + 2, patterns, jsx=use_jsx)
            else:
                piece.append(text[i])
                i += 1
        if patterns is not None and literals:
            literals.append("".join(piece))
            patterns.append(re.compile("[^\n]+?".join(map(re.escape, literals))))
        return (i + 1, True) if i < len(text) else (i, False)

    def code_end(self, i, patterns=None, depth=1, *, prev="{", jsx=None):
        text, parens, condition = self.text, [], False
        use_jsx = self.jsx if jsx is None else jsx
        while i < len(text) and depth != 0:
            if stepped := self.step_token(i, prev, condition, use_jsx, patterns):
                i, prev, condition = stepped
                continue
            ch = text[i]
            condition = parens.pop() if ch == ")" and parens else False
            if ch == "(":
                parens.append(prev in _CONDITIONS)
            elif ch != ")" and depth is not None:
                depth += {"{": 1, "}": -1}.get(ch, 0)
            prev, i = ch, i + 1
        return i

    def angle_end(self, i):
        text, depth, i = self.text, 1, i + 1
        while i < len(text) and depth:
            if text[i] == "`":
                i, _ = self.scan_template(i, jsx=False)
            elif skipped := _JS_SKIPPED.match(text, i):
                i = skipped.end()
            elif text.startswith("=>", i):
                i += 2
            else:
                depth += {"<": 1, ">": -1}.get(text[i], 0)
                i += 1
        return i if depth == 0 else None

    def _type_token(self, j, brackets, saw_extends, last):
        text = self.text
        if text[j] == "`":
            j, closed = self.scan_template(j, jsx=False)
            return (j, saw_extends, "0") if closed else None
        if match := _JS_QUOTED.match(text, j):
            return match.end(), saw_extends, "0"
        if text.startswith("=>", j):
            return j + 2, saw_extends, "=>"
        if match := _IDENT.match(text, j):
            word = match.group(0)
            top = not brackets and last != "."
            if top and word in _TYPE_BAD_WORDS:
                return None
            return match.end(), saw_extends or top and word == "extends", "id"
        return False

    def _type_in_brackets(self, j, ch, brackets, last):
        text = self.text
        if ch in _TYPE_NEVER or text.startswith(_TYPE_BAD_OPS, j):
            return False
        if ch in ";+" and brackets[-1] != "}":
            return False
        if ch == "=" and (text.startswith("==", j) or brackets[-1] != "}"):
            return False
        if ch == "-" and brackets[-1] != "}":
            return (last in _TYPE_UNARY_PREV
                    and bool(_JS_NUMBER.match(text, self.skip_trivia(j + 1))))
        return True

    def _type_top(self, j, ch, opened, seen, saw_extends, last):
        text = self.text
        if ch == "<":
            opened.append(j)
            seen.append(j)
        elif ch == ">":
            opened.pop()
        elif ch in _TYPE_BAD or text.startswith(_TYPE_BAD_OPS, j):
            return None
        elif ch in "?:" and not saw_extends:
            return None
        elif ch == "-":
            if (last not in _TYPE_UNARY_PREV
                    or not _JS_NUMBER.match(text, self.skip_trivia(j + 1))):
                return None
        return j + 1, saw_extends, ch

    def _type_step(self, j, opened, seen, brackets, saw_extends, last):
        tok = self._type_token(j, brackets, saw_extends, last)
        if tok is not False:
            return tok
        ch = self.text[j]
        if ch in _BRACKETS:
            brackets.append(_BRACKETS[ch])
            return j + 1, saw_extends, ch
        if ch in ")]}":
            if not brackets or brackets[-1] != ch:
                return None
            brackets.pop()
            return j + 1, saw_extends, ch
        if brackets:
            return ((j + 1, saw_extends, ch)
                    if self._type_in_brackets(j, ch, brackets, last) else None)
        return self._type_top(j, ch, opened, seen, saw_extends, last)

    def type_args_end(self, i):
        text = self.text
        if i in self.failed_type:
            return None
        opened, seen, brackets = [i], [i], []
        saw_extends, last, j = False, "<", i + 1
        while j < len(text) and opened:
            if (end := self.skip_trivia(j)) > j:
                j = end
                continue
            stepped = self._type_step(j, opened, seen, brackets, saw_extends, last)
            if stepped is None:
                break
            j, saw_extends, last = stepped
        if not opened:
            after = self.skip_trivia(j)
            if (text.startswith("/", after)
                    and not text.startswith(("//", "/*"), after)):
                return j
        self.failed_type.update(opened or seen)
        return None

    def jsx_attr_value_end(self, i):
        text = self.text
        if i < len(text) and text[i] in "'\"":
            end = text.find(text[i], i + 1)
            return end + 1 if end >= 0 else None
        if i < len(text) and text[i] == "{":
            return self.code_end(i + 1)
        return self.jsx_end(i) if text.startswith("<", i) else None

    def jsx_open_end(self, i):
        text = self.text
        j = self.skip_trivia(i + 1)
        if text.startswith(">", j):
            return j + 1, "", False
        if (tag := _JSX_TAG.match(text, j)) is None:
            return None
        j = self.skip_trivia(tag.end())
        if text.startswith("<", j) and (j := self.angle_end(j)) is None:
            return None
        return self.jsx_attrs_end(j, tag.group(0))

    def jsx_attrs_end(self, j, tag):
        text = self.text
        while j < len(text):
            j = self.skip_trivia(j)
            if text.startswith(("/>", ">"), j):
                self_closing = text.startswith("/>", j)
                return j + 1 + self_closing, tag, self_closing
            if text.startswith("{", j):
                j = self.code_end(j + 1)
                continue
            if (attr := _JSX_ATTR.match(text, j)) is None:
                return None
            j = self.skip_trivia(attr.end())
            if text.startswith("=", j):
                if (j := self.jsx_attr_value_end(self.skip_trivia(j + 1))) is None:
                    return None
        return None

    def jsx_tag_step(self, j, stack):
        if self.text.startswith("</", j):
            close = _JSX_CLOSE.match(self.text, j)
            if close is None or (close[1] or "") != stack[-1]:
                return None
            stack.pop()
            return close.end()
        if (child := self.jsx_open_end(j)) is None:
            return None
        if not child[2]:
            stack.append(child[1])
        return child[0]

    def jsx_end(self, i):
        text = self.text
        if i in self.failed_jsx or (opened := self.jsx_open_end(i)) is None:
            return None
        j, tag, self_closing = opened
        if self_closing:
            return j
        stack = [tag]
        while j < len(text) and stack:
            ch = text[j]
            if ch == "{":
                j = self.code_end(j + 1)
            elif ch == "<":
                if (j := self.jsx_tag_step(j, stack)) is None:
                    break
            elif ch in "}>":
                break
            else:
                j += 1
        if not stack:
            return j
        self.failed_jsx.add(i)
        return None

    def _skip_angle(self, i, prev, expr, jsx):
        if jsx and expr:
            return self.jsx_end(i)
        if self.ts and not expr and (
                prev == ")" or prev[:1].isalpha() or prev[:1] in "_$"):
            return self.type_args_end(i)
        return None

    def skip_literal(self, i, prev, condition, jsx, patterns=None):
        text = self.text
        ch = text[i]
        if ch == "`":
            return self.scan_template(i, patterns, jsx=jsx)[0]
        expr = prev in _EXPR_AFTER or condition and prev == ")"
        if ch == "<":
            return self._skip_angle(i, prev, expr, jsx)
        pattern = (_JS_QUOTED if ch in "'\""
                   else _JS_REGEX if expr and ch == "/" else None)
        match = pattern and pattern.match(text, i)
        return match.end() if match else None

    def step_token(self, i, prev, condition, jsx, patterns=None):
        if (end := self.skip_trivia(i)) > i:
            return end, prev, condition
        if (end := self.skip_literal(i, prev, condition, jsx, patterns)) is not None:
            return end, "0", False
        if match := _JS_NUMBER.match(self.text, i):
            return match.end(), "0", False
        if match := _IDENT.match(self.text, i):
            return match.end(), "prop" if prev == "." else match.group(0), False
        for op in _MULTI_OPS:
            if self.text.startswith(op, i):
                return i + len(op), op, False
        return None

    def match_each_open(self, end):
        end = self.skip_trivia(end)
        if self.text.startswith("<", end):
            if (end := self.angle_end(end)) is None:
                return None
            end = self.skip_trivia(end)
        return (end + 1, True) if self.text.startswith("(", end) else None

    def match_declared(self, i, mode):
        text = self.text
        if mode == "direct":
            match = _JS_TITLE.match(text, i)
            if match is None:
                return None
            title = match[2] if match[2] is not None else match[3]
            return match.end(), False, title, "0"
        head = _IDENT.match(text, i)
        if head is None or head.group(0) not in ("it", "test"):
            return None
        end = self.skip_trivia(head.end())
        if mode == "all":
            while mod := _MODIFIER.match(text, end):
                end = self.skip_trivia(mod.end())
        if each := _DOT_EACH.match(text, end):
            opened = self.match_each_open(each.end())
            return (*opened, None, "(") if opened else None
        if not text.startswith("(", end):
            return None
        return end + 1, False, self.match_title(end + 1), "("

    def match_title(self, i):
        text = self.text
        i = self.skip_trivia(i)
        if i < len(text) and text[i] in "'\"":
            match = _JS_QUOTED.match(text, i)
            return match.group(0)[1:-1] if match else None
        if i < len(text) and text[i] == "`":
            end, closed = self.scan_template(i)
            return text[i + 1:end - 1] if closed else None
        return None

    def record_each_title(self, i, parens, closes, titles):
        if closes and closes[-1] == len(parens):
            closes.pop()
            j = self.skip_trivia(i + 1)
            if (self.text.startswith("(", j)
                    and (title := self.match_title(j + 1)) is not None):
                titles.append(title)

    def declared_titles(self, mode="all"):
        text, titles, closes, parens = self.text, [], [], []
        prev, condition, i = "(", False, 0
        while i < len(text):
            if prev != "." and (match := self.match_declared(i, mode)):
                end, is_each, title, prev = match
                if is_each:
                    closes.append(len(parens))
                elif title is not None:
                    titles.append(title)
                parens.append(False)
                condition, i = False, end
                continue
            if stepped := self.step_token(i, prev, condition, self.jsx):
                i, prev, condition = stepped
                continue
            ch = text[i]
            condition = parens.pop() if ch == ")" and parens else False
            if ch == "(":
                parens.append(prev in _CONDITIONS)
            elif ch == ")":
                self.record_each_title(i, parens, closes, titles)
            prev, i = ch, i + 1
        return titles


def _template_patterns(text, suffix=""):
    patterns = []
    _JsScan(text, suffix).code_end(0, patterns, depth=None, prev="(")
    return patterns


def _declared_titles(text, mode="all", *, suffix=".tsx"):
    return _JsScan(text, suffix).declared_titles(mode)
