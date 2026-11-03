#!/usr/bin/env bash
#
# prepare-image-upload-inputs.sh — 将图片输入解析为可上传的本地文件路径
#
# 用法:
#   ./prepare-image-upload-inputs.sh --vault-root <知识库绝对路径> [描述1] <图片路径1> ...
#   ./prepare-image-upload-inputs.sh --vault-root <知识库绝对路径>
#
# 输出:
#   每行一个 TSV: <描述>\t<图片路径>\t<是否临时文件>
#   第三列为 1 时，调用方应在上传完成后删除该文件。
#
# 行为:
#   - 传入本地路径时，只校验路径并原样输出。
#   - 没有传入路径时，尝试读取 macOS 剪贴板：
#     1. 优先读取 file URL 指向的图片文件；
#     2. 其次按 JPEG -> PNG -> TIFF 的优先级将剪贴板图片临时落盘到 90-多媒体资源；
#     3. 临时文件只作为上传中转。
#

set -euo pipefail

if [ "$#" -lt 2 ] || [ "$1" != "--vault-root" ]; then
    echo "[ERROR] 用法：$0 --vault-root <知识库绝对路径> [描述] <图片路径> ..." >&2
    exit 1
fi

VAULT_ROOT="$2"
shift 2

if [ ! -d "$VAULT_ROOT" ] || [[ "$VAULT_ROOT" != /* ]]; then
    echo "[ERROR] --vault-root 必须是存在的知识库绝对目录：$VAULT_ROOT" >&2
    exit 1
fi

TEMP_DIR="$VAULT_ROOT/90-多媒体资源"

is_image_file() {
    local path="$1"
    local lower
    lower="$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')"
    case "$lower" in
        *.jpg|*.jpeg|*.png|*.webp|*.gif|*.heic|*.avif|*.tif|*.tiff|*.bmp|*.jp2) return 0 ;;
        *) return 1 ;;
    esac
}

emit() {
    local desc="$1"
    local path="$2"
    local cleanup="$3"
    printf '%s\t%s\t%s\n' "$desc" "$path" "$cleanup"
}

emit_args() {
    local -a args=("$@")
    local i=0

    while [ "$i" -lt "${#args[@]}" ]; do
        local arg="${args[$i]}"
        local desc=""
        local filepath=""

        if [ -f "$arg" ]; then
            filepath="$arg"
        else
            local next=$((i + 1))
            if [ "$next" -lt "${#args[@]}" ] && [ -f "${args[$next]}" ]; then
                desc="$arg"
                filepath="${args[$next]}"
                i="$next"
            else
                if [ "$next" -lt "${#args[@]}" ]; then
                    echo "[ERROR] 图片路径不存在：${args[$next]}" >&2
                else
                    echo "[ERROR] 图片路径不存在：$arg" >&2
                fi
                exit 2
            fi
        fi

        if ! is_image_file "$filepath"; then
            echo "[ERROR] 不是支持的图片文件：$filepath" >&2
            exit 2
        fi

        if [ -z "$desc" ]; then
            local basename
            basename="$(basename "$filepath")"
            desc="${basename%.*}"
        fi

        emit "$desc" "$filepath" "0"
        i=$((i + 1))
    done
}

clipboard_file_url_path() {
    osascript <<'OSA' 2>/dev/null || true
try
  set hfsPath to (the clipboard as «class furl») as text
  set posixPath to POSIX path of hfsPath
  return posixPath
on error
  return ""
end try
OSA
}

save_clipboard_picture() {
    local format="$1"
    local out="$2"

    case "$format" in
        jpeg)
            osascript <<OSA
set outFile to POSIX file "$out"
set imgData to the clipboard as JPEG picture
set fileRef to open for access outFile with write permission
set eof fileRef to 0
write imgData to fileRef
close access fileRef
OSA
            ;;
        png)
            osascript <<OSA
set outFile to POSIX file "$out"
set imgData to the clipboard as «class PNGf»
set fileRef to open for access outFile with write permission
set eof fileRef to 0
write imgData to fileRef
close access fileRef
OSA
            ;;
        tiff)
            osascript <<OSA
set outFile to POSIX file "$out"
set imgData to the clipboard as TIFF picture
set fileRef to open for access outFile with write permission
set eof fileRef to 0
write imgData to fileRef
close access fileRef
OSA
            ;;
        *)
            return 1
            ;;
    esac
}

emit_clipboard() {
    local path
    path="$(clipboard_file_url_path)"

    if [ -n "$path" ] && [ -f "$path" ] && is_image_file "$path"; then
        local basename
        basename="$(basename "$path")"
        emit "${basename%.*}" "$path" "0"
        return 0
    fi

    mkdir -p "$TEMP_DIR"

    local stamp
    stamp="$(date +%Y%m%d%H%M%S)"

    local ext format out
    for format in jpeg png tiff; do
        case "$format" in
            jpeg) ext="jpg" ;;
            png) ext="png" ;;
            tiff) ext="tiff" ;;
        esac

        out="$TEMP_DIR/capture-upload-temp-$stamp.$ext"
        if save_clipboard_picture "$format" "$out" >/dev/null 2>&1 && [ -s "$out" ]; then
            emit "剪贴板图片" "$out" "1"
            return 0
        fi
        rm -f "$out"
    done

    echo "[ERROR] 剪贴板中没有可读取的图片数据，请重新复制图片或提供本地图片路径。" >&2
    exit 3
}

if [ "$#" -gt 0 ]; then
    emit_args "$@"
else
    emit_clipboard
fi
