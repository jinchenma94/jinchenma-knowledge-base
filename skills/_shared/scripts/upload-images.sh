#!/usr/bin/env bash
#
# upload-images.sh — 共享的 PicGo 图片上传与本地 fallback 脚本
# 用法: ./upload-images.sh --vault-root <知识库绝对路径> [描述1] <图片1> ...
# 输出: Markdown 图片链接列表
#
# 前置条件:
#   - 默认保存本地；图床模式需先明确配置服务地址
#   - curl 已安装
#

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_CONFIG=$(python3 "$SCRIPT_DIR/../../../scripts/image-config.py") || exit 2
IMAGE_MODE="${JKB_IMAGE_MODE:-${IMAGE_CONFIG%%$'\n'*}}"
PICGO_API="${JKB_PICGO_URL:-${IMAGE_CONFIG#*$'\n'}}"
if [ "$IMAGE_MODE" = picgo ] && [ -z "$PICGO_API" ]; then
    echo "[ERROR] 图床模式缺少服务地址" >&2; exit 2
fi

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

LOCAL_DIR="$VAULT_ROOT/90-多媒体资源/图片/原始资料"

# 确保本地 fallback 目录存在
mkdir -p "$LOCAL_DIR"

# 解析参数: 交替传入 "描述" "图片路径"
# 如果没有描述，则使用文件名（去掉扩展名）
results=()
failures=()
failure_digests=()

fallback_local() {
    local desc="$1"
    local filepath="$2"
    local basename_value digest stamp local_path relpath safe_desc existing_digest counter
    basename_value="$(basename "$filepath")"
    digest="$(shasum -a 256 "$filepath" | awk '{print $1}')"
    stamp="$(date +%Y%m%d%H%M%S)"
    local_path="$LOCAL_DIR/$stamp-$basename_value"
    if [ -e "$local_path" ]; then
        local_path="$LOCAL_DIR/$stamp-${digest:0:8}-$basename_value"
    fi
    counter=2
    while [ -e "$local_path" ]; do
        existing_digest="$(shasum -a 256 "$local_path" | awk '{print $1}')"
        if [ "$existing_digest" = "$digest" ]; then
            break
        fi
        local_path="$LOCAL_DIR/$stamp-${digest:0:8}-$counter-$basename_value"
        counter=$((counter + 1))
    done
    if [ ! -e "$local_path" ]; then
        if ! cp "$filepath" "$local_path"; then
            echo "[ERROR] 本地图片转存失败：$filepath" >&2
            exit 2
        fi
    fi
    relpath="${local_path#"$VAULT_ROOT/"}"
    safe_desc="${desc//|/-}"
    safe_desc="${safe_desc//]/}"
    results+=("![[${relpath}|${safe_desc}]]")
    failures+=("$basename_value")
    failure_digests+=("$digest")
}

declare -a args=("$@")
i=0
while [ $i -lt ${#args[@]} ]; do
    arg="${args[$i]}"

    # 判断当前参数是描述还是路径
    if [ -f "$arg" ]; then
        # 没有描述，直接用路径
        desc=""
        filepath="$arg"
    else
        # 可能是描述，看下一个是路径吗
        next=$((i + 1))
        if [ $next -lt ${#args[@]} ] && [ -f "${args[$next]}" ]; then
            desc="$arg"
            filepath="${args[$next]}"
            i=$next
        else
            # 下一个是描述或不存在，当前视为路径（容错）
            if [ $next -lt ${#args[@]} ]; then
                echo "[ERROR] 图片路径不存在：${args[$next]}" >&2
            else
                echo "[ERROR] 图片路径不存在：$arg" >&2
            fi
            exit 2
        fi
    fi

    if [ ! -f "$filepath" ]; then
        echo "[ERROR] 图片路径不存在：$filepath" >&2
        exit 2
    fi

    # 如果没传描述，用文件名去掉扩展名
    if [ -z "$desc" ]; then
        basename=$(basename "$filepath")
        desc="${basename%.*}"
    fi

    if [ "$IMAGE_MODE" = local ]; then
        fallback_local "$desc" "$filepath"
        i=$((i + 1))
        continue
    fi
    # 上传
    response=$(curl -s --connect-timeout 3 --max-time 20 -X POST "$PICGO_API" -F "files=@$filepath" 2>/dev/null)
    if [ $? -ne 0 ] || [ -z "$response" ]; then
        # API 无响应，fallback 本地
        fallback_local "$desc" "$filepath"
    else
        # 解析 JSON
        url=$(echo "$response" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('result',[None])[0] or '')" 2>/dev/null)
        if [ -z "$url" ]; then
            url=$(echo "$response" | grep -oE 'https?://[^" ]+' | head -1)
        fi

        if [ -n "$url" ]; then
            results+=("![$desc]($url)")
        else
            fallback_local "$desc" "$filepath"
        fi
    fi

    i=$((i + 1))
done

# 输出结果
for line in "${results[@]}"; do
    echo "$line"
done

# 如果有失败，输出到 stderr
if [ ${#failures[@]} -gt 0 ]; then
    echo "" >&2
    for index in "${!failures[@]}"; do
        printf '[WARN] %s: 已保存本地附件（SHA-256: %s）\n' \
            "${failures[$index]}" "${failure_digests[$index]}" >&2
    done
fi
