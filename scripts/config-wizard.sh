#!/usr/bin/env bash
# 安装/重配置向导：只生成结果文件；用户配置由 apply-wizard-config.py 应用。
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEFAULTS=0 RECONFIGURE=0 NO_SECRET_CONFIG=0 VOICE_OVERRIDE=""
RIME_OVERRIDE="" ZHWIKI_OVERRIDE="" MOEGIRL_OVERRIDE="" DENOISE_OVERRIDE=""
usage() {
  printf '%s\n' '用法：scripts/config-wizard.sh [--defaults] [--reconfigure]' \
    '逐题配置；回车接受当前值，Ctrl+C 取消且不修改用户配置。' \
    '--defaults：使用当前配置或仓库默认值，不提问。' \
    '--reconfigure：跳过只用于安装的资产问题。' \
    '--voice-plan local-qwen|siliconflow|mimo-cloud|volc|keyboard-only：指定方案并跳过该题。' \
    '--no-rime-ice / --no-zhwiki / --no-moegirl / --no-denoise：指定不安装并跳过对应题。' \
    '结果路径为 stdout 最后一行；也可通过 VOICE_IME_WIZARD_RESULT 指定。' \
    'GTK 热键支持 <Control><Alt>v 或 Ctrl+Alt+V；当前引擎仅支持字母主键。'
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --defaults) DEFAULTS=1 ;;
    --reconfigure) RECONFIGURE=1; NO_SECRET_CONFIG=1 ;;
    --no-secret-config) NO_SECRET_CONFIG=1 ;;
    --voice-plan)
      shift; VOICE_OVERRIDE="${1:-}"
      case "$VOICE_OVERRIDE" in local-qwen|siliconflow|mimo-cloud|volc|keyboard-only) ;; *) echo '错误：语音方案不合法' >&2; exit 2 ;; esac ;;
    --no-rime-ice) RIME_OVERRIDE=n ;;
    --no-zhwiki) ZHWIKI_OVERRIDE=n ;;
    --no-moegirl) MOEGIRL_OVERRIDE=n ;;
    --no-denoise) DENOISE_OVERRIDE=n ;;
    -h|--help) usage; exit 0 ;;
    *) echo "错误：未知参数 $1（查看 --help）" >&2; exit 2 ;;
  esac
  shift
done
PYTHON="${VOICE_IME_WIZARD_PYTHON:-python3}"
GENERATED_RESULT=""
cleanup_result() {
  [[ -z "${VOICE_IME_WIZARD_RESULT:-}" && -n "$GENERATED_RESULT" ]] || return 0
  "$PYTHON" - "$GENERATED_RESULT" <<'PY_CLEAN'
import sys, tempfile
from pathlib import Path
p = Path(sys.argv[1])
# 只删除自己创建的、位于 TMPDIR 的匹配结果，绝不删除用户路径。
if p.parent.resolve() == Path(tempfile.gettempdir()).resolve() and p.name.startswith('ibus-voice-ime-wizard-') and p.suffix == '.json' and not p.is_symlink():
    p.unlink(missing_ok=True)
PY_CLEAN
}
trap cleanup_result EXIT
trap 'printf "\n已取消配置向导，用户配置未修改。\n" >&2; exit 130' INT
trap 'printf "\n配置向导已终止，用户配置未修改。\n" >&2; exit 143' TERM
DEFAULT_JSON="$("$PYTHON" "$ROOT_DIR/scripts/apply-wizard-config.py" --wizard-defaults)"
mapfile -t VALUES < <("$PYTHON" - "$DEFAULT_JSON" <<'PY'
import json, sys
v = json.loads(sys.argv[1])
for value in (v['voice_plan'], v['qwen_model'], v['hotkeys']['voice'],
              v['hotkeys']['raw'], v['hotkeys']['paste'],
              'null' if v['postprocess'] is None else ('y' if v['postprocess'] else 'n'),
              v.get('pip_index', 'tsinghua'), v.get('pip_index_url', ''),
              'y' if v['qwen_cloud_fallback'] else 'n', v['siliconflow_model']):
    print(value)
PY
)
[[ ${#VALUES[@]} -eq 10 ]] || { echo '错误：无法读取向导默认配置' >&2; exit 1; }
VOICE_PLAN="${VALUES[0]}" QWEN_MODEL="${VALUES[1]}"
QWEN_DOWNLOAD="$QWEN_MODEL"
VOICE_HOTKEY="${VALUES[2]}" RAW_HOTKEY="${VALUES[3]}" PASTE_HOTKEY="${VALUES[4]}"
POSTPROCESS="${VALUES[5]}"
LLM_CONFIGURE=n QWEN_CLOUD_FALLBACK="${VALUES[8]}" SILICONFLOW_MODEL="${VALUES[9]}"
FALLBACK_ANSWERED=0
# pip 包源当前值三态：official=官方 PyPI（哨兵 VOICE_IME_PIP_INDEX_URL=default），
# tsinghua=清华镜像（默认，未设置任何覆盖），custom=用户显式设置的自定义 URL
# （进程环境优先、environment.d 持久行兜底；pip_index_url 为 custom 态展示用原始值）。
PIP_INDEX="${VALUES[6]}" PIP_INDEX_URL="${VALUES[7]}"
RIME=y ZHWIKI=y MOEGIRL=y DENOISE=y
ANSWER=""
# setup 与向导均捕获 stdout。菜单绘制用 stderr 对应的终端，索引仍写回
# 捕获通道；独立 tui-select.py 的公开 stdout/TTY 契约保持不变。
tui_select() {
  if [[ ! -f "$ROOT_DIR/scripts/tui-select.py" ]]; then
    echo "错误：缺少 scripts/tui-select.py（仓库不完整？），交互选择不可用；可用 --defaults 或修复仓库后重试。" >&2
    exit 1
  fi
  "$PYTHON" -c 'import runpy, sys
path = sys.argv.pop(1)
namespace = runpy.run_path(path)
output = sys.stdout
sys.stdout = sys.stderr
sys.exit(namespace["main"](output))' "$ROOT_DIR/scripts/tui-select.py" "$@"
}
ask_choice() {
  local title="$1" current="$2" default=0 index=0 selected
  shift 2
  local options=("$@") labels=() label
  for selected in "${options[@]}"; do
    if [[ "$selected" == "$current" ]]; then default="$index"; fi
    case "$selected" in
      local-qwen) label='本地 Qwen（local-qwen）' ;;
      siliconflow) label='硅基流动云端（siliconflow）' ;;
      mimo-cloud) label='小米 MiMo 云端（mimo-cloud）' ;;
      volc) label='火山豆包云端（volc）' ;;
      keyboard-only) label='仅键盘输入（keyboard-only）' ;;
      both) label='双档（1.7B + 0.6B）' ;;
      y) label='启用（y）' ;;
      n) label='关闭（n）' ;;
      tsinghua) label='清华镜像（默认）' ;;
      official) label='官方 PyPI（pypi.org）' ;;
      custom) label="保持当前自定义 URL（${PIP_INDEX_URL:-当前环境自定义值}，回车保持）" ;;
      *) label="$selected" ;;
    esac
    labels+=("$label")
    index=$((index + 1))
  done
  if [[ "$DEFAULTS" -eq 1 ]]; then
    printf '%s [当前/默认：%s]：采用默认\n' "$title" "$current" >&2
    selected="$default"
  else
    selected="$(tui_select --title "$title" --default "$default" -- "${labels[@]}")"
  fi
  ANSWER="${options[$selected]}"
  printf '已选：%s\n' "${labels[$selected]}" >&2
}
ask_hotkey() {
  local label="$1" current="$2" reply normalized mode
  if [[ "$DEFAULTS" -eq 0 && -t 0 && -t 2 ]]; then
    # 按键录入是实验性：终端/桌面可能先截获组合（实测 Ctrl+B 可录、
    # Ctrl+Alt+字母常被 GNOME/IBus 抢走），因此手动输入为默认推荐。
    mode="$(tui_select --title "$label [当前/默认：$current]" --default 2 -- \
      '手动输入（推荐）' '直接按键录入（实验性）' '保持当前/默认')"
    case "$mode" in
      1)
        ANSWER="$(tui_select --capture --title "$label" --expect-format '修饰键+单字母，例如 Ctrl+Alt+V')"
        printf '已选：%s\n' "$ANSWER" >&2
        return ;;
      2)
        if normalized="$("$PYTHON" "$ROOT_DIR/scripts/apply-wizard-config.py" --validate-hotkey "$current" 2>/dev/null)"; then
          ANSWER="$normalized"
          printf '已选：%s\n' "$ANSWER" >&2
          return
        fi
        echo '当前热键不合法，请手动输入修正。' >&2 ;;
    esac
  fi
  while true; do
    printf '%s [当前/默认：%s]：' "$label" "$current" >&2
    if [[ "$DEFAULTS" -eq 1 ]]; then
      printf '采用默认\n' >&2
      reply="$current"
    else
      if ! IFS= read -r reply; then
        echo '输入已结束，向导取消；需要无人值守请使用 --defaults。' >&2
        exit 1
      fi
      [[ -n "$reply" ]] || reply="$current"
    fi
    if normalized="$("$PYTHON" "$ROOT_DIR/scripts/apply-wizard-config.py" --validate-hotkey "$reply" 2>/dev/null)"; then
      ANSWER="$normalized"
      printf '已选：%s\n' "$ANSWER" >&2
      return
    fi
    echo '输入不合法，请重试；热键仅支持修饰键加单字母或裸字母。' >&2
    [[ "$DEFAULTS" -ne 1 ]] || { echo '错误：现有配置不合法，请交互修正。' >&2; exit 1; }
  done
}
printf '== 配置向导（回车接受当前/默认值）==\n' >&2
if [[ "$DEFAULTS" -eq 0 ]]; then
  printf '↑↓ 移动 / 数字直选 / 回车确认 / Esc 取消\n' >&2
fi
if [[ -n "$VOICE_OVERRIDE" ]]; then
  VOICE_PLAN="$VOICE_OVERRIDE"
  printf '语音方案：%s（显式参数，跳过提问）\n' "$VOICE_PLAN" >&2
else
  ask_choice '语音方案' "$VOICE_PLAN" local-qwen siliconflow mimo-cloud volc keyboard-only
  VOICE_PLAN="$ANSWER"
fi
if [[ "$VOICE_PLAN" == local-qwen ]]; then
  if [[ "$RECONFIGURE" -eq 0 ]]; then
    ask_choice '本地 Qwen 下载（1.7B / 0.6B / 双档）' "$QWEN_DOWNLOAD" 1.7b 0.6b both
    QWEN_DOWNLOAD="$ANSWER"
    [[ "$QWEN_DOWNLOAD" == both ]] || QWEN_MODEL="$QWEN_DOWNLOAD"
  fi
  while true; do
    ask_choice '默认 Qwen 模型' "$QWEN_MODEL" 1.7b 0.6b
    QWEN_MODEL="$ANSWER"
    if [[ "$RECONFIGURE" -eq 1 || "$QWEN_DOWNLOAD" == both || "$QWEN_MODEL" == "$QWEN_DOWNLOAD" ]]; then break; fi
    echo '默认模型必须在本次下载集合中，请重新选择。' >&2
    [[ "$DEFAULTS" -ne 1 ]] || exit 1
  done
  # pip 包源（Python 依赖下载）：有用户的代理会内容级劫持镜像请求导致安装失败，
  # 因此提供显式绕开镜像的官方 PyPI 选项；默认仍是清华镜像（与现状一致）。
  # custom 态（用户已显式设置自定义 URL，进程环境或 environment.d 持久行）作为
  # 可见的第三种「当前值」呈现：菜单追加「保持当前自定义 URL」为回车默认项
  # （原样透传给安装链，不折叠成清华），两项显式改选（清华/官方）不变——
  # 显式改选按用户选择覆盖环境（tsinghua 清持久行 + setup 侧 unset）。
  if [[ "$PIP_INDEX" == custom ]]; then
    printf '注：当前已显式设置自定义包源 URL（%s）；回车/默认保持该值原样用于本次安装，显式选清华镜像或官方 PyPI 将覆盖它（含清除持久化行）。\n' "${PIP_INDEX_URL:-当前环境自定义值}" >&2
    ask_choice 'pip 包源（Python 依赖下载）' custom tsinghua official custom
  else
    ask_choice 'pip 包源（Python 依赖下载）' "$PIP_INDEX" tsinghua official
  fi
  PIP_INDEX="$ANSWER"
  if [[ "$PIP_INDEX" == official ]]; then
    printf '已选官方 PyPI：绕开镜像直用 pypi.org，通常需要代理——建议配合 --proxy http://127.0.0.1:7890 运行安装，或先 export http_proxy/https_proxy 代理变量。\n' >&2
  fi
fi
ask_hotkey '语音热键（例如 Ctrl+Alt+V）' "$VOICE_HOTKEY"; VOICE_HOTKEY="$ANSWER"
ask_hotkey '原文热键（例如 Ctrl+Alt+B）' "$RAW_HOTKEY"; RAW_HOTKEY="$ANSWER"
ask_hotkey '粘贴热键（例如 Ctrl+Alt+P）' "$PASTE_HOTKEY"; PASTE_HOTKEY="$ANSWER"
if [[ "$POSTPROCESS" == null ]]; then
  echo '未配置云端 LLM（llm.json 不存在），可稍后运行 scripts/setup-llm-cloud.sh' >&2
else
  ask_choice '启用 LLM 后处理？y/n' "$POSTPROCESS" y n; POSTPROCESS="$ANSWER"
fi
# 详细连接/预算与凭据由独立 helper 在执行确认后读取；结果只带选择。
if [[ "$NO_SECRET_CONFIG" -eq 0 && "$DEFAULTS" -eq 0 ]]; then
  ask_choice '现在配置/编辑 LLM 连接与输入输出 token 预算？（API Key 隐藏输入；文本会送服务商，可能计费）' n n y
  LLM_CONFIGURE="$ANSWER"
  if [[ "$VOICE_PLAN" == local-qwen ]]; then
    printf '注意：启用 Qwen 云兜底后，CUDA 显存不足时会将当次音频上传硅基流动，可能计费；仅当次兜底，不切换本地主渠道。原文热键仅跳过 LLM，也可能上传音频。\n' >&2
    ask_choice 'Qwen 显存不足时使用硅基流动云兜底？' "$QWEN_CLOUD_FALLBACK" n y
    QWEN_CLOUD_FALLBACK="$ANSWER"; FALLBACK_ANSWERED=1
    if [[ "$QWEN_CLOUD_FALLBACK" == y ]]; then
      printf '硅基流动 ASR 模型 [当前/默认：%s]（回车保持）：' "$SILICONFLOW_MODEL" >&2
      if ! IFS= read -r model_reply; then
        echo '输入已结束，向导取消。' >&2; exit 1
      fi
      [[ -z "$model_reply" ]] || SILICONFLOW_MODEL="$model_reply"
    fi
  fi
else
  printf '保持已有云配置；本模式不新增密钥交互。独立详配：python3 scripts/configure-llm-cloud.py；PYTHONPATH=src python3 -m ibus_voice_ime.asr.cloud_credentials siliconflow configure\n' >&2
fi
if [[ "$RECONFIGURE" -eq 0 ]]; then
  ASSET_KEYS=() ASSET_LABELS=() ASSET_CHECKED=()
  for asset in RIME ZHWIKI MOEGIRL DENOISE; do
    override="${asset}_OVERRIDE"
    if [[ -n "${!override}" ]]; then
      printf -v "$asset" '%s' "${!override}"
      continue
    fi
    case "$asset" in
      RIME) label='安装 rime-ice 词库' ;;
      ZHWIKI) label='安装 zhwiki 扩展词典' ;;
      MOEGIRL) label='安装 moegirl 扩展词典' ;;
      DENOISE) label='安装 RNNoise 降噪资产' ;;
    esac
    [[ "${!asset}" != y ]] || ASSET_CHECKED+=("${#ASSET_KEYS[@]}")
    ASSET_KEYS+=("$asset"); ASSET_LABELS+=("$label")
  done
  if [[ ${#ASSET_KEYS[@]} -gt 0 ]]; then
    if [[ "$DEFAULTS" -eq 1 ]]; then
      selected="${ASSET_CHECKED[*]}"
      printf '词库与降噪资产：采用默认\n' >&2
    else
      selected="$(tui_select --multi --title '词库与降噪资产（空格/数字切换勾选，回车确认）' \
        --checked "${ASSET_CHECKED[*]}" -- "${ASSET_LABELS[@]}")"
    fi
    ASSET_CONFIRM=()
    for ((index=0; index<${#ASSET_KEYS[@]}; index++)); do
      asset="${ASSET_KEYS[$index]}"
      printf -v "$asset" '%s' n
      if [[ " $selected " == *" $index "* ]]; then
        printf -v "$asset" '%s' y
        ASSET_CONFIRM+=("${ASSET_LABELS[$index]}")
      fi
    done
    printf '已选：%s\n' "${ASSET_CONFIRM[*]:-不安装任何可选资产}" >&2
  fi
fi
case "$VOICE_PLAN" in
  siliconflow)
    echo "安装完成后用 VOICE_IME_SILICONFLOW_API_KEY='你的密钥' ./scripts/switch-siliconflow-asr.sh 设置；密钥只用于该子进程，向导结果与 config.json 不保存密钥。" >&2 ;;
  mimo-cloud)
    echo "安装完成后用 VOICE_IME_MIMO_API_KEY='你的密钥' ./scripts/switch-mimo-cloud-asr.sh cn 设置，或显式设置 XIAOMI_TOKEN_PLAN_CN_API_KEY 环境变量；向导不保存密钥。" >&2 ;;
  volc)
    echo "安装完成后用 VOICE_IME_VOLC_API_KEY='你的密钥' ./scripts/switch-volc-bigmodel-asr.sh 设置，或显式设置 VOLC_BIGMODEL_ASR_API_KEY 环境变量；向导不保存密钥。" >&2 ;;
esac
# 只有全部回答有效时才写结果；临时文件为 0600，stdout 不含提示或密钥。
if [[ -z "${VOICE_IME_WIZARD_RESULT:-}" ]]; then
  GENERATED_RESULT="$("$PYTHON" -c 'import os,tempfile; fd,p=tempfile.mkstemp(prefix="ibus-voice-ime-wizard-",suffix=".json"); os.close(fd); print(p)')"
fi
RESULT_OUTPUT="$("$PYTHON" - "$ROOT_DIR" "${VOICE_IME_WIZARD_RESULT:-$GENERATED_RESULT}" "$VOICE_PLAN" "$QWEN_DOWNLOAD" "$QWEN_MODEL" \
  "$VOICE_HOTKEY" "$RAW_HOTKEY" "$PASTE_HOTKEY" "$POSTPROCESS" \
  "$RIME" "$ZHWIKI" "$MOEGIRL" "$DENOISE" "$RECONFIGURE" "$PIP_INDEX" "$PIP_INDEX_URL" "$LLM_CONFIGURE" "$QWEN_CLOUD_FALLBACK" "$FALLBACK_ANSWERED" "$SILICONFLOW_MODEL" <<'PY'
import json, os, sys, tempfile
from pathlib import Path
root, path, plan, download, model, voice, raw, paste, postprocess, rime, zhwiki, moegirl, denoise, reconfigure, pip_index, pip_index_url, llm_configure, fallback, fallback_answered, siliconflow_model = sys.argv[1:]
sys.path.insert(0, str(Path(root) / 'src'))
from ibus_voice_ime import config
result = {
    'voice_plan': plan,
    'qwen_sizes': ['0.6B', '1.7B'] if download == 'both' else [download[:-1] + 'B'],
    'qwen_model': model,
    'hotkeys': {'voice': voice, 'raw': raw, 'paste': paste},
    'llm_configure': llm_configure == 'y',
    'postprocess': None if postprocess == 'null' else postprocess == 'y',
    'assets': {'rime_ice': rime == 'y', 'zhwiki': zhwiki == 'y', 'moegirl': moegirl == 'y', 'denoise': denoise == 'y'},
    'reconfigure': reconfigure == '1',
}
# pip 包源只在实际下载 Python 依赖（本地 Qwen 方案）时提问；未提问不写该键，
# 应用器据此「不动既有持久化」，避免云端/仅键盘安装误清用户的包源选择。
# custom 态额外携带解析出的原始 URL（进程环境优先、否则 environment.d 持久行）：
# URL 可能只存在于 environment.d 而进程环境没有，setup.sh 据此注入当次子进程链
# （与 official 哨兵注入对称）；official/tsinghua 态该字段为空。
if plan == 'local-qwen':
    result['pip_index'] = pip_index
    result['pip_index_url'] = pip_index_url if pip_index == 'custom' else ''
# Every answered privacy question persists a literal bool, including denial.
# Otherwise an invalid env override could disappear and expose old JSON true.
if fallback_answered == '1':
    result['qwen_cloud_fallback'] = fallback == 'y'
    if fallback == 'y':
        result['siliconflow_model'] = siliconflow_model
if path:
    target = Path(path).expanduser().absolute()
    config_path = config.user_config_path()
    if target.resolve() == config_path.resolve() or (target.exists() and config_path.exists() and target.samefile(config_path)):
        print('错误：向导结果路径不能是用户配置文件；用户配置未修改。', file=sys.stderr)
        sys.exit(1)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 指定结果文件通常为 setup 预创建的 mktemp；拒绝符号链接。
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
else:
    fd, name = tempfile.mkstemp(prefix='ibus-voice-ime-wizard-', suffix='.json')
    target = Path(name)
with os.fdopen(fd, 'w', encoding='utf-8') as stream:
    json.dump(result, stream, ensure_ascii=False, indent=2)
    stream.write('\n')
print(target)
PY
)"
printf '%s\n' "$RESULT_OUTPUT"
