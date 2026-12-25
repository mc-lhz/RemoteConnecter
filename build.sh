#!/usr/bin/env bash
# RemoteConnecter Linux 打包脚本 (参照 build.cmd 自动扫描逻辑)
# 用法:
#   ./build.sh              # 默认 --onedir (推荐, 避免 /tmp noexec 与解压延迟)
#   ./build.sh --onefile    # 单文件可执行
#   ./build.sh --upx        # 启用系统 upx 压缩 (需已安装 upx)
#   PYTHON=/path/to/python ./build.sh   # 指定打包用 Python (需含 requirements.txt 依赖)
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-$( [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3 )}"
ONEFILE=0
USE_UPX=0
for arg in "$@"; do
    case "$arg" in
        --onefile) ONEFILE=1 ;;
        --upx) USE_UPX=1 ;;
        *) echo "未知参数: $arg" >&2; exit 1 ;;
    esac
done

modArgs=(--hidden-import functions.shared --hidden-import hosts.blueprintHost
         --hidden-import hosts.pluginHost --hidden-import ptyprocess)
while IFS= read -r -d '' f; do
    rel="${f#./}"
    rel="${rel%.py}"
    modArgs+=(--hidden-import "${rel//\//.}")
done < <(find functions -name '*_bp.py' -print0 | sort -z)

dataArgs=()
for pkg in functions/*/; do
    pkg="${pkg%/}"
    for sub in templates static; do
        if [ -d "${pkg}/${sub}" ]; then
            dataArgs+=(--add-data "${pkg}/${sub}:${pkg}/${sub}")
        fi
    done
done
[ -d plugins ] && dataArgs+=(--add-data "plugins:plugins")

binArgs=()
if [ -f bin/ffmpeg ]; then
    binArgs+=(--add-binary "bin/ffmpeg:bin")
else
    echo "提示: 未找到 bin/ffmpeg, 将依赖系统 PATH 中的 ffmpeg (B站音乐转码需要)"
fi

pluginArgs=(--paths plugins/proxy/lib --collect-all bs4 --collect-all soupsieve
            --collect-all charset_normalizer --collect-submodules html
            --hidden-import _markupbase)

pyinstallerArgs=()
if [ "$ONEFILE" -eq 1 ]; then
    pyinstallerArgs+=(-F)
else
    pyinstallerArgs+=(-D)
fi
if [ "$USE_UPX" -eq 1 ] && command -v upx >/dev/null 2>&1; then
    pyinstallerArgs+=(--upx-dir "$(dirname "$(command -v upx)")")
fi

echo "Building with $PYTHON ..."
"$PYTHON" -m PyInstaller --noconfirm "${pyinstallerArgs[@]}" \
    "${pluginArgs[@]}" "${modArgs[@]}" "${dataArgs[@]}" "${binArgs[@]}" \
    RemoteConnecter.py

if [ "$ONEFILE" -eq 1 ]; then
    echo "Done: dist/RemoteConnecter"
else
    echo "Done: dist/RemoteConnecter/RemoteConnecter"
fi
