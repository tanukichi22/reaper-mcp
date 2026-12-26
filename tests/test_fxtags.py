"""``core/fxtags.py`` と ``ops/plugin.py``。

実機の ``reaper-fxtags.ini`` / ``reaper-fxfolders.ini`` と同じ形の例で固める。
ここで死ぬバグは「カテゴリ検索したのに 0 件」という**静かな失敗**なので、
突き合わせのキー生成は例を並べて押さえる。
"""

from __future__ import annotations

import pytest

from reaper_mcp.core.fxtags import FxTags, describe, load_tags, split_name, tag_key
from reaper_mcp.ops import plugin as plugin_ops

from .fakes import FakeTransport

# 実機の ini と同じ形。キーの形を変えないこと。
TAGS_INI = """[developer]
reaeq.dll=Cockos
FabFilter_Pro_Q_3.vst3=FabFilter
FabFilter_Pro_C_2__Mono_.dll=FabFilter
WaveShell1_VST3_9.92_x64.vst3<623476617=Waves
com.FabFilter.preset-discovery.Pro-R.1=FabFilter
Ozone_9_Equalizer.vst3=iZotope
Ozone_11.vst3=iZotope, Inc.

[category]
reaeq.dll=EQ
FabFilter_Pro_Q_3.vst3=EQ
bx_console_Focusrite_SC.vst3=EQ|Dynamics
WaveShell1_VST3_9.92_x64.vst3<623476617=Dynamics
Ozone_11.vst3=Mastering
"""

FOLDERS_INI = """[Folder0]
Item0=C:\\VST3\\FabFilter Pro-Q 3.vst3
Item1=C:\\Program Files\\Common Files\\VST3\\WaveShell1-VST3 9.92_x64.vst3<623476617
Nb=2
Type0=3
Type1=3

[Folder1]
Item0=C:\\Program Files\\Common Files\\VST3\\Example.vst3
Nb=1
Type0=3

[Folders]
Id0=0
Id1=1
Name0=Favorites
Name1=Folder 2
NbFolders=2
"""


@pytest.fixture
def tags(tmp_path):
    (tmp_path / "reaper-fxtags.ini").write_text(TAGS_INI, encoding="utf-8")
    (tmp_path / "reaper-fxfolders.ini").write_text(FOLDERS_INI, encoding="utf-8")
    return load_tags(tmp_path)


# --------------------------------------------------------------------------
# tag_key: ident -> ini のキー
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ident", "expected"),
    [
        # 空白と記号は "_" に潰れるが "." と "_" は残る
        (
            r"C:\VST3\FabFilter Pro-Q 3.vst3",
            "FabFilter_Pro_Q_3.vst3",
        ),
        # 括弧も潰れる。"(Mono)" が "__Mono_" になるのが実機の形
        (
            r"C:\VST2\FabFilter Pro-C 2 (Mono).dll",
            "FabFilter_Pro_C_2__Mono_.dll",
        ),
        # シェルプラグインの "<ID" は潰してはいけない
        (
            r"C:\VST3\WaveShell1-VST3 9.92_x64.vst3<623476617",
            "WaveShell1_VST3_9.92_x64.vst3<623476617",
        ),
        # CLAP の ident はパスではないのでそのまま
        (
            "com.FabFilter.preset-discovery.Pro-R.1",
            "com.FabFilter.preset-discovery.Pro-R.1",
        ),
        # JS は "フォルダ/名前"。basename を取る
        ("delay/delay_chorus", "delay_chorus"),
        # POSIX 側のパス区切りでも同じ
        ("/Library/Audio/Plug-Ins/VST3/Nimbus.vst3", "Nimbus.vst3"),
    ],
)
def test_tag_key(ident, expected):
    assert tag_key(ident) == expected


# --------------------------------------------------------------------------
# split_name: 表示名 -> (種別, 楽器か, 末尾の括弧)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("VST3: Pro-Q 3 (FabFilter)", ("VST3", False, "FabFilter")),
        # 末尾の入出力数はメーカーではない
        ("VST3i: ACE Bridge 2 (ACE Studio) (6 out)", ("VST3i", True, "ACE Studio")),
        ("VST3i: HALion 7 (Steinberg) (2->70ch)", ("VST3i", True, "Steinberg")),
        ("VST3i: HALion Sonic (Steinberg) (32 out)", ("VST3i", True, "Steinberg")),
        # アーキテクチャの注記も飛ばす
        ("VST: AM-Munition (x86) (MAGIX)", ("VST", False, "MAGIX")),
        ("JS: Delay w/Chorus", ("JS", False, None)),
        ("CLAP: Timeless 3 (FabFilter)", ("CLAP", False, "FabFilter")),
        # 接頭辞なしは REAPER 内蔵
        ("動画プロセッサ(&V)", ("REAPER", False, "&V")),
    ],
)
def test_split_name(name, expected):
    assert split_name(name) == expected


# --------------------------------------------------------------------------
# describe: 突き合わせの結果
# --------------------------------------------------------------------------


def test_describe_uses_tags(tags):
    entry = describe("VST3: Pro-Q 3 (FabFilter)", r"C:\VST3\FabFilter Pro-Q 3.vst3", tags)
    assert entry["categories"] == ["EQ"]
    assert entry["vendor"] == "FabFilter"
    assert entry["type"] == "VST3"
    assert entry["folders"] == ["Favorites"]
    assert "instrument" not in entry


def test_describe_splits_multiple_categories(tags):
    entry = describe("VST3: bx_console (Brainworx)", r"C:\VST3\bx_console_Focusrite_SC.vst3", tags)
    assert entry["categories"] == ["EQ", "Dynamics"]


def test_describe_matches_shell_plugin(tags):
    """Waves はシェル 1 ファイルに何百個も入っている。"<ID" が効かないと全滅する。"""
    entry = describe(
        "VST3: C1 comp Stereo (Waves)",
        r"C:\Program Files\Common Files\VST3\WaveShell1-VST3 9.92_x64.vst3<623476617",
        tags,
    )
    assert entry["vendor"] == "Waves"
    assert entry["categories"] == ["Dynamics"]
    assert entry["folders"] == ["Favorites"]


def test_describe_marks_instrument(tags):
    entry = describe("VST3i: Serum (Xfer Records)", r"C:\VST3\Serum.vst3", tags)
    assert entry["instrument"] is True
    assert entry["vendor"] == "Xfer Records"  # タグに無いので名前から拾う


def test_describe_js_folder_becomes_category(tags):
    """JS は fxtags に載らない。フォルダ名がカテゴリなら拾う。"""
    entry = describe("JS: Delay w/Chorus", "delay/delay_chorus", tags)
    assert entry["categories"] == ["Delay"]


def test_describe_js_folder_becomes_vendor(tags):
    """カテゴリでないフォルダは作者名。"""
    entry = describe("JS: 3x3 EQ (1-Pole Crossover)", "sstillwell/3x3_6dbSlope", tags)
    assert entry["vendor"] == "sstillwell"
    # "(1-Pole Crossover)" は説明文。メーカーとして採ってはいけない
    assert entry["categories"] == []


def test_describe_js_paren_only_when_real_vendor(tags):
    """JS の括弧は、他のプラグインのメーカーとして実在するときだけ信じる。"""
    known = describe("JS: Gain Reduction Scope (Cockos)", "analysis/gain_reduction_scope", tags)
    assert known["vendor"] == "Cockos"

    # "guitar" はカテゴリのフォルダなので作者名でもない -> メーカー不明
    junk = describe("JS: Distortion (Fuzz)", "guitar/distort-fuzz", tags)
    assert junk["vendor"] is None
    assert junk["categories"] == ["Guitar"]


def test_describe_js_misc_folder_is_not_a_vendor(tags):
    assert describe("JS: Something", "misc/something", tags)["vendor"] is None


def test_describe_unknown_plugin_is_uncategorized(tags):
    entry = describe("VST3: Nothing (Nobody)", r"C:\VST3\Nothing.vst3", tags)
    assert entry["categories"] == []
    assert entry["vendor"] == "Nobody"
    assert "folders" not in entry


def test_load_tags_is_cached_until_mtime_changes(tmp_path):
    tags_path = tmp_path / "reaper-fxtags.ini"
    tags_path.write_text(TAGS_INI, encoding="utf-8")
    first = load_tags(tmp_path)
    assert load_tags(tmp_path) is first

    tags_path.write_text(TAGS_INI + "New_Thing.vst3=EQ\n", encoding="utf-8")
    import os

    os.utime(tags_path, (0, 0))  # mtime を確実に動かす（同一秒での書き換え対策）
    assert load_tags(tmp_path) is not first


def test_load_tags_missing_dir_is_empty(tmp_path):
    tags = load_tags(tmp_path / "nope")
    assert not tags.available
    assert describe("VST3: X (Y)", r"C:\X.vst3", tags)["categories"] == []


# --------------------------------------------------------------------------
# ops.find_fx
# --------------------------------------------------------------------------

ENUMERATED = {
    "fx": [
        {"name": "VST3: Pro-Q 3 (FabFilter)", "ident": r"C:\VST3\FabFilter Pro-Q 3.vst3"},
        {"name": "VST: ReaEQ (Cockos)", "ident": r"C:\REAPER\Plugins\FX\reaeq.dll"},
        {
            "name": "VST3: C1 comp Stereo (Waves)",
            "ident": r"C:\VST3\WaveShell1-VST3 9.92_x64.vst3<623476617",
        },
        {"name": "VST3i: Serum (Xfer Records)", "ident": r"C:\VST3\Serum.vst3"},
        {"name": "JS: Delay w/Chorus", "ident": "delay/delay_chorus"},
    ]
}


@pytest.fixture
def transport(tags, monkeypatch):
    monkeypatch.setattr(plugin_ops, "load_tags", lambda: tags)
    return FakeTransport(ENUMERATED)


def test_find_fx_without_arguments_returns_a_menu(transport):
    result = plugin_ops.find_fx(transport)
    assert result["total"] == 5
    assert result["categories"]["EQ"] == 2
    assert result["vendors"]["FabFilter"] == 1
    assert result["folders"] == {"Favorites": 2}
    assert result["uncategorized"] == 1  # Serum
    assert "fx" not in result  # 目次のときは中身を返さない


def test_find_fx_by_category(transport):
    result = plugin_ops.find_fx(transport, category="EQ")
    assert [e["name"] for e in result["fx"]] == [
        "VST3: Pro-Q 3 (FabFilter)",  # Favorites なので先頭
        "VST: ReaEQ (Cockos)",
    ]
    assert result["matched"] == 2


def test_find_fx_category_is_partial(transport):
    """"dyn" で "Dynamics" が引けないと、綴りを知らない側は詰む。"""
    assert plugin_ops.find_fx(transport, category="dyn")["matched"] == 1


def test_find_fx_vendor_spans_spelling_variants(tmp_path, monkeypatch):
    """"iZotope" と "iZotope, Inc." を 1 回で拾う。"""
    (tmp_path / "reaper-fxtags.ini").write_text(TAGS_INI, encoding="utf-8")
    monkeypatch.setattr(plugin_ops, "load_tags", lambda: load_tags(tmp_path))
    transport = FakeTransport(
        {
            "fx": [
                {"name": "VST3: Ozone 9 Equalizer (iZotope)", "ident": r"C:\Ozone 9 Equalizer.vst3"},
                {"name": "VST3: Ozone 11 (iZotope)", "ident": r"C:\Ozone 11.vst3"},
            ]
        }
    )
    assert plugin_ops.find_fx(transport, vendor="izotope")["matched"] == 2


def test_find_fx_by_folder(transport):
    result = plugin_ops.find_fx(transport, folder="favorites")
    assert result["matched"] == 2


def test_find_fx_instruments_only(transport):
    result = plugin_ops.find_fx(transport, instruments=True)
    assert [e["name"] for e in result["fx"]] == ["VST3i: Serum (Xfer Records)"]
    assert plugin_ops.find_fx(transport, instruments=False)["matched"] == 4


def test_find_fx_type_ignores_the_instrument_suffix(transport):
    """type="VST3" で VST3i も出る（"VST3 の楽器" を別種別だと思わせない）。"""
    names = [e["name"] for e in plugin_ops.find_fx(transport, type="vst3")["fx"]]
    assert "VST3i: Serum (Xfer Records)" in names
    assert "VST: ReaEQ (Cockos)" not in names


def test_find_fx_truncation_carries_the_next_move(transport):
    result = plugin_ops.find_fx(transport, category="EQ", limit=1)
    assert result["truncated"] is True
    assert result["matched"] == 2
    assert len(result["fx"]) == 1
    assert result["vendors"] == {"Cockos": 1, "FabFilter": 1}


def test_find_fx_no_match_returns_the_menu(transport):
    """0 件で終わらせない。次の 1 手が同じ返り値の中にあること。"""
    result = plugin_ops.find_fx(transport, category="Compressor")
    assert result["matched"] == 0
    assert result["fx"] == []
    assert "Dynamics" in result["categories"]
    assert result["folders"] == {"Favorites": 2}


def test_find_fx_rejects_bad_limit(transport):
    with pytest.raises(ValueError, match="limit"):
        plugin_ops.find_fx(transport, category="EQ", limit=0)


def test_find_fx_enumerates_without_writing(transport):
    plugin_ops.find_fx(transport)
    assert transport.last_undo is None
    assert "EnumInstalledFX" in transport.last_body
