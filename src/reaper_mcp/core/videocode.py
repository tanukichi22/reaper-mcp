"""Video Processor のコード（EEL2）を、REAPER に渡す前に確かめる。

**REAPER はコンパイルの失敗を API に出さない。** 壊れたコードでも書き込みは成功し、
エラーはエディタの画面にしか出ない。そこで、確実に間違いと言えるものだけをここで止め、
疑わしいものは警告にする。EEL2 の文法全部は見ない（通ったから動く、とは言えない）。
"""

from __future__ import annotations

import re

__all__ = ["check_code", "code_title", "MAX_PARAMS"]

#: Video Processor が持てるつまみの数
MAX_PARAMS = 40

_VIDEO_FUNCTIONS = """
input_count input_track_count input_track input_track_exact_count input_track_exact
input_next_item input_next_track input_ismaster input_info input_get_name input_match input_matchi
gfx_img_alloc gfx_img_resize gfx_img_hold gfx_img_getptr gfx_img_free gfx_img_info gfx_set gfx_blit
gfx_fillrect gfx_procrect gfx_evalrect gfx_gradrect gfx_rotoblit gfx_deltablit gfx_xformblit
gfx_keyedblit gfx_destkeyedblit gfx_setfont gfx_str_measure gfx_str_draw gfx_getpixel rgb2yuv yuv2rgb
ui_get_state time_precise on_parameter_change get_host_placement
fft ifft fft_real ifft_real fft_permute fft_ipermute convolve_c
"""
_EEL_FUNCTIONS = """
sin cos tan asin acos atan atan2 sqr sqrt invsqrt pow exp log log10 abs min max sign rand floor ceil
time freembuf memcpy memset mem_multiply_sum mem_insert_shuffle mem_get_values mem_set_values
stack_push stack_pop stack_peek stack_exch __memtop __dbg_getstackptr
atomic_setifequal atomic_exch atomic_add atomic_set atomic_get
strlen strcpy strcat strcmp stricmp strncpy strncat strncmp strnicmp strcpy_from strcpy_substr
str_getchar str_setchar str_setlen str_delsub str_insert sprintf match matchi
"""
_KEYWORDS = "loop while function local global globals static instance instances"
_KNOWN = frozenset(f"{_VIDEO_FUNCTIONS} {_EEL_FUNCTIONS} {_KEYWORDS}".split())

_CALL = re.compile(r"([A-Za-z_][\w.]*)\s*\(")
_DEFINE = re.compile(r"\bfunction\s+([A-Za-z_][\w.]*)\s*\(", re.IGNORECASE)
_PARAM = re.compile(r"^//@param", re.MULTILINE)
_PAIRS = {")": "(", "]": "["}


def _blank(code: str, warnings: list[str]) -> str:
    """コメントと文字列を、行数を保ったまま空白にする。閉じていなければ止める。"""
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if code.startswith("//", i):
            end = code.find("\n", i)
            end = n if end < 0 else end
        elif code.startswith("/*", i):
            end = code.find("*/", i + 2)
            if end < 0:
                raise ValueError(f"code の {_line(code, i)} 行目の /* が閉じていません")
            end += 2
        elif c in "\"'":
            end = i + 1
            while end < n and code[end] != c:
                end += 2 if code[end] == "\\" else 1
            if end >= n:
                raise ValueError(f"code の {_line(code, i)} 行目の {c} が閉じていません")
            end += 1
            # '...' は文字コードの数値で、4 文字まで（'RGBA' など）。フォント名などをこれで書くと失敗する
            if c == "'" and end - i > 6 and "\\" not in code[i:end]:
                warnings.append(
                    f"{_line(code, i)} 行目の {code[i:end][:40]} は文字列になりません。"
                    '文字列は "..." で書きます（\'...\' は 4 文字までの数値）'
                )
        else:
            out.append(c)
            i += 1
            continue
        out.append("".join("\n" if ch == "\n" else " " for ch in code[i:end]))
        i = end
    return "".join(out)


def _line(code: str, pos: int) -> int:
    return code.count("\n", 0, pos) + 1


def _check_brackets(text: str) -> None:
    stack: list[tuple[str, int]] = []
    for pos, c in enumerate(text):
        if c in "([":
            stack.append((c, pos))
        elif c in ")]":
            if not stack or stack[-1][0] != _PAIRS[c]:
                raise ValueError(f"code の {_line(text, pos)} 行目の {c} に対応する開きがありません")
            stack.pop()
    if stack:
        c, pos = stack[-1]
        raise ValueError(f"code の {_line(text, pos)} 行目の {c} が閉じていません")


def check_code(code: object) -> list[str]:
    """確実に壊れているコードは ``ValueError``。疑わしいだけのものは警告の一覧で返す。"""
    if not isinstance(code, str):
        raise TypeError("code は Video Processor のコード（文字列）で指定してください")
    if not code.strip():
        raise ValueError("code が空です")
    if "\0" in code:
        raise ValueError("code に NUL 文字は入れられません")
    params = len(_PARAM.findall(code))
    if params > MAX_PARAMS:
        raise ValueError(f"//@param は {MAX_PARAMS} 個までです（{params} 個）")

    warnings: list[str] = []
    text = _blank(code, warnings)
    _check_brackets(text)
    brace = re.search(r"[{}]", text)
    if brace:
        warnings.append(
            f"{_line(text, brace.start())} 行目に {brace.group()} があります。"
            "EEL2 のブロックは 条件 ? ( ... ) : ( ... ); で書きます"
        )
    defined = {name.lower().rsplit(".", 1)[-1] for name in _DEFINE.findall(text)}
    unknown: dict[str, int] = {}
    for m in _CALL.finditer(text):
        name = m.group(1).lower().rsplit(".", 1)[-1]
        if name and name not in _KNOWN and name not in defined:
            unknown.setdefault(name, _line(text, m.start()))
    if unknown:
        listed = ", ".join(f"{name}（{line} 行目）" for name, line in unknown.items())
        warnings.append(f"知らない関数です: {listed}。存在しない関数があると処理全体が動きません")
    return warnings


def code_title(code: str) -> str | None:
    """1 行目のコメント。REAPER が処理の名前として扱う。"""
    first = code.split("\n", 1)[0].strip()
    if not first.startswith("//") or first.startswith("//@"):
        return None
    return first[2:].strip() or None
