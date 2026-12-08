#!/usr/bin/env bash
# GPU 保活程序的停启入口（labmon 发到服务器上的那份：worker start 时与 labmon_worker.py 一起写到 worker_home，只取 main 上已提交的版本，#105）。
#
#   ka.sh running [<gpu>...]   有则逐行打印保活的进程组号，退出码 0；无则退出码 1（可传一个或多个物理卡号，空格或逗号分隔）
#   ka.sh status  [<gpu>...]   逐行打印“卡号 进程组号”（无单卡隔离的记为 *），有则退出码 0；无则退出码 1
#   ka.sh stop    [<gpu>...]   终止全部或指定卡的保活并确认已退出：0 停了（或本来就没有）；1 发完 TERM、KILL 还在；2 拿不到锁或参数非法
#   ka.sh start   [<gpu>...]   若未运行则启动并确认已起来（无参默认 GPU 0；带卡号逐卡并行启）：0 起来了（或本来就在跑）；1 20 秒内没见到进程；2 拿不到锁或参数非法
#   不认识的动作或非法卡号退出 2。失败的原因写进事件日志，同时写到标准错误（worker 的 ka_stop 带回原因，#102）。
#
# 配置（AGRI_ROOT、AGRI_KA_DIR、AGRI_KA_SCRIPT、AGRI_KA_PY）读 KA_ENV 指的 ka.env，没给时读脚本旁边的 ka.env。
# 识别（ka_procs_all，认保活与发信号同一个函数）：python 解释器跑 $AGRI_KA_DIR/$AGRI_KA_SCRIPT——命令行里写着完整路径，
# 或第一个脚本参数按进程工作目录还原、解开符号链接后是它（labmon #29）。不看进程名（comm）：PyTorch 会把进程名改成 pt_main_thread。
# 按卡归属（proc_gpu）：只对命中的保活进程读 $PROC/<pid>/environ（优先 LABMON_KA_GPU，回退 CUDA_VISIBLE_DEVICES）；未限单卡的归为 *。
# 不用 pkill -f：它会匹配到发起命令的 shell 自身。启动照旧是 cd 保活目录后 python 跑完整路径，命令行里带着脚本名
# （组里有人 pkill -f train_keep_alive.py 照样匹配得上，被这样停掉就是没了，下次按规则再开）。
# 锁与事件日志的位置按 AGRI_ROOT 定，与共享盘上原来那份 ka.sh 同一处：两份同时在用时彼此互斥、写同一份日志；
# 按卡 PID 记录写在容器本地 /tmp/agri-ka-<cksum>/gpu-<idx>.pid，不写共享盘。
# 所有停启写入 $AGRI_ROOT/keepalive/events.log（共享盘，重启后仍在），格式：时间 事件 详情。
set -uo pipefail
_ENV=${KA_ENV:-"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ka.env"}; [[ -f "$_ENV" ]] && source "$_ENV"
: "${AGRI_ROOT:?}" "${AGRI_KA_DIR:?}" "${AGRI_KA_SCRIPT:?}" "${AGRI_KA_PY:?}"
FULL="$AGRI_KA_DIR/$AGRI_KA_SCRIPT"
PROC=${KA_PROC:-/proc}
EV="$AGRI_ROOT/keepalive/events.log"; mkdir -p "$(dirname "$EV")"
CKSUM=$(printf '%s' "$AGRI_ROOT" | cksum | cut -d" " -f1)
LOCK="/tmp/agri-ka-${CKSUM}.lock"   # 按根目录区分，测试实例不与正式实例互锁
PID_DIR="/tmp/agri-ka-${CKSUM}"     # 容器本地按卡 PID 记录目录
log() { echo "$(date -Iseconds) $1 ${2:-}" >> "$EV"; }
fail() { log "$1" "$2"; echo "ka.sh: $1 $2" >&2; exit "$3"; }      # 失败：记日志、原因写到标准错误、按契约退出

usage() { sed -n '2,8p' "$0" >&2; exit 2; }

TARGET_GPUS=()
TARGET_CSV=""
parse_gpus() {  # 解析并校验物理卡索引参数（支持空格或逗号分隔），去重排序写入 TARGET_GPUS / TARGET_CSV
  local raw tok seen=""
  local -a parts=()
  TARGET_GPUS=()
  TARGET_CSV=""
  for raw in "$@"; do
    [[ -n "$raw" ]] || usage
    IFS=, read -ra parts <<< "$raw"
    for tok in "${parts[@]}"; do
      [[ "$tok" =~ ^[0-9]+$ ]] || { echo "ka.sh: 非法的 GPU 卡号：$tok" >&2; usage; }
      seen="${seen}${tok}"$'\n'
    done
  done
  while IFS= read -r tok; do
    [[ -n "$tok" ]] && TARGET_GPUS+=("$tok")
  done < <(printf '%s' "$seen" | sort -un)
  if [ "${#TARGET_GPUS[@]}" -gt 0 ]; then
    TARGET_CSV=$(IFS=,; printf '%s' "${TARGET_GPUS[*]}")
  fi
}

proc_gpu() {  # 读取保活进程绑定的 GPU 索引（优先 LABMON_KA_GPU，再看 CUDA_VISIBLE_DEVICES）；未限单卡或不可读返回 *
  local envf="$PROC/$1/environ" kv lg="" cv="" v=""
  if [ -r "$envf" ]; then
    while IFS= read -r -d '' kv || [ -n "$kv" ]; do
      case "$kv" in
        LABMON_KA_GPU=*) lg=${kv#LABMON_KA_GPU=} ;;
        CUDA_VISIBLE_DEVICES=*) cv=${kv#CUDA_VISIBLE_DEVICES=} ;;
      esac
    done < "$envf" 2>/dev/null || true
  fi
  v=${lg:-$cv}
  if [[ "$v" =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    printf '%s\n' "$v"
  else
    printf '*\n'
  fi
}

ka_procs_all() {   # 保活进程：每行“PID 进程组 卡号”。running / status / stop / start 都只认它列出的（#105）
  local real pid pgid exe rest a tok p skip gpu
  local -a argv
  real=$(realpath -m -- "$FULL" 2>/dev/null) || real=$FULL
  ps -eo pid=,pgid=,args= | while read -r pid pgid exe rest; do
    [[ "${exe##*/}" =~ ^python[0-9.]*$ ]] || continue
    if [[ " $rest " == *"$FULL"* ]]; then
      gpu=$(proc_gpu "$pid")
      echo "$pid $pgid $gpu"
      continue
    fi
    tok="" skip=""
    read -ra argv <<< "$rest"
    for a in "${argv[@]}"; do         # 第一个不以 - 开头的参数是脚本；-W、-X 跳过它的值；-m、-c 没有脚本
      if [ -n "$skip" ]; then skip=""; continue; fi
      case "$a" in -m|-c|-[!-]*c) break ;; -W|-X) skip=1 ;; -*) ;; *) tok=$a; break ;; esac
    done
    [ -n "$tok" ] || continue
    case "$tok" in
      /*) p=$tok ;;
      *) p="$(readlink "$PROC/$pid/cwd" 2>/dev/null)/$tok" || continue ;;
    esac
    if [ "$(realpath -m -- "$p" 2>/dev/null)" = "$real" ]; then
      gpu=$(proc_gpu "$pid")
      echo "$pid $pgid $gpu"
    fi
  done
}

filter_procs() {  # 从“PID PGID GPU”列表按目标卡 CSV 过滤；$1=目标卡 CSV（空为全部），$2=是否匹配未限卡的 *（1/0）
  local csv=$1 star=${2:-1}
  if [ -z "$csv" ]; then
    cat
    return
  fi
  awk -v csv=",$csv," -v star="$star" '
    NF >= 3 {
      if ($3 == "*") {
        if (star == 1 && index(csv, ",0,") > 0) print
        next
      }
      n = split($3, a, ",")
      for (i = 1; i <= n; i++) {
        if (index(csv, "," a[i] ",") > 0) { print; break }
      }
    }'
}

pgids_from() { awk 'NF >= 2 {print $2}' | sort -un; }

status_from() {   # “PID PGID GPU” → 每行“GPU PGID”（逗号多卡拆分，按卡号与进程组排序去重）
  awk 'NF >= 3 {
    if ($3 == "*") { print "*", $2; next }
    n = split($3, a, ",")
    for (i = 1; i <= n; i++) print a[i], $2
  }' | sort -u -k1,1 -k2,2n
}

birth() {      # 进程出生时钟：/proc/<pid>/stat 第 22 项（开机以来的时钟数），同 fleet_guard.sh 的 proc_birth
  local s
  { read -r s < "$PROC/$1/stat"; } 2>/dev/null || return 1
  set -- ${s##*) }
  printf '%s\n' "${20:-?}"
}

signal_ka() {   # 组内全是本次目标保活进程才整组发信号；否则只发给目标保活进程，不波及同组别的程序或其他卡保活
  local sig=$1 csv=${2:-} procs g p
  procs=$(ka_procs_all | filter_procs "$csv" 1)
  for g in $(printf '%s\n' "$procs" | awk 'NF {print $2}' | sort -un); do
    if ps -eo pid=,pgid= | awk -v g="$g" -v mine="$(printf '%s\n' "$procs" | awk -v g="$g" '$2 == g {print $1}' | tr '\n' ' ')" '
        BEGIN {n = split(mine, a, " "); for (i = 1; i <= n; i++) k[a[i]] = 1}
        $2 == g && !($1 in k) {bad = 1} END {exit bad}'; then
      kill "-$sig" -- "-$g" 2>/dev/null
    else
      for p in $(printf '%s\n' "$procs" | awk -v g="$g" '$2 == g {print $1}'); do kill "-$sig" "$p" 2>/dev/null; done
    fi
  done
}

write_pidfile() {  # 容器本地按卡记录 PGID 与出生时钟（原子写）
  local idx=$1 pgid=$2 born=$3 tmp="$PID_DIR/gpu-${1}.pid.$$"
  mkdir -p "$PID_DIR" 2>/dev/null || return 0
  printf '%s %s\n' "$pgid" "$born" > "$tmp" 2>/dev/null && mv -f "$tmp" "$PID_DIR/gpu-${idx}.pid" 2>/dev/null || rm -f "$tmp" 2>/dev/null
}

clean_pidfiles() {
  local idx
  if [ "$#" -eq 0 ]; then
    rm -f "$PID_DIR"/gpu-*.pid 2>/dev/null || true
  else
    for idx in "$@"; do
      rm -f "$PID_DIR/gpu-${idx}.pid" 2>/dev/null || true
    done
  fi
}

action=${1:-}
shift || true

case "$action" in
  running)
    if [ "$#" -gt 0 ]; then parse_gpus "$@"; fi
    g=$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from)
    [[ -n "$g" ]] && { echo "$g"; exit 0; } || exit 1 ;;

  status)
    if [ "$#" -gt 0 ]; then parse_gpus "$@"; fi
    st=$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | status_from)
    [[ -n "$st" ]] && { echo "$st"; exit 0; } || exit 1 ;;

  stop)
    explicit=0
    if [ "$#" -gt 0 ]; then explicit=1; parse_gpus "$@"; fi
    exec 9>"$LOCK"; flock -w "${KA_LOCK_S:-60}" 9 || fail STOP_FAILED "拿不到锁" 2
    g=$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from)
    if [[ -z "$g" ]]; then
      if [ "$explicit" -eq 1 ]; then clean_pidfiles "${TARGET_GPUS[@]}"; else clean_pidfiles; fi
      exit 0
    fi
    signal_ka TERM "$TARGET_CSV"
    for i in $(seq 30); do
      [[ -z "$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from)" ]] && break
      sleep 1
    done
    if [[ -n "$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from)" ]]; then
      signal_ka KILL "$TARGET_CSV"
      sleep 2
    fi
    left=$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from)
    if [[ -n "$left" ]]; then
      card_note=""
      [ "$explicit" -eq 1 ] && card_note="（卡 ${TARGET_CSV}）"
      fail STOP_FAILED "进程组 $(echo $left) 仍在${card_note}" 1
    fi
    if [ "$explicit" -eq 1 ]; then
      clean_pidfiles "${TARGET_GPUS[@]}"
      log STOPPED "进程组 $(echo $g)；卡 ${TARGET_CSV}；调用者 ${KA_CALLER:-?}"
    else
      clean_pidfiles
      log STOPPED "进程组 $(echo $g)；调用者 ${KA_CALLER:-?}"
    fi
    exit 0 ;;

  start)
    explicit=0
    if [ "$#" -gt 0 ]; then
      explicit=1
      parse_gpus "$@"
    else
      TARGET_GPUS=(0)
      TARGET_CSV="0"
    fi
    exec 9>"$LOCK"; flock -w "${KA_LOCK_S:-60}" 9 || fail RESTORE_FAILED "拿不到锁" 2
    cur=$(ka_procs_all)
    if [ "$explicit" -eq 0 ] && [[ -n "$(printf '%s\n' "$cur" | pgids_from)" ]]; then
      exit 0
    fi
    to_start=()
    for idx in "${TARGET_GPUS[@]}"; do
      star=0
      [ "$idx" = "0" ] && star=1
      if [[ -z "$(printf '%s\n' "$cur" | filter_procs "$idx" "$star" | pgids_from)" ]]; then
        to_start+=("$idx")
      fi
    done
    [ "${#to_start[@]}" -eq 0 ] && exit 0
    mkdir -p "$PID_DIR" 2>/dev/null || true
    for idx in "${to_start[@]}"; do
      ( exec 8>&- 9>&- </dev/null >/dev/null 2>&1
        cd "$AGRI_KA_DIR" || exit 1
        CUDA_VISIBLE_DEVICES="$idx" LABMON_KA_GPU="$idx" PYTHONDONTWRITEBYTECODE=1 exec setsid nohup "$AGRI_KA_PY" "$FULL" ) &
      # ↑ 子 shell 一开始就关闭锁描述符并以 exec 替换为保活进程：否则保活（或等待它的子 shell）会
      #   继承并永久持有 ka.sh 的锁（fd 9）与看门狗的单实例锁（fd 8），之后的 stop 拿不到锁
    done
    declare -A found_g=()
    for i in $(seq "${KA_START_S:-20}"); do
      cur=$(ka_procs_all)
      all_ok=1
      for idx in "${to_start[@]}"; do
        if [[ -z "${found_g[$idx]:-}" ]]; then
          g=$(printf '%s\n' "$cur" | filter_procs "$idx" 0 | pgids_from)
          if [[ -n "$g" ]]; then
            found_g[$idx]=$g
          else
            all_ok=0
          fi
        fi
      done
      [ "$all_ok" -eq 1 ] && break
      sleep 1
    done
    missing=()
    for idx in "${to_start[@]}"; do
      g=${found_g[$idx]:-}
      if [[ -n "$g" ]]; then
        b=$(birth "${g%%$'\n'*}" || echo ?)
        write_pidfile "$idx" "${g%%$'\n'*}" "$b"
        # 进程组后接组长的出生时钟（#102：归还时 fleet_guard.sh adopt 按它认这个保活是谁开的；worker 的 ka_caller 只取“进程组 N”与“调用者”）
        if [ "$explicit" -eq 1 ]; then
          log RESTORED "进程组 $(echo $g) 出生 $b；卡 ${idx}；调用者 ${KA_CALLER:-?}"
        else
          log RESTORED "进程组 $(echo $g) 出生 $b；调用者 ${KA_CALLER:-?}"
        fi
      else
        missing+=("$idx")
      fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      miss_note=""
      [ "$explicit" -eq 1 ] && miss_note="（卡 $(IFS=,; echo "${missing[*]}")）"
      fail RESTORE_FAILED "启动后 ${KA_START_S:-20} s 内未见进程${miss_note}；调用者 ${KA_CALLER:-?}" 1
    fi
    exit 0 ;;

  *) usage ;;
esac
