#!/usr/bin/env bash
#
# upload-capture-images.sh — 日记与笔记图片上传统一入口
#
# 用法:
#   ./upload-capture-images.sh --vault-root <知识库绝对路径> [描述1] <图片路径1> ...
#   ./upload-capture-images.sh --vault-root <知识库绝对路径>
#
# 输出:
#   Markdown 图片链接列表。
#
# 行为:
#   1. 调用 prepare-image-upload-inputs.sh 解析本地路径或剪贴板图片；
#   2. 调用 upload-images.sh 通过 PicGo 上传；
#   3. 自动清理 prepare 阶段产生的临时文件。
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREPARE_SCRIPT="$SCRIPT_DIR/prepare-image-upload-inputs.sh"
UPLOAD_SCRIPT="$SCRIPT_DIR/upload-images.sh"

if [ "$#" -lt 2 ] || [ "$1" != "--vault-root" ]; then
    echo "[ERROR] 用法：$0 --vault-root <知识库绝对路径> [描述] <图片路径> ..." >&2
    exit 1
fi

VAULT_ROOT="$2"
shift 2

if [ ! -x "$PREPARE_SCRIPT" ]; then
    echo "[ERROR] 找不到可执行脚本：$PREPARE_SCRIPT" >&2
    exit 1
fi

if [ ! -x "$UPLOAD_SCRIPT" ]; then
    echo "[ERROR] 找不到可执行脚本：$UPLOAD_SCRIPT" >&2
    exit 1
fi

prepare_output="$("$PREPARE_SCRIPT" --vault-root "$VAULT_ROOT" "$@")"

upload_args=()
cleanup_paths=()

while IFS=$'\t' read -r desc filepath cleanup; do
    [ -n "$filepath" ] || continue

    if [ ! -f "$filepath" ]; then
        echo "[ERROR] 图片路径不存在：$filepath" >&2
        exit 2
    fi

    # HEIC 自动转 JPG（Obsidian 不支持 HEIC 显示）
    if [[ "$filepath" =~ \.[Hh][Ee][Ii][Cc]$ ]]; then
        converted="${filepath%.*}.jpg"
        if sips -s format jpeg "$filepath" --out "$converted" >/dev/null 2>&1 && [ -f "$converted" ]; then
            if [ "$cleanup" = "1" ]; then
                rm -f "$filepath"
            fi
            filepath="$converted"
            cleanup="1"
        else
            echo "[WARN] HEIC 转 JPG 失败，将直接上传原始 HEIC 文件：$filepath" >&2
        fi
    fi

    upload_args+=("$desc" "$filepath")

    if [ "$cleanup" = "1" ]; then
        cleanup_paths+=("$filepath")
    fi
done <<EOF
$prepare_output
EOF

cleanup_temp_files() {
    local path
    if [ "${#cleanup_paths[@]}" -eq 0 ]; then
        return 0
    fi

    for path in "${cleanup_paths[@]}"; do
        rm -f "$path"
    done
}

trap cleanup_temp_files EXIT

if [ "${#upload_args[@]}" -eq 0 ]; then
    echo "[ERROR] 未解析到可上传的图片。" >&2
    exit 2
fi

"$UPLOAD_SCRIPT" --vault-root "$VAULT_ROOT" "${upload_args[@]}"
