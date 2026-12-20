#!/usr/bin/env bash
# GPU 保活停启入口（#105/#889，支持逐卡管理，PID 放容器本地 /tmp，日志写 $AGRI_ROOT/keepalive/events.log）：
#   ka.sh running [<gpu>...]   有则逐行打印保活进程组号退出 0，无则 1
#   ka.sh status  [<gpu>...]   逐行打印“卡号 进程组号”（未限单卡记 *）退出 0，无则 1
#   ka.sh stop    [<gpu>...]   终止全部或指定卡保活并确认退出：0 停净，1 仍在，2 锁/参数错误
#   ka.sh start   [<gpu>...]   按卡拉起并确认起来（无参默认卡 0）：0 成功，1 超时，2 锁/参数/配置错误
#   非法动作或卡号退出 2，失败原因写日志与标准错误。
set -uo pipefail
_ENV=${KA_ENV:-"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ka.env"}; [[ -f "$_ENV" ]] && source "$_ENV"
: "${AGRI_ROOT:?}" "${AGRI_KA_DIR:?}" "${AGRI_KA_SCRIPT:?}" "${AGRI_KA_PY:?}"
FULL="$AGRI_KA_DIR/$AGRI_KA_SCRIPT"
PROC=${KA_PROC:-/proc}
EV="$AGRI_ROOT/keepalive/events.log"; mkdir -p "$(dirname "$EV")"
CKSUM=$(printf '%s' "$AGRI_ROOT" | cksum | cut -d" " -f1)
LOCK="/tmp/agri-ka-${CKSUM}.lock"
PID_DIR="/tmp/agri-ka-${CKSUM}"
log() { echo "$(date -Iseconds) $1 ${2:-}" >> "$EV"; }
fail() { log "$1" "$2"; echo "ka.sh: $1 $2" >&2; exit "$3"; }
usage() { sed -n '2,7p' "$0" >&2; exit 2; }

TARGET_GPUS=(); TARGET_CSV=""
parse_gpus() {
  local raw tok seen="" parts=()
  TARGET_GPUS=(); TARGET_CSV=""
  for raw in "$@"; do
    [[ -n "$raw" ]] || usage
    IFS=, read -ra parts <<< "$raw"
    for tok in "${parts[@]}"; do
      [[ "$tok" =~ ^[0-9]+$ ]] || { echo "ka.sh: 非法的 GPU 卡号：$tok" >&2; usage; }
      seen+="$tok"$'\n'
    done
  done
  while IFS= read -r tok; do [[ -n "$tok" ]] && TARGET_GPUS+=("$tok"); done < <(printf '%s' "$seen" | sort -un)
  [ "${#TARGET_GPUS[@]}" -gt 0 ] && TARGET_CSV=$(IFS=,; printf '%s' "${TARGET_GPUS[*]}")
}

proc_stat() {
  local s
  { read -r s < "$PROC/$1/stat"; } 2>/dev/null || return 1
  [[ "$s" == *") "* ]] || return 1
  set -- ${s##*) }
  case "${1:-}" in Z|X|x|"") return 1 ;; esac
  [[ "${2:-}" =~ ^[0-9]+$ && "${3:-}" =~ ^[0-9]+$ && "${20:-}" =~ ^[0-9]+$ ]] || return 1
  printf '%s %s %s %s\n' "$1" "$2" "$3" "${20}"
}

proc_gpu() {
  local info1 info2 st1 pp1 pg1 b1 st2 pp2 pg2 b2 envf="$PROC/$1/environ" kv lg="" cv="" v="" any=0
  info1=$(proc_stat "$1") || return 1
  read -r st1 pp1 pg1 b1 <<< "$info1"
  [ -n "${2:-}" ] && [ "$pg1" != "$2" ] && return 1
  [ -r "$envf" ] || return 1
  {
    while IFS= read -r -d '' kv || [ -n "$kv" ]; do
      [ -n "$kv" ] && any=1
      case "$kv" in LABMON_KA_GPU=*) lg=${kv#LABMON_KA_GPU=} ;; CUDA_VISIBLE_DEVICES=*) cv=${kv#CUDA_VISIBLE_DEVICES=} ;; esac
    done < "$envf"
  } 2>/dev/null || return 1
  [ "$any" -eq 1 ] || return 1
  info2=$(proc_stat "$1") || return 1
  read -r st2 pp2 pg2 b2 <<< "$info2"
  [ "$pg1" = "$pg2" ] && [ "$b1" = "$b2" ] || return 1
  v=${lg:-$cv}
  [[ "$v" =~ ^[0-9]+(,[0-9]+)*$ ]] && printf '%s\n' "$v" || printf '*\n'
}

ka_procs_all() {
  local real pid pgid exe rest a tok p cwd skip argv gpu info _st ppid pg_cur _b
  real=$(realpath -m -- "$FULL" 2>/dev/null) || real=$FULL
  ps -eo pid=,pgid=,args= | while read -r pid pgid exe rest; do
    [[ "${exe##*/}" =~ ^python[0-9.]*$ ]] || continue
    info=$(proc_stat "$pid") || continue
    read -r _st ppid pg_cur _b <<< "$info"
    [ "$pg_cur" = "$pgid" ] || continue
    if [[ " $rest " == *"$FULL"* ]]; then
      gpu=$(proc_gpu "$pid" "$pgid") || continue
      echo "$pid $pgid $gpu $ppid"
      continue
    fi
    tok="" skip=""; read -ra argv <<< "$rest"
    for a in "${argv[@]}"; do
      if [ -n "$skip" ]; then skip=""; continue; fi
      case "$a" in -m|-c|-[!-]*c) break ;; -W|-X) skip=1 ;; -*) ;; *) tok=$a; break ;; esac
    done
    [ -n "$tok" ] || continue
    case "$tok" in
      /*) p=$tok ;;
      *) cwd=$(readlink "$PROC/$pid/cwd" 2>/dev/null) || continue
         [ -n "$cwd" ] || continue
         p="$cwd/$tok" ;;
    esac
    if [ "$(realpath -m -- "$p" 2>/dev/null)" = "$real" ]; then
      gpu=$(proc_gpu "$pid" "$pgid") || continue
      echo "$pid $pgid $gpu $ppid"
    fi
  done | awk '
    NF>=4 {
      pid[NR]=$1; pg[NR]=$2; g[NR]=$3; pp[NR]=$4; n=NR
      p_pg[$1]=$2; p_pp[$1]=$4
      if ($3 != "*") {
        p_gpu[$1]=$3
        if ($1 == $2) leader_gpu[$2]=$3
      }
    }
    END {
      for (i=1; i<=n; i++) {
        gpu=g[i]
        if (gpu == "*") {
          cur=pp[i]; hop=0
          while (cur in p_pg && p_pg[cur] == pg[i] && hop < 16) {
            if (cur in p_gpu) { gpu=p_gpu[cur]; break }
            if (p_pp[cur] == cur) break
            cur=p_pp[cur]; hop++
          }
          if (gpu == "*" && pid[i] != pg[i] && (pg[i] in leader_gpu)) gpu=leader_gpu[pg[i]]
        }
        print pid[i], pg[i], gpu
      }
    }
  '
}

filter_procs() {
  local csv=$1 star=${2:-1}
  [ -n "$csv" ] || { cat; return; }
  awk -v csv=",$csv," -v star="$star" 'NF>=3{if($3=="*"){if(star==1&&index(csv,",0,")>0)print;next}n=split($3,a,",");for(i=1;i<=n;i++)if(index(csv,","a[i]",")>0){print;break}}'
}

pgids_from() { awk 'NF>=2{print $2}' | sort -un; }
cur_pgids() { ka_procs_all | filter_procs "$TARGET_CSV" 1 | pgids_from; }
status_from() { awk 'NF>=3{if($3=="*"){print "*",$2;next}n=split($3,a,",");for(i=1;i<=n;i++)print a[i],$2}' | sort -u -k1,1 -k2,2n; }

birth() {
  local info _st _pp _pg b
  info=$(proc_stat "$1") || return 1
  read -r _st _pp _pg b <<< "$info"
  printf '%s\n' "$b"
}

signal_ka() {
  local sig=$1 procs g p info _st _pp pg_cur _b
  procs=$(ka_procs_all | filter_procs "${2:-}" 1)
  for g in $(printf '%s\n' "$procs" | pgids_from); do
    if ps -eo pid=,pgid=,stat= | awk -v g="$g" -v mine="$(printf '%s\n' "$procs" | awk -v g="$g" '$2==g{print $1}' | tr '\n' ' ')" \
        'BEGIN{n=split(mine,a," ");for(i=1;i<=n;i++)k[a[i]]=1}$3~/^[ZXx]/{next}$2==g&&!($1 in k){bad=1}END{exit bad}'; then
      kill "-$sig" -- "-$g" 2>/dev/null
    else
      for p in $(printf '%s\n' "$procs" | awk -v g="$g" '$2==g{print $1}'); do
        info=$(proc_stat "$p") || continue
        read -r _st _pp pg_cur _b <<< "$info"
        [ "$pg_cur" = "$g" ] && kill "-$sig" "$p" 2>/dev/null
      done
    fi
  done
}

write_pidfile() {
  local tmp="$PID_DIR/gpu-${1}.pid.$$"
  mkdir -p "$PID_DIR" 2>/dev/null || return 0
  printf '%s %s\n' "$2" "$3" > "$tmp" 2>/dev/null && mv -f "$tmp" "$PID_DIR/gpu-${1}.pid" 2>/dev/null || rm -f "$tmp" 2>/dev/null
}

clean_pidfiles() {
  local idx
  if [ "$#" -eq 0 ]; then rm -f "$PID_DIR"/gpu-*.pid 2>/dev/null || true
  else for idx in "$@"; do rm -f "$PID_DIR/gpu-${idx}.pid" 2>/dev/null || true; done; fi
}

action=${1:-}; shift || true
case "$action" in
  running)
    [ "$#" -gt 0 ] && parse_gpus "$@"
    g=$(cur_pgids); [[ -n "$g" ]] && { echo "$g"; exit 0; } || exit 1 ;;

  status)
    [ "$#" -gt 0 ] && parse_gpus "$@"
    st=$(ka_procs_all | filter_procs "$TARGET_CSV" 1 | status_from)
    [[ -n "$st" ]] && { echo "$st"; exit 0; } || exit 1 ;;

  stop)
    explicit=0; [ "$#" -gt 0 ] && { explicit=1; parse_gpus "$@"; }
    exec 9>"$LOCK"; flock -w "${KA_LOCK_S:-60}" 9 || fail STOP_FAILED "拿不到锁" 2
    g=$(cur_pgids)
    if [[ -z "$g" ]]; then
      [ "$explicit" -eq 1 ] && clean_pidfiles "${TARGET_GPUS[@]}" || clean_pidfiles
      exit 0
    fi
    signal_ka TERM "$TARGET_CSV"
    for i in $(seq 30); do [[ -z "$(cur_pgids)" ]] && break; sleep 1; done
    if [[ -n "$(cur_pgids)" ]]; then signal_ka KILL "$TARGET_CSV"; sleep 2; fi
    left=$(cur_pgids)
    if [[ -n "$left" ]]; then
      card_note=""; [ "$explicit" -eq 1 ] && card_note="（卡 ${TARGET_CSV}）"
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
    if [ "$#" -gt 0 ]; then explicit=1; parse_gpus "$@"; else TARGET_GPUS=(0); TARGET_CSV="0"; fi
    exec 9>"$LOCK"; flock -w "${KA_LOCK_S:-60}" 9 || fail RESTORE_FAILED "拿不到锁" 2
    cur=$(ka_procs_all)
    [ "$explicit" -eq 0 ] && [[ -n "$(printf '%s\n' "$cur" | pgids_from)" ]] && exit 0
    to_start=()
    for idx in "${TARGET_GPUS[@]}"; do
      star=0; [ "$idx" = "0" ] && star=1
      [[ -z "$(printf '%s\n' "$cur" | filter_procs "$idx" "$star" | pgids_from)" ]] && to_start+=("$idx")
    done
    [ "${#to_start[@]}" -eq 0 ] && exit 0
    [ -d "$AGRI_KA_DIR" ] || fail RESTORE_FAILED "保活目录不存在：${AGRI_KA_DIR}；调用者 ${KA_CALLER:-?}" 2
    [ -f "$FULL" ] || fail RESTORE_FAILED "保活脚本不存在：${FULL}；调用者 ${KA_CALLER:-?}" 2
    ( cd "$AGRI_KA_DIR" && case "$AGRI_KA_PY" in
        */*) [ -f "$AGRI_KA_PY" ] && [ -x "$AGRI_KA_PY" ] ;;
        *) command -v "$AGRI_KA_PY" >/dev/null 2>&1 ;;
      esac
    ) || fail RESTORE_FAILED "保活解释器不可执行：${AGRI_KA_PY}；调用者 ${KA_CALLER:-?}" 2
    mkdir -p "$PID_DIR" 2>/dev/null || true
    for idx in "${to_start[@]}"; do
      ( exec 8>&- 9>&- </dev/null >/dev/null 2>&1
        cd "$AGRI_KA_DIR" || exit 1
        CUDA_VISIBLE_DEVICES="$idx" LABMON_KA_GPU="$idx" PYTHONDONTWRITEBYTECODE=1 exec setsid nohup "$AGRI_KA_PY" "$FULL" ) &
    done
    declare -A found_g=()
    for i in $(seq "${KA_START_S:-20}"); do
      cur=$(ka_procs_all); all_ok=1
      for idx in "${to_start[@]}"; do
        if [[ -z "${found_g[$idx]:-}" ]]; then
          g=$(printf '%s\n' "$cur" | filter_procs "$idx" 0 | pgids_from)
          if [[ -n "$g" ]]; then found_g[$idx]=$g; else all_ok=0; fi
        fi
      done
      [ "$all_ok" -eq 1 ] && break; sleep 1
    done
    missing=()
    for idx in "${to_start[@]}"; do
      g=${found_g[$idx]:-}
      if [[ -n "$g" ]]; then
        b=$(birth "${g%%$'\n'*}" || echo ?)
        write_pidfile "$idx" "${g%%$'\n'*}" "$b"
        [ "$explicit" -eq 1 ] && log RESTORED "进程组 $(echo $g) 出生 $b；卡 ${idx}；调用者 ${KA_CALLER:-?}" || log RESTORED "进程组 $(echo $g) 出生 $b；调用者 ${KA_CALLER:-?}"
      else
        missing+=("$idx")
      fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      miss_note=""; [ "$explicit" -eq 1 ] && miss_note="（卡 $(IFS=,; echo "${missing[*]}")）"
      fail RESTORE_FAILED "启动后 ${KA_START_S:-20} s 内未见进程${miss_note}；调用者 ${KA_CALLER:-?}" 1
    fi
    exit 0 ;;

  *) usage ;;
esac
