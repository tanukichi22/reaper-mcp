# Windows のフォルダ内セットアップ。標準版は install.bat、採譜込みは install_full.bat。
#requires -Version 5.1

[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$NoAutostart,        # ブリッジ自動起動を付けない
    [switch]$InstallTranscribe,
    [string]$ResourceDir = (Join-Path $env:APPDATA 'REAPER')

)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# ---- コンソールを UTF-8 に（日本語の出力が化けないように） -------------------
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8
    $OutputEncoding = $utf8
} catch { }

# ---- パス。空間や日本語を含むフォルダからでも動く ---------------------------
$RepoRoot   = (Split-Path -Parent $PSScriptRoot)
$VenvDir    = Join-Path $RepoRoot '.venv'
$PythonExe  = Join-Path $VenvDir 'Scripts\python.exe'
$RuntimeDir = Join-Path $RepoRoot '.runtime'
$UvLocalBin = Join-Path $RuntimeDir 'uv.exe'     # 公式の UV_UNMANAGED_INSTALL 先
$LocalCache = Join-Path $RepoRoot 'cache'
$LocalMarker = Join-Path $RepoRoot '.reaper-mcp-local'
Set-Location -LiteralPath $RepoRoot
$env:PYTHONUTF8 = '1'
$PythonTarget = '3.12'
$AnalysisSpec = '.[analysis]'
$TranscribeSpec = '.[transcribe]'


function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "==> $Text" -ForegroundColor Cyan
}

function Write-Ok([string]$Text)   { Write-Host "    [OK] $Text" -ForegroundColor Green }
function Write-Warn([string]$Text) { Write-Host "    [!!] $Text" -ForegroundColor Yellow }
function Write-Err([string]$Text)  { Write-Host "    [NG] $Text" -ForegroundColor Red }

function Invoke-Step([string]$Name, [scriptblock]$Action) {
    # DryRun では実行せず「これから実行する」ことを示す。Name は説明文。
    if ($DryRun) {
        Write-Host "    [dry-run] $Name" -ForegroundColor DarkGray
        return
    }
    try {
        & $Action
    } catch {
        Write-Err "失敗: $Name"
        Write-Host ($_.Exception.Message) -ForegroundColor Red
        throw
    }
}

function Find-Exe([string]$Name) {
    $cmd = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    return $null
}

# ---- 1. REAPER の確認 --------------------------------------------------------
Write-Step 'REAPER 本体・リソースフォルダの確認'
if (-not $DryRun -and -not (Test-Path -LiteralPath (Join-Path $ResourceDir 'reaper.ini') -PathType Leaf)) {
    throw "REAPER の設定フォルダが見つかりません: $ResourceDir  REAPER を一度も開いたことがなければ、起動して閉じてからやり直してください (ポータブル版は -ResourceDir で指定)"
}
Write-Ok "REAPER 設定先: $ResourceDir"

# このプロセスと子プロセスだけに適用する。
$env:UV_CACHE_DIR = Join-Path $LocalCache 'uv'
$env:UV_PYTHON_INSTALL_BIN = 'false'
$env:TEMP = Join-Path $LocalCache 'tmp'
$env:TMP = $env:TEMP
Invoke-Step 'ローカル作業フォルダの準備' {
    foreach ($dir in @($RuntimeDir, $env:UV_CACHE_DIR, $env:TEMP)) {
        [IO.Directory]::CreateDirectory($dir) | Out-Null
    }
}

Write-Step 'uv の確認'
$uvExe = Find-Exe 'uv.exe'
foreach ($path in @("$env:USERPROFILE\.local\bin\uv.exe", $UvLocalBin, "$RuntimeDir\bin\uv.exe")) {
    if (-not $uvExe -and (Test-Path -LiteralPath $path -PathType Leaf)) { $uvExe = $path }
}
if (-not $uvExe) {
    Invoke-Step 'uv を .runtime に導入（ユーザーの PATH は変更しません）' {
        $installer = Join-Path $env:TEMP ("uv-" + [guid]::NewGuid() + ".ps1")
        try {
            Invoke-WebRequest -Uri 'https://astral.sh/uv/install.ps1' -OutFile $installer -UseBasicParsing
            $env:UV_UNMANAGED_INSTALL = $RuntimeDir
            & "$PSHOME\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File $installer
            if ($LASTEXITCODE -ne 0) { throw 'uv の導入に失敗しました' }
        } finally {
            Remove-Item -LiteralPath $installer -ErrorAction SilentlyContinue
        }
    }
    $uvExe = $UvLocalBin
    if (-not $DryRun -and -not (Test-Path -LiteralPath $uvExe)) {
        $uvExe = Join-Path $RuntimeDir 'bin\uv.exe'
        if (-not (Test-Path -LiteralPath $uvExe)) { throw 'uv.exe が見つかりません' }
    }
}
Write-Ok "uv: $uvExe"

Write-Step "Python $PythonTarget の仮想環境 (.venv)"
if (Test-Path -LiteralPath $PythonExe) {
    Invoke-Step '既存の仮想環境の確認' {
        & $PythonExe -c 'import sys; sys.exit(sys.version_info < (3, 12))'
        if ($LASTEXITCODE -ne 0) { throw '既存の .venv が使用できません。別フォルダに展開してください。' }
    }
} else {
    Invoke-Step 'Python 3.12 を検索し、無ければ .runtime に取得' {
        # グローバルの uv 管理下の Python も、保存先を変える前に確認する。
        # Windows PowerShell 5.1 はネイティブコマンドの標準エラーを例外にすることがある。
        $previous = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $found = & $uvExe python find --system --no-project --no-python-downloads $PythonTarget 2>$null
        } finally { $ErrorActionPreference = $previous }
        $useExisting = ($LASTEXITCODE -eq 0 -and $found -and (Test-Path -LiteralPath $found))
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $RuntimeDir 'python'
        if ($useExisting) {
            Write-Ok "既存の Python を再利用: $found"
            & $uvExe venv --no-python-downloads --python $found $VenvDir
        } else {
            Write-Warn '既存の Python 3.12 を確認できません。uv で展開先の .runtime に用意します。'
            & $uvExe venv --python $PythonTarget $VenvDir
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $PythonExe)) { throw '仮想環境を作成できませんでした' }
    }
}

# ---- 3.5 ローカル導入の印を書く（キャッシュ/モデルをフォルダ配下へ） -----
# .reaper-mcp-local が有ると、reaper_mcp は import 時に REAPER_MCP_CACHE /
# TORCH_HOME / HF_HOME / UV_CACHE_DIR を（未設定なら）このフォルダ配下に向ける。
# 「python -m reaper_mcp」経由でも自動で効く。既存の非ローカル導入は影響なし。
Write-Step 'ローカル導入の印（.reaper-mcp-local）'
Invoke-Step 'ローカルキャッシュの印を書く（モデル/キャッシュをフォルダ配下に収める）' {
    if ($DryRun) { return }
    New-Item -ItemType Directory -Force -Path $LocalCache | Out-Null
    [System.IO.File]::WriteAllText($LocalMarker, "reaper-mcp local install`n", $utf8NoBom)
    Write-Ok "印を書き、キャッシュ/モデルを $LocalCache に向けました"
}

# ---- 4. [analysis] の導入 -------------------------------------------------
Write-Step '解析パッケージの導入: uv pip install -e ".[analysis]"'
Invoke-Step 'pip install -e ".[analysis]"（numpy / soundfile。ラウドネス・帯域・BPM・キー / MIX 解析）' {
    if ($DryRun) { return }
    & $uvExe pip install --python "$PythonExe" -e $AnalysisSpec
    if ($LASTEXITCODE -ne 0) { throw 'pip install [analysis] が終了コード ' + $LASTEXITCODE + ' で失敗' }
}

# ---- 5. [transcribe]（任意）----------------------------------------------
if ($InstallTranscribe) {
    Write-Step '採譜パッケージの導入: uv pip install -e ".[transcribe]" --torch-backend=auto'
    Invoke-Step 'pip install -e ".[transcribe]" --torch-backend=auto（GPU の PyTorch。時間がかかります）' {
        if ($DryRun) { return }
        & $uvExe pip install --python "$PythonExe" -e $TranscribeSpec --torch-backend=auto
        if ($LASTEXITCODE -ne 0) { throw 'pip install [transcribe] が失敗' }
    }
    Invoke-Step '採譜モデルのダウンロード' {
        if ($DryRun) { return }
        & $PythonExe -m reaper_mcp download-models
        if ($LASTEXITCODE -ne 0) { throw '採譜モデルの取得に失敗しました' }
    }
} elseif ($DryRun) {
    Write-Host '    [dry-run] （transcribe は省略。必要なら install.ps1 -InstallTranscribe）' -ForegroundColor DarkGray
}

Invoke-Step '解析機能と MCP ツールの確認' {
    & $PythonExe -c 'import numpy, soundfile, reaper_mcp.analysis.mix'
    if ($LASTEXITCODE -ne 0) { throw '解析機能を読み込めません' }
    & $PythonExe -m reaper_mcp tools
    if ($LASTEXITCODE -ne 0) { throw 'ツールの読み込みに失敗しました' }
}

if (-not $NoAutostart) {
    Invoke-Step 'フォルダ内のブリッジを REAPER の起動時に読み込む' {
        & $PythonExe "$PSScriptRoot\local_bridge.py" enable $ResourceDir
        if ($LASTEXITCODE -ne 0) { throw 'ブリッジの自動起動設定に失敗しました' }
    }
}

# ---- 8. AI_CONNECT.txt ---------------------------------------------------
Write-Step 'AI_CONNECT.txt の生成'
$pythonToml = $PythonExe.Replace('\', '/')

$aiConnect = @"
# reaper-mcp を AI クライアントに登録するための情報（この PC 用に生成）
# このファイルの内容を AI に渡してください。AI が設定ファイルに追記します。

## 1. 起動コマンド（venv の python を直接指す。uv run では起動しない）
command = "$pythonToml"
args    = ["-m", "reaper_mcp", "serve"]

## 2. この PC の絶対パス（コピー用）
python : $pythonToml
venv   : $VenvDir
repo   : $RepoRoot

## 3. AI への依頼文（このまま貼り付けてください）
次の MCP サーバを私のクライアントに登録してください。

- サーバ名: reaper
- command: "$pythonToml"
- args: ["-m", "reaper_mcp", "serve"]

注意事項（必ず守ってください）:
- **既存の設定は消さず、同名の登録があれば重複させずにパスを確認し、必要なときだけこのサーバを登録**してください。
- Codex / Claude が TOML か JSON かは環境に合わせ、既存の他の mcpServers 項目はそのまま残してください。
- 書式の例:
  - .mcp.json（プロジェクト直下）:
      { "mcpServers": { "reaper": { "command": "$pythonToml", "args": ["-m","reaper_mcp","serve"] } } }
  - Codex (config.toml):
      [mcp_servers.reaper]
      command = "$pythonToml"
      args = ["-m", "reaper_mcp", "serve"]
- uv run ではなく、上の絶対パスの python を直接使ってください（複数クライアントで共有しても壊れません）。
- 登録後に必ず、利用可能なら reaper の ping を実行してください。再起動が必要なら案内し、未確認の接続を成功扱いしないでください。

## 4. 登録後の確認
- REAPER を起動しなおすと、
  ブリッジが自動で起動します。
- そのうえで AI に「reaper で ping して」と頼むと疎通を確認できます。
- 詳しい診断は以下を実行:
    & "$PythonExe" -m reaper_mcp doctor
"@

$aiConnectPath = Join-Path $RepoRoot 'AI_CONNECT.txt'
if (-not $DryRun) {
    if ([IO.File]::Exists($aiConnectPath) -and [IO.File]::ReadAllText($aiConnectPath) -cne $aiConnect) {
        $backup = "$aiConnectPath.$([guid]::NewGuid()).bak"
        [IO.File]::Copy($aiConnectPath, $backup)
        Write-Ok "既存のファイルを保存しました: $backup"
    }
    [System.IO.File]::WriteAllText($aiConnectPath, $aiConnect, $utf8NoBom)
    Write-Ok "生成しました: $aiConnectPath"
} else {
    Write-Host "    [dry-run] 生成予定: $aiConnectPath" -ForegroundColor DarkGray
}

if ($DryRun) { exit 0 }
Write-Ok 'セットアップ完了。REAPER を起動しなおしてください。'
if ($NoAutostart) { Write-Warn '自動起動は設定していません。手動でブリッジを実行してください。' }
Write-Host "AI に次のファイルを渡し、MCP 登録を依頼してください: $aiConnectPath"
Write-Host ('診断: & "' + $PythonExe + '" -m reaper_mcp doctor')
exit 0
