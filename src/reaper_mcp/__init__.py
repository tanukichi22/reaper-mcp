"""REAPER DAW を操作する MCP サーバ。"""

from .core.localenv import apply as _apply_localenv

# ローカル導入の印（.reaper-mcp-local）があれば、未設定のキャッシュ環境変数を
# リポジトリ配下に向ける。「python -m reaper_mcp」経由でも import の時点で効く。
_apply_localenv()

#: パッケージの版。ツールを足した / Python 側を直したら上げる。
__version__ = "0.1.0"

#: このパッケージが前提にしている bridge.lua の版。
#: **bridge/reaper_mcp_bridge.lua を実際に書き換えたときだけ**上げる。
#: 上げると、古いブリッジで動いているユーザーに `doctor` が再インストールを促す。
#: 逆に言えば、ここを動かさない限りパッケージを何度上げても再インストールは要らない
#: （「機能追加で bridge.lua は変わらない」を版の側でも保証する）。
BRIDGE_VERSION = "0.1.0"
