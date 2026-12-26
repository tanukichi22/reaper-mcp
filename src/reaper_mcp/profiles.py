"""L3: プロファイル — 起動時に、どのツールを LLM に見せるか。

**分割軸は機能ドメインではなくワークフロー。** 「作曲して」はトラックも MIDI も
音色 FX も要るので、`midi` / `mixing` で切ると結局 `full` を選ぶことになる。

**ツールの所属はここ 1 箇所に書く。** ツール側（`@tool`）には持たせない。
各プロファイルに何が入っているかを 1 画面で見比べられることの方が、
ツールの定義の隣に書いてあることより大事だから。

同じツールが複数のプロファイルに出るのは正常。箱は排他ではなく、仕事ごとの持ち出しリスト。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

__all__ = ["BASE_TOOLS", "PROFILES", "FULL", "DEFAULT_PROFILE", "profile_names", "resolve_profile"]

FULL = "full"

#: 既定は全部。~20 個は劣化ライン（30〜40）の手前なので、
#: 絞る理由はユーザーが明示したときにしかない。
DEFAULT_PROFILE = FULL

#: どのプロファイルにも入る。状況把握ができないと他のツールが使えない。
#: read_notes も同じ理由。ユーザーの設定メモは作曲にもミックスにも要る
BASE_TOOLS: tuple[str, ...] = ("ping", "get_project_state", "read_notes", "check_for_updates", "project")

PROFILES: Mapping[str, tuple[str, ...]] = {
    # 曲を作る: トラック・MIDI・音色
    "compose": (
        "add_track", "set_track", "delete_track",
        "write_midi", "read_midi", "edit_midi",
        "add_fx", "set_fx", "find_fx", "save_chain",
        "transport", "markers", "set_tempo",
        "analyze_song", "get_part",
        "snapshot", "restore_snapshot",
    ),
    # 混ぜる: 音量・ルーティング・FX・オートメーション・参考曲との比較
    "mix": (
        "set_track", "route",
        "add_fx", "set_fx", "find_fx", "save_chain",
        "write_automation", "tune",
        "analyze_audio",
        "analyze_track", "analyze_masking", "analyze_stereo",
        "analyze_dynamics", "detect_clipping",
        "transport",
        "snapshot", "restore_snapshot",
    ),
    # 録った音を並べる: アイテム
    "edit": (
        "add_track", "delete_track",
        "list_items", "add_item", "edit_item", "place_manifest",
        "video_fx", "video_frame",
        "transport", "markers", "set_tempo",
        "snapshot", "restore_snapshot",
    ),
    # 書き出す（書き出したものがラウドネスの基準に入っているかも測る）
    "deliver": (
        "render", "analyze_audio",
        "transport", "markers",
        "snapshot",
    ),
}


def profile_names() -> tuple[str, ...]:
    return (*PROFILES, FULL)


def resolve_profile(spec: str | Iterable[str] | None) -> frozenset[str] | None:
    """``"compose,deliver"`` → 見せるツール名の集合。``full`` は None（= 絞らない）。

    **`,` で組み合わせられる。** よくある依頼
    （「ベースラインを作って、EQ 入れて、書き出して」）が compose と deliver を
    またぐので、1 つしか選べないと代表的な依頼が `full` に追いやられる。
    """
    if spec is None:
        return None
    raw = spec.split(",") if isinstance(spec, str) else [str(p) for p in spec]
    parts = [p.strip().lower() for p in raw if p.strip()]
    choices = " / ".join(profile_names())
    if not parts:
        raise ValueError(f"プロファイルが空です。{choices} から選んでください")

    unknown = [p for p in parts if p != FULL and p not in PROFILES]
    if unknown:
        raise ValueError(
            f"知らないプロファイルです: {', '.join(unknown)}"
            f"（使えるのは {choices}。',' で組み合わせられます）"
        )
    if FULL in parts:
        return None

    names = set(BASE_TOOLS)
    for part in parts:
        names.update(PROFILES[part])
    return frozenset(names)
