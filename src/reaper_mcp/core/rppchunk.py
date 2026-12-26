"""RPP チャンク（``GetTrackStateChunk`` の文字列）の木。

``<TAG ...`` で開き ``>`` で閉じる行の入れ子。**行は生のまま持ち**、書き出しは連結するだけ
なので、読んで書けば 1 バイトも変わらない（空白・改行コードも含めて）。

スナップショットの復元は「今のチャンクの一部だけをスナップショットのものに差し替える」
（``replace_part``）。どの行・ブロックがどの部分に当たるかは ``PARTS`` に書く。
REAPER 無しで全部テストできるように、ここは Lua を一切使わない。
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Union

__all__ = [
    "Block",
    "Node",
    "parse",
    "serialize",
    "key_of",
    "PARTS",
    "replace_part",
    "fx_plugin_blocks",
    "item_blocks",
    "item_guid",
    "regenerate_item_guids",
    "automation_blocks",
    "content_hash",
    "comparable_text",
    "AUXRECV_PLACEHOLDER",
    "placeholder_auxrecv",
    "aux_sources",
    "ChunkError",
]


class ChunkError(ValueError):
    """チャンクとして読めない（開きと閉じが合わない）。"""


@dataclasses.dataclass
class Block:
    """``<TAG ...`` から ``>`` まで。``head`` と ``tail`` は生の行（インデント込み）。"""

    head: str
    children: list[Node]
    tail: str = ">"

    @property
    def tag(self) -> str:
        return key_of(self.head)[1:]


Node = Union[str, Block]


def key_of(line: str) -> str:
    """行の最初の語（``"VOLPAN 1 0"`` → ``"VOLPAN"``、``"<ITEM"`` → ``"<ITEM"``）。"""
    stripped = line.strip()
    if not stripped:
        return ""
    return stripped.split(None, 1)[0]


def _opens(line: str) -> bool:
    return line.lstrip().startswith("<")


def _closes(line: str) -> bool:
    return line.strip() == ">"


@dataclasses.dataclass
class Chunk:
    """チャンク全体。``root`` の外（先頭の空行や末尾の改行）は ``before`` / ``after`` に持つ。"""

    root: Block
    before: list[str]
    after: list[str]


def parse(text: str) -> Chunk:
    lines = text.split("\n")
    before: list[str] = []
    i = 0
    while i < len(lines) and not _opens(lines[i]):
        if lines[i].strip():
            raise ChunkError(f"チャンクが '<' で始まっていません: {lines[i][:60]!r}")
        before.append(lines[i])
        i += 1
    if i >= len(lines):
        raise ChunkError("チャンクが空です")

    root = Block(lines[i], [])
    stack = [root]
    i += 1
    while i < len(lines) and stack:
        line = lines[i]
        if _closes(line):
            block = stack.pop()
            block.tail = line
        elif _opens(line):
            child = Block(line, [])
            stack[-1].children.append(child)
            stack.append(child)
        else:
            stack[-1].children.append(line)
        i += 1
    if stack:
        raise ChunkError(f"'<{stack[-1].tag}' が閉じていません")
    after = lines[i:]
    if any(x.strip() for x in after):
        raise ChunkError("チャンクの後ろに余計な行があります")
    return Chunk(root, before, after)


def _lines(node: Node) -> Iterator[str]:
    if isinstance(node, str):
        yield node
        return
    yield node.head
    for child in node.children:
        yield from _lines(child)
    yield node.tail


def serialize(chunk: Chunk) -> str:
    return "\n".join([*chunk.before, *_lines(chunk.root), *chunk.after])


def node_text(node: Node) -> str:
    return "\n".join(_lines(node))


def content_hash(nodes: Iterable[Node], skip: Callable[[str], bool] | None = None) -> str:
    """中身のハッシュ（比較用）。``skip`` が真の行は数えない（GUID など毎回変わる行）。"""
    h = hashlib.sha1()
    for node in nodes:
        for line in _lines(node):
            if skip is not None and skip(line):
                continue
            h.update(line.strip().encode("utf-8", "surrogatepass"))
            h.update(b"\n")
    return h.hexdigest()[:16]


#: SetTrackStateChunk の後に REAPER が足す行（2026-11-20 実機）。中身の差ではない
_VOLATILE_KEYS = {"LANEREC"}


def comparable_text(chunk: Chunk, skip_plugins: Iterable[int] = ()) -> str:
    """「変わっていないか」を見るための文字列。

    実機（REAPER 7.80）で、同じチャンクを ``SetTrackStateChunk`` して取り直すと
    ``LANEREC -1 -1 -1 0`` が増え、プラグイン本体のブロックの**最後の行**（プログラム名を含む）
    が変わる。どちらも状態の差ではないので外して比べる。書き込むチャンクには使わない。

    ``skip_plugins`` は中身を比べないプラグイン（FX チェーンの中での 0 始まりの番号）。
    Kontakt のように読むたびに中身が変わるものは、ブロックの先頭行（どのプラグインか）だけ比べる。
    """
    out: list[str] = []

    def walk(node: Node, plugin: bool) -> None:
        if isinstance(node, str):
            if key_of(node) not in _VOLATILE_KEYS:
                out.append(node.strip())
            return
        out.append(node.head.strip())
        kids = node.children
        if plugin and kids and isinstance(kids[-1], str):
            kids = kids[:-1]
        for c in kids:
            walk(c, False)
        out.append(">")

    blocks = fx_plugin_blocks(chunk)
    plugins = {id(b) for b in blocks}
    skip = {id(blocks[i]) for i in skip_plugins if 0 <= i < len(blocks)}

    def top(node: Node) -> None:
        if isinstance(node, Block) and node.tag == "FXCHAIN":
            out.append(node.head.strip())
            for c in node.children:
                if isinstance(c, Block) and id(c) in skip:
                    out.append(c.head.strip())
                    out.append("> (unchecked)")
                    continue
                walk(c, id(c) in plugins)
            out.append(">")
        else:
            walk(node, False)

    out.append(chunk.root.head.strip())
    for c in chunk.root.children:
        top(c)
    return "\n".join(out)


# --------------------------------------------------------------------------- 部分


_AUTOMATION_RE = re.compile(r"^[A-Z0-9]*ENV[A-Z0-9]*$")


def _is_automation(node: Node) -> bool:
    return (
        isinstance(node, Block)
        and bool(_AUTOMATION_RE.match(node.tag))
        and not node.tag.startswith("AUX")
    )


#: 復元の部分。トラックのチャンクの**最上位の子**のうち、どれがその部分に当たるか。
#: mix / sends の行は REAPER の並びどおりに 1 か所にまとめて差し込む。
PARTS: dict[str, Callable[[Node], bool]] = {
    # 音量・パン・ミュート・ソロ・位相・パンの方式
    "mix": lambda n: isinstance(n, str)
    and key_of(n) in {"VOLPAN", "MUTESOLO", "IPHASE", "PANMODE", "PANLAWFLAGS"},
    # FX チェーン（FX のパラメータのオートメーションも中にある）
    "fx": lambda n: isinstance(n, Block) and n.tag == "FXCHAIN",
    # チェーン全体の有効/無効（FX の行）。チェーンと離れた位置にあるので別に差し替える
    "fx_enabled": lambda n: isinstance(n, str) and key_of(n) == "FX",
    # 受けているセンド（AUXRECV の行とそのエンベロープ）。実機では TRACKID / PERF の後、
    # MIDIOUT の前に並ぶ
    "sends": lambda n: (isinstance(n, str) and key_of(n) == "AUXRECV")
    or (isinstance(n, Block) and n.tag.startswith("AUX") and n.tag.endswith("ENV")),
    # マスターへ送るか（MAINSEND）。センドと離れた位置にあるので別に差し替える
    "mainsend": lambda n: isinstance(n, str) and key_of(n) == "MAINSEND",
    "items": lambda n: isinstance(n, Block) and n.tag == "ITEM",
    "automation": _is_automation,
}


def _anchor(children: list[Node], part: str) -> int:
    """今のチャンクにその部分が無いときに差し込む位置。"""
    if part == "items":
        return len(children)
    first_item = next(
        (i for i, c in enumerate(children) if isinstance(c, Block) and c.tag == "ITEM"),
        len(children),
    )
    if part in ("fx", "automation"):
        return first_item
    if part == "sends":
        for i, c in enumerate(children):
            if isinstance(c, str) and key_of(c) in {"MIDIOUT", "MAINSEND"}:
                return i
    # 行の部分は、最初のブロックの前（REAPER は行を先に書く）
    return next((i for i, c in enumerate(children) if isinstance(c, Block)), len(children))


def replace_part(current: Chunk, snapshot: Chunk, part: str) -> Chunk:
    """``current`` の ``part`` を ``snapshot`` のものに差し替えた新しいチャンク。

    今の要素を全部外し、スナップショットの要素を（その並びのまま）最初にあった位置へ入れる。
    スナップショットに無ければ消えるだけ、今に無ければ ``_anchor`` の位置に足す。
    """
    match = PARTS[part]
    cur = current.root.children
    positions = [i for i, c in enumerate(cur) if match(c)]
    kept = [c for c in cur if not match(c)]
    if positions:
        pos = sum(1 for c in cur[: positions[0]] if not match(c))
    else:
        pos = _anchor(kept, part)
    incoming = [c for c in snapshot.root.children if match(c)]
    children = kept[:pos] + incoming + kept[pos:]
    root = Block(current.root.head, children, current.root.tail)
    return Chunk(root, list(current.before), list(current.after))


# --------------------------------------------------------------------------- FX


def fx_plugin_blocks(chunk: Chunk) -> list[Block]:
    """``<FXCHAIN>`` の中のプラグイン本体のブロック（並び = FX の index）。"""
    for c in chunk.root.children:
        if isinstance(c, Block) and c.tag == "FXCHAIN":
            # FXCHAIN の直下のブロックのうち、パラメータのエンベロープ（PARMENV）と
            # 窓の位置などの小ブロックを除いたものがプラグイン本体
            return [
                b
                for b in c.children
                if isinstance(b, Block) and b.tag not in {"PARMENV", "PROGRAMENV", "COMMENT"}
            ]
    return []


# --------------------------------------------------------------------------- アイテム


def item_blocks(chunk: Chunk) -> list[Block]:
    return [c for c in chunk.root.children if isinstance(c, Block) and c.tag == "ITEM"]


def item_guid(block: Block) -> str | None:
    for c in block.children:
        if isinstance(c, str) and key_of(c) == "IGUID":
            parts = c.split()
            return parts[1] if len(parts) > 1 else None
    return None


def _new_guid() -> str:
    return "{" + str(uuid.uuid4()).upper() + "}"


def regenerate_item_guids(block: Block) -> Block:
    """アイテムとテイクの GUID を振り直したコピー。

    REAPER は同じ IGUID のアイテムを別のトラックに入れても**そのまま受け付ける**
    （2026-11-20 実機）。GUID 行を消しても振り直さない。だからこちらで振る。
    MIDI ソースの ``POOLEDEVTS`` は触らない（プールの関係を保つ）。
    """

    def walk(node: Node, top: bool) -> Node:
        if isinstance(node, str):
            key = key_of(node)
            if key in ("IGUID", "GUID") and len(node.split()) >= 2:
                indent = node[: len(node) - len(node.lstrip())]
                return f"{indent}{key} {_new_guid()}"
            return node
        return Block(node.head, [walk(c, False) for c in node.children], node.tail)

    out = walk(block, True)
    assert isinstance(out, Block)
    return out


def automation_blocks(chunk: Chunk) -> list[Block]:
    return [c for c in chunk.root.children if isinstance(c, Block) and _is_automation(c)]


# --------------------------------------------------------------------------- センド

#: AUXRECV の先頭（送り元のトラック番号）の代わりに入れる印。Lua が今の番号に戻す。
#: 番号は並べ替え・作り直しで変わるので、Python では決めない
AUXRECV_PLACEHOLDER = "@{guid}@"
_AUX_RE = re.compile(r"^(\s*AUXRECV\s+)(-?\d+)(\s.*)?$")


def aux_sources(chunk: Chunk) -> list[int]:
    out = []
    for c in chunk.root.children:
        if isinstance(c, str):
            m = _AUX_RE.match(c)
            if m:
                out.append(int(m.group(2)))
    return out


def placeholder_auxrecv(
    chunk: Chunk, order: list[str], keep: Callable[[str], bool]
) -> tuple[Chunk, list[int]]:
    """``AUXRECV <番号>`` の番号を、``order``（そのチャンクを取ったときの並び）の GUID の印にする。

    ``keep(guid)`` が偽の送り元（もう無いトラック）の行は、その後ろのセンドのエンベロープごと捨て、
    捨てた番号を返す。
    """
    children: list[Node] = []
    dropped: list[int] = []
    skipping = False
    for c in chunk.root.children:
        if isinstance(c, str):
            m = _AUX_RE.match(c)
            if m:
                idx = int(m.group(2))
                guid = order[idx] if 0 <= idx < len(order) else None
                if guid is None or not keep(guid):
                    dropped.append(idx)
                    skipping = True
                    continue
                skipping = False
                children.append(
                    m.group(1) + AUXRECV_PLACEHOLDER.format(guid=guid) + (m.group(3) or "")
                )
                continue
            skipping = False
        elif skipping and c.tag.startswith("AUX"):
            continue  # 捨てたセンドのエンベロープ
        else:
            skipping = False
        children.append(c)
    root = Block(chunk.root.head, children, chunk.root.tail)
    return Chunk(root, list(chunk.before), list(chunk.after)), dropped
