# labmon 组内服务器的开保活与让路：经 ssh 标准输入送到服务器上跑（bash -s -- 动作 …），只碰保活，别的进程一概不动。
#
#   start <ka 命令> <盯几秒> <谁开的（一个词）> [<卡号逗号列表，可选>]
#       确认保活进程组已占 GPU 才报 ok。单卡机走整机单组流程；多卡机支持逐卡检查并按闲卡集合启停（闲哪张保哪张，#889）：
#       已有保活的卡不重开、有其他 GPU 进程的卡不动、仅为空闲目标卡执行 <ka 命令> start <卡号…>；
#       登记进 /tmp/labmon-guard.state：
#         单卡：start 登记时刻 进程组 盯到几点 谁开的 进程出生时钟
#         多卡：start 登记时刻 进程组逗号串 盯到几点 谁开的 出生时钟逗号串 卡号:进程组:出生时钟,…
#       再在后台盯这么久：每 20 秒看一次 GPU，某张卡出现不属于本组保活的进程就只停该卡让出（单卡停整机），其余闲卡继续保活；保活全退也退出。
#       按进程组认自己：保活本身在 GPU 上占几个进程都不算别人。
#   repair <ka 命令> <盯几秒> <谁开的> <容器出生时钟> <登记时刻或 manual> <进程组> <进程出生时钟> <卡数>
#       在同一次锁定内核对状态、全部 GPU 均未活动且没有别的 GPU 进程，再重开本工具登记的保活，或停掉配置脚本能确认的用户保活并开启看板保活。
#       停下了、新的却没开成回 gap（GPU 上此刻没有保活，看板下次探测直接再开）；没停成仍是 fail。
#   stop <ka 命令> <为什么> [<卡号逗号列表，可选>]
#       只停 labmon 开的那一个（或指定卡上的）保活（进程组对得上才停）；别人开的、已经不在的、未指定卡的不动。
#   adopt <ka 命令> <盯几秒> <谁开的> <ka.env> <调用者> <借来时刻> <归还时刻> [<进程组> <出生时钟> | multi <卡号:进程组:出生时钟,…>]
#       归还借来的服务器时（borrow.finish）与还掉以后补登记（保活守护的 adopt，#102/#889）：此刻卡上的保活是借用期间 labmon 的 worker 开的，
#       就不动进程、登记成看板的保活（同 start 的登记与盯着让路）。单卡核对唯一进程组，多卡逐卡核对各进程组出生时钟、启动时段与日志/mine 映射。
#       ok adopt 进程组…：登记了；ok registered 进程组…：本来就是看板登记的；no …：没有保活、不是借用期间起来的（对方的）；
#       unsure …：借用期间起来的，却认不出是 worker 开的（不登记）；busy …：GPU 上有别的进程或查不到；fail …：ka.sh 出错。
#   kacheck <ka 命令> <GPU 进程…>
#       只读（不拿锁、不写文件，借用前 borrow.begin 用）：逐个看这些认作保活的 GPU 进程（容器 PID）所在的进程组在不在 ka.sh running 列出的里面。
#       ok：都在（已经没了的不算）；noka PID…：不在的（ka.sh 停不了它们）；fail …：ka.sh 本身出错（退出码；原因在标准错误）。
#
# ka 命令是主机清单 [fleet] 的 keepalive_cmd（ka.sh：容器内加锁，不会起两个；python 跑它的保活脚本才算，命令行写完整路径，
# 或相对路径按进程工作目录还原后是它，#29）。
# 最后一行是结果：ok … / busy … / fail … / unmanaged … / gap … / no … / unsure …；探针（fleet_probe.sh）读 /tmp/labmon-guard.state 看保活是不是 labmon 开的。
# 进程身份只比出生时钟（/proc/<pid>/stat 第 22 项，开机以来的时钟数，proc_birth），不换算成墙上时钟。
ST=${GUARD_STATE:-/tmp/labmon-guard.state}
PROC=${GUARD_PROC:-/proc}

gpu_procs() {   # 输出本组与其他 GPU 进程数；对不回容器 PID 的进程也算其他（$1 可为单个 PGID 或逗号分隔多个 PGID）
  local g=$1 raw pid d l h s n=0 own=0
  local mapped=()
  raw=$(timeout -k 1 5 nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null) || return 1
  # 查询成功但返回未知格式时也不当作空闲。
  raw=$(printf '%s\n' "$raw" | awk 'NF && $0 !~ /^[[:space:]]*[1-9][0-9]*[[:space:]]*$/ {
      if ($0 !~ /^[[:space:]]*No running processes found[[:space:]]*$/) bad=1; next
    } NF {print $1} END {exit bad}') || return 1
  raw=$(printf '%s\n' "$raw" | sort -u)
  if [ -n "$g" ] && [ -n "$raw" ]; then
    for d in "$PROC"/[0-9]*; do
      { read -r l < "$d/sched"; } 2>/dev/null || continue
      h=${l##*(}; h=${h%%,*}
      [[ "$h" =~ ^[1-9][0-9]*$ ]] && mapped[$h]=$d
    done
  fi
  for pid in $raw; do
    # 优先用 sched 的宿主 PID 映射；找不到才按容器 PID 查，同 fleet.analyze。
    d=${mapped[$pid]:-"$PROC/$pid"}
    s=$(cat "$d/stat" 2>/dev/null); s=${s##*) }; set -- $s    # 去掉进程名后：状态、父进程、进程组
    if [ -n "$g" ] && [ -n "${3:-}" ] && [[ ",$g," == *",${3},"* ]]; then own=$((own + 1)); else n=$((n + 1)); fi
  done
  printf '%s %s\n' "$own" "$n"
}

gpu_cards() {   # 多卡机返回每张卡的 "<index> <uuid>"；单卡或非标准假桩（UUID 为纯数字或 <2 卡）返回 1，沿用单卡路径
  local raw lines
  raw=$(timeout -k 1 5 nvidia-smi --query-gpu=index,uuid --format=csv,noheader 2>/dev/null) || return 1
  lines=$(printf '%s\n' "$raw" | awk -F, '
    NF {
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2)
      if (NF != 2 || $1 !~ /^[0-9]+$/ || $2 == "" || $2 ~ /^[0-9]+$/) { bad=1; next }
      print $1, $2
      n++
    }
    END { exit (bad || n < 2) }') || return 1
  printf '%s\n' "$lines"
}

gpu_procs_card() {   # $1 本组 PGID（逗号分隔，可空） $2 目标卡 UUID -> "<own> <other>"
  local g=$1 uu=$2 raw pid d l h s n=0 own=0
  local mapped=()
  raw=$(timeout -k 1 5 nvidia-smi --query-compute-apps=pid,gpu_uuid --format=csv,noheader 2>/dev/null) || return 1
  raw=$(printf '%s\n' "$raw" | awk -F, -v u="$uu" '
    NF {
      if ($0 ~ /^[[:space:]]*No running processes found[[:space:]]*$/) next
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", $2)
      if (NF != 2 || $1 !~ /^[1-9][0-9]*$/ || $2 == "") { bad=1; next }
      if ($2 == u) print $1
    }
    END { exit bad }') || return 1
  raw=$(printf '%s\n' "$raw" | sort -u)
  if [ -n "$g" ] && [ -n "$raw" ]; then
    for d in "$PROC"/[0-9]*; do
      { read -r l < "$d/sched"; } 2>/dev/null || continue
      h=${l##*(}; h=${h%%,*}
      [[ "$h" =~ ^[1-9][0-9]*$ ]] && mapped[$h]=$d
    done
  fi
  for pid in $raw; do
    d=${mapped[$pid]:-"$PROC/$pid"}
    s=$(cat "$d/stat" 2>/dev/null); s=${s##*) }; set -- $s
    if [ -n "$g" ] && [ -n "${3:-}" ] && [[ ",$g," == *",${3},"* ]]; then own=$((own + 1)); else n=$((n + 1)); fi
  done
  printf '%s %s\n' "$own" "$n"
}

status_map() {   # ka.sh status：返回 0 打出 "<gpu|*> <pgid>"；1 无保活；2 旧版不支持 status
  local out rc
  out=$(bash -c "$1 status" 9>&- 2>/dev/null); rc=$?
  if [ "$rc" = 1 ] && [ -z "${out//[[:space:]]/}" ]; then return 1; fi
  if [ "$rc" = 0 ] && [ -n "${out//[[:space:]]/}" ]; then
    printf '%s\n' "$out" | awk 'NF && ($1 ~ /^[0-9]+$/ || $1 == "*") && $2 ~ /^[1-9][0-9]*$/ {print $1, $2; ok=1; next} NF {bad=1} END {exit (bad || !ok)}' && return 0
  fi
  return 2
}

guard_owner() {  # $1 ka 命令 $2 进程组 $3 登记时刻（可选）
  local state k t g rest
  state=$(cat "$ST" 2>/dev/null) || return 1
  [[ "$state" != *$'\n'* ]] || return 1
  read -r k t g rest <<< "$state"
  [ "$k" = start ] && [ "$g" = "$2" ] && { [ -z "${3:-}" ] || [ "$t" = "$3" ]; } &&
    kill -0 "$g" 2>/dev/null && [ "$(running_groups "$1")" = "$g" ]
}

guard_multi_read() {  # 读取多卡登记（第 1 行含第 7 列 gmap 且未出现整机 stop/yield 行）；成功设全局变量 _GM_T _GM_PG _GM_UNTIL _GM_BY _GM_BORN _GM_MAP
  local first
  [ -r "$ST" ] || return 1
  grep -Eq '^(stop|yield) ' "$ST" && return 1
  IFS= read -r first < "$ST" || return 1
  read -r _GM_K _GM_T _GM_PG _GM_UNTIL _GM_BY _GM_BORN _GM_MAP _ <<< "$first"
  [ "$_GM_K" = start ] && [[ "$_GM_T" =~ ^[0-9]+$ ]] && [ -n "$_GM_MAP" ]
}

guard_multi_rewrite() {  # $1 登记时刻 $2 until $3 by $4 新 gmap $5 附加日志行（可空）
  local t=$1 until=$2 by=$3 gmap=$4 extra=${5:-} item gi pg br pgs="" brs=""
  local old_extra=""
  if [ -r "$ST" ]; then
    old_extra=$(tail -n +2 "$ST" | grep -E '^(yield_card|stop_card) ' || true)
  fi
  IFS=, read -ra _items <<< "$gmap"
  for item in "${_items[@]}"; do
    IFS=: read -r gi pg br <<< "$item"
    [ -n "$gi" ] && [ -n "$pg" ] || continue
    pgs="${pgs:+$pgs,}$pg"
    brs="${brs:+$brs,}${br:--}"
  done
  {
    echo "start $t $pgs $until $by $brs $gmap"
    [ -n "$old_extra" ] && printf '%s\n' "$old_extra"
    [ -n "$extra" ] && printf '%s\n' "$extra"
  } > "$ST"
}

guard_card_owned() {  # $1 status_map 输出 $2 卡号 $3 登记 PGID $4 登记出生时钟（可为 -）：核实该卡全部匹配脚本的保活进程都属于此唯一登记组（对齐单组 guard_owner，#889）
  local sm=$1 gi=$2 pg=$3 br=${4:-} has_star=0 match_n=0 other_n=0 idx p
  kill -0 "$pg" 2>/dev/null || return 1
  if [[ "$br" =~ ^[0-9]+$ ]]; then
    [ "$(proc_birth "$pg" 2>/dev/null)" = "$br" ] || return 1
  fi
  while read -r idx p; do
    [ -n "$idx" ] && [ -n "$p" ] || continue
    if [ "$idx" = "*" ]; then
      has_star=1
    elif [ "$idx" = "$gi" ]; then
      if [ "$p" = "$pg" ]; then match_n=$((match_n + 1)); else other_n=$((other_n + 1)); fi
    fi
  done <<< "$sm"
  [ "$match_n" -gt 0 ] && [ "$other_n" -eq 0 ] || return 1
  # ka.sh stop 0 会同时停止未限卡的 * 进程，因此卡 0 存在任意 * 进程组时一律保持只读不误杀
  if [ "$gi" = "0" ] && [ "$has_star" -ne 0 ]; then return 1; fi
  return 0
}

watch_yield() {  # $1 进程组 $2 ka 命令 $3 登记时刻
  local gpu
  flock -w 15 9 || return
  guard_owner "$2" "$1" "$3" || return
  gpu=$(gpu_procs "$1") || return
  if [ "${gpu#* }" -gt 0 ]; then
    bash -c "$2 stop" 9>&- >/dev/null 2>&1 && echo "yield $(date +%s)" >> "$ST"
  fi
}

watch() {   # $1 盯到几点（epoch）$2 保活进程组 $3 ka 命令 $4 登记时刻
  local gpu
  while [ "$(date +%s)" -lt "$1" ]; do
    sleep "${GUARD_POLL:-20}"
    [ "$(date +%s)" -lt "$1" ] || exit 0
    kill -0 "$2" 2>/dev/null || exit 0
    gpu=$(gpu_procs "$2") || continue    # 查 GPU 失败时没有证据说有别的进程
    if [ "${gpu#* }" -gt 0 ]; then
      watch_yield "$2" "$3" "$4" 9>>"$ST.lock"
      exit 0
    fi
  done
}

watch_yield_multi() {  # $1 ka 命令 $2 登记时刻 $3 卡映射(idx=uuid 空格分隔)
  local ka=$1 reg_t=$2 cards_kv=$3
  local -A cu=()
  local pair item gi pg br gpu all_pgs="" sm rc
  local hit=() keep=()
  flock -w 15 9 || return 1
  guard_multi_read || return 1
  [ "$_GM_T" = "$reg_t" ] || return 1
  # 让路前核实该卡全部匹配脚本的保活进程都属于已登记进程组：无法确认或混有用户自启保活时保持只读不误杀（#889）
  sm=$(status_map "$ka"); rc=$?
  [ "$rc" = 0 ] || return 0
  for pair in $cards_kv; do cu[${pair%%=*}]=${pair#*=}; done
  all_pgs=$_GM_PG
  IFS=, read -ra _items <<< "$_GM_MAP"
  for item in "${_items[@]}"; do
    IFS=: read -r gi pg br <<< "$item"
    [ -n "$gi" ] && [ -n "$pg" ] || continue
    kill -0 "$pg" 2>/dev/null || continue
    [ -n "${cu[$gi]:-}" ] || { keep+=("$item"); continue; }
    gpu=$(gpu_procs_card "$all_pgs" "${cu[$gi]}") || { keep+=("$item"); continue; }
    if [ "${gpu#* }" -gt 0 ] && guard_card_owned "$sm" "$gi" "$pg" "$br"; then
      hit+=("$gi")
    else
      keep+=("$item")
    fi
  done
  [ "${#hit[@]}" -gt 0 ] || return 0
  if bash -c "$ka stop ${hit[*]}" 9>&- >/dev/null 2>&1; then
    local now_s; now_s=$(date +%s)
    if [ "${#keep[@]}" -eq 0 ]; then
      echo "yield $now_s" >> "$ST"
      return 2
    else
      local new_map hit_csv
      new_map=$(IFS=,; printf '%s' "${keep[*]}")
      hit_csv=$(IFS=,; printf '%s' "${hit[*]}")
      guard_multi_rewrite "$_GM_T" "$_GM_UNTIL" "$_GM_BY" "$new_map" "yield_card $now_s $hit_csv"
    fi
  fi
  return 0
}

watch_multi() {  # $1 盯到几点 $2 ka 命令 $3 登记时刻 $4 卡映射(idx=uuid 空格分隔)
  local until=$1 ka=$2 reg_t=$3 cards_kv=$4
  local -A cu=()
  local pair item gi pg br gpu alive_n need rc
  for pair in $cards_kv; do cu[${pair%%=*}]=${pair#*=}; done
  while [ "$(date +%s)" -lt "$until" ]; do
    sleep "${GUARD_POLL:-20}"
    [ "$(date +%s)" -lt "$until" ] || exit 0
    guard_multi_read || exit 0
    [ "$_GM_T" = "$reg_t" ] || exit 0
    alive_n=0; need=0
    IFS=, read -ra _items <<< "$_GM_MAP"
    for item in "${_items[@]}"; do
      IFS=: read -r gi pg br <<< "$item"
      [ -n "$gi" ] && [ -n "$pg" ] || continue
      kill -0 "$pg" 2>/dev/null || continue
      alive_n=$((alive_n + 1))
      [ -n "${cu[$gi]:-}" ] || continue
      gpu=$(gpu_procs_card "$_GM_PG" "${cu[$gi]}") || continue
      if [ "${gpu#* }" -gt 0 ]; then need=1; break; fi
    done
    [ "$alive_n" -gt 0 ] || exit 0
    if [ "$need" -eq 1 ]; then
      watch_yield_multi "$ka" "$reg_t" "$cards_kv" 9>>"$ST.lock"; rc=$?
      [ "$rc" -eq 0 ] || exit 0
    fi
  done
}

running_groups() {   # ka.sh running 的读法（与 worker 的 Worker.ka_groups 同一口径：退出码 0 是保活在跑，非 0 是没在跑），打出列出的进程组。
  # 返回 0 有；1 没有在跑的（ka.sh running 退出 1）；201 在跑却没列出进程组（认不了归属，不当作没在跑）；
  # 200 另有认不出的行（strict）；其余是 ka.sh 自己的退出码（同样不是在跑的证据，kacheck 报成出错）。
  # ka.sh 的标准错误照传，认不出的那一行也写到标准错误（kacheck 带回原因，同一次调用，#29）
  local ids rc
  ids=$(bash -c "$1 running" 9>&-); rc=$?
  [ "$rc" = 0 ] || { [ "$rc" = 1 ] && return 1; return "$rc"; }
  if [ "${2:-}" = strict ]; then
    printf '%s\n' "$ids" | LC_ALL=C awk '
      BEGIN { for (i = 128; i < 256; i++) ord[sprintf("%c", i)] = i }
      function trunc(s, m,    p, c, b, n) {
        if (length(s) <= m) return s
        s = substr(s, 1, m); p = m; b = 0
        while (p > 0) { c = substr(s, p, 1); b = (c in ord) ? ord[c] : 0; if (b < 128 || b >= 192) break; p-- }
        if (p > 0) { n = (b >= 240 && b <= 244 ? 4 : b >= 224 && b < 240 ? 3 : b >= 194 && b < 224 ? 2 : 0); if (n > 0 && m - p + 1 < n) s = substr(s, 1, p - 1) }
        return s
      }
      NF && $0 !~ /^[1-9][0-9]*$/ {if (!bad) print "认不出的一行：" trunc($0, 200) > "/dev/stderr"; bad=1}
      /^[1-9][0-9]*$/ {print; seen=1} END {exit (bad ? 2 : seen ? 0 : 3)}' || return $(( $? == 2 ? 200 : 201 ))
  else
    printf '%s\n' "$ids" | grep -E '^[1-9][0-9]*$' || return 201
  fi
}

register() {   # ka 命令、盯几秒、谁开的、进程组、出生时钟：写登记（看板开的保活），再在后台盯着让路（start 与 adopt 共用）
  local now
  now=$(date +%s)
  echo "start $now $4 $(( now + $2 )) ${3//[[:space:]]/_} $5" > "$ST"
  if [ "$2" -gt 0 ]; then       # 后台盯着：不继承本会话的输入输出，ssh 才能马上返回
    ST="$ST" PROC="$PROC" setsid bash -c "$(declare -f gpu_procs running_groups guard_owner watch_yield watch); watch \"\$@\"" _ \
      "$(( now + $2 ))" "$4" "$1" "$now" </dev/null >/dev/null 2>&1 9>&- &
  fi
}

register_multi() {   # ka 命令、盯几秒、谁开的、pgids_csv、borns_csv、gmap、cards_kv
  local now by
  now=$(date +%s)
  by=${3//[[:space:]]/_}
  echo "start $now $4 $(( now + $2 )) $by $5 $6" > "$ST"
  if [ "$2" -gt 0 ]; then
    ST="$ST" PROC="$PROC" setsid bash -c "$(declare -f gpu_procs_card status_map proc_birth guard_card_owned guard_multi_read guard_multi_rewrite watch_yield_multi watch_multi); watch_multi \"\$@\"" _ \
      "$(( now + $2 ))" "$1" "$now" "$7" </dev/null >/dev/null 2>&1 9>&- &
  fi
}

start_multi() {   # $1 ka 命令 $2 watch_s $3 by $4 可选 gpus_csv $5 cards 输出
  local ka=$1 watch_s=$2 by=$3 req_csv=${4:-} cards_txt=$5
  local -A cu=() cur_pgs=() reg_item=()
  local all_idx=() targets=() already=() busy_n=0 to_start=()
  local idx uu pg br sm rc all_pgs="" gpu cards_kv=""
  while read -r idx uu; do
    [ -n "$idx" ] && [ -n "$uu" ] || continue
    cu[$idx]=$uu
    all_idx+=("$idx")
    cards_kv="${cards_kv:+$cards_kv }$idx=$uu"
  done <<< "$cards_txt"
  if [ -n "$req_csv" ]; then
    IFS=, read -ra _req <<< "$req_csv"
    for idx in "${_req[@]}"; do
      [[ "$idx" =~ ^[0-9]+$ ]] && [ -n "${cu[$idx]:-}" ] && targets+=("$idx")
    done
    [ "${#targets[@]}" -gt 0 ] || { echo "fail 目标卡号无效"; return; }
  else
    targets=("${all_idx[@]}")
  fi
  sm=$(status_map "$ka"); rc=$?
  [ "$rc" != 2 ] || return 2           # 旧版 ka.sh 不支持 status：调用方回退单卡 start
  if [ "$rc" = 0 ]; then
    while read -r idx pg; do
      [ -n "$idx" ] && [ -n "$pg" ] || continue
      if [ "$idx" = "*" ]; then return 2; fi
      cur_pgs[$idx]="${cur_pgs[$idx]:+${cur_pgs[$idx]},}$pg"
      all_pgs="${all_pgs:+$all_pgs,}$pg"
    done <<< "$sm"
  fi
  for idx in "${targets[@]}"; do
    gpu=$(gpu_procs_card "$all_pgs" "${cu[$idx]}") || { echo "fail 查不到 GPU 进程"; return; }
    if [ "${gpu#* }" -gt 0 ]; then
      busy_n=$((busy_n + 1))
    elif [ -n "${cur_pgs[$idx]:-}" ]; then
      if [ "${gpu% *}" -gt 0 ]; then
        already+=("${cur_pgs[$idx]}")
      else
        echo "fail 保活进程已存在，尚未看到它占用 GPU"
        return
      fi
    else
      to_start+=("$idx")
    fi
  done
  # 无 worker 托管的多卡组内机：未显式指定经长时观测确认的目标闲卡列表时，检测到任意业务进程即拒盲保（防模型并行加载期误向其余卡起保活，#889）
  if [ -z "$req_csv" ] && [ "$busy_n" -gt 0 ]; then
    echo "busy $busy_n"
    return
  fi
  if [ "${#to_start[@]}" -eq 0 ]; then
    if [ "${#already[@]}" -gt 0 ]; then
      local a_csv; a_csv=$(IFS=,; printf '%s' "${already[*]}")
      echo "ok already $a_csv"
      return
    fi
    echo "busy $busy_n"
    return
  fi
  local start_rc=0
  bash -c "$ka start ${to_start[*]}" 9>&- >/dev/null 2>&1 || start_rc=$?
  # 即使部分卡启动失败返回非零，仍查询并登记本次已成功启动的卡并拉起让路看门狗，绝不留未登记孤儿保活（#889）
  sm=$(status_map "$ka"); rc=$?
  [ "$rc" = 0 ] || { echo "fail 保活没起来"; return; }
  local -A after_pgs=() after_cnt=()
  all_pgs=""
  while read -r idx pg; do
    [ -n "$idx" ] && [ -n "$pg" ] || continue
    if [ "$idx" = "*" ]; then continue; fi
    if [[ ",${after_pgs[$idx]:-}," != *",$pg,"* ]]; then
      after_pgs[$idx]="${after_pgs[$idx]:+${after_pgs[$idx]},}$pg"
      after_cnt[$idx]=$(( ${after_cnt[$idx]:-0} + 1 ))
    fi
    all_pgs="${all_pgs:+$all_pgs,}$pg"
  done <<< "$sm"
  # 合并原已登记仍在跑的其他卡（不丢已登记卡），加上本次新启动的卡；单卡旧登记平滑升级同样保留
  if guard_multi_read; then
    local item gi
    IFS=, read -ra _old <<< "$_GM_MAP"
    for item in "${_old[@]}"; do
      IFS=: read -r gi pg br <<< "$item"
      [ -n "$gi" ] && [ -n "$pg" ] && [[ ",${after_pgs[$gi]:-}," == *",$pg,"* ]] && kill -0 "$pg" 2>/dev/null && reg_item[$gi]="$gi:$pg:$br"
    done
  elif [ -r "$ST" ] && ! grep -Eq '^(stop|yield) ' "$ST"; then
    local sk st_t spg suntil sby sbr sextra
    IFS= read -r sk st_t spg suntil sby sbr sextra < "$ST" 2>/dev/null || true
    if [ "$sk" = start ] && [[ "$spg" =~ ^[1-9][0-9]*$ ]] && [ -z "${sextra:-}" ] && kill -0 "$spg" 2>/dev/null; then
      for idx in "${all_idx[@]}"; do
        if [ "${after_pgs[$idx]:-}" = "$spg" ]; then
          reg_item[$idx]="$idx:$spg:${sbr:--}"
          break
        fi
      done
    fi
  fi
  local started_ok=() started_pgs=() failed_cards=() ambig_cards=()
  for idx in "${to_start[@]}"; do
    local cnt=${after_cnt[$idx]:-0}
    if [ "$cnt" -eq 1 ]; then
      pg=${after_pgs[$idx]}
      br=$(proc_birth "$pg") || br=-
      reg_item[$idx]="$idx:$pg:$br"
      started_ok+=("$idx")
      started_pgs+=("$pg")
    elif [ "$cnt" -gt 1 ]; then
      ambig_cards+=("$idx")
    else
      failed_cards+=("$idx")
    fi
  done
  if [ "${#started_ok[@]}" -gt 0 ]; then
    local pgs="" brs="" gmap=""
    for idx in "${all_idx[@]}"; do
      [ -n "${reg_item[$idx]:-}" ] || continue
      IFS=: read -r _ pg br <<< "${reg_item[$idx]}"
      pgs="${pgs:+$pgs,}$pg"
      brs="${brs:+$brs,}$br"
      gmap="${gmap:+$gmap,}${reg_item[$idx]}"
    done
    register_multi "$ka" "$watch_s" "$by" "$pgs" "$brs" "$gmap" "$cards_kv"
  fi
  if [ "${#ambig_cards[@]}" -gt 0 ]; then
    local m_csv; m_csv=$(IFS=,; printf '%s' "${ambig_cards[*]}")
    echo "fail 卡 $m_csv 开保活后找到多个进程组，无法确认归属"
    return
  fi
  if [ "$start_rc" -ne 0 ] || [ "${#failed_cards[@]}" -gt 0 ]; then
    if [ "${#started_ok[@]}" -gt 0 ] && [ "${#failed_cards[@]}" -gt 0 ]; then
      local f_csv; f_csv=$(IFS=,; printf '%s' "${failed_cards[*]}")
      echo "fail 卡 $f_csv 保活没起来（其余已启动卡已登记守护）"
    elif [ "${#started_ok[@]}" -gt 0 ]; then
      echo "fail 部分卡保活没起来（已启动卡已登记守护）"
    else
      echo "fail 保活没起来"
    fi
    return
  fi
  local now until ok_all
  now=$(date +%s)
  until=$(( now + ${GUARD_READY_S:-10} ))
  while :; do
    ok_all=1
    for idx in "${to_start[@]}"; do
      gpu=$(gpu_procs_card "$all_pgs" "${cu[$idx]}") || { echo "fail 查不到 GPU 进程"; return; }
      if [ "${gpu% *}" -le 0 ]; then ok_all=0; break; fi
    done
    if [ "$ok_all" -eq 1 ]; then
      local s_csv; s_csv=$(IFS=,; printf '%s' "${started_pgs[*]}")
      echo "ok start $s_csv"
      return
    fi
    [ "$(date +%s)" -lt "$until" ] || break
    sleep 1
  done
  echo "fail 保活进程已启动，尚未看到它占用 GPU"
}

start() {
  local cards_txt rc
  if cards_txt=$(gpu_cards); then
    start_multi "$1" "$2" "$3" "${4:-}" "$cards_txt"; rc=$?
    [ "$rc" != 2 ] && return
  fi
  local groups gpu g now until born start_rc=0
  groups=$(running_groups "$1"); rc=$?
  if [ "$rc" = 201 ]; then echo "fail 保活在跑，但 ka.sh 没列出进程组，无法确认归属"; return; fi
  if [ "$rc" = 0 ]; then
    for g in $groups; do
      gpu=$(gpu_procs "$g") || { echo "fail 查不到 GPU 进程"; return; }
      if [ "${gpu% *}" -gt 0 ]; then echo "ok already $g"; return; fi
    done
    echo "fail 保活进程已存在，尚未看到它占用 GPU"
    return
  fi
  gpu=$(gpu_procs "") || { echo "fail 查不到 GPU 进程"; return; }
  if [ "${gpu#* }" -gt 0 ]; then echo "busy ${gpu#* }"; return; fi
  bash -c "$1 start" 9>&- >/dev/null 2>&1 || start_rc=$?
  groups=$(running_groups "$1"); rc=$?
  if [ "$rc" = 201 ]; then echo "fail 开了保活，但 ka.sh 没列出进程组，无法确认归属"; return; fi
  if [ "$rc" = 0 ] && [[ "$groups" != *$'\n'* ]]; then
    g=$groups
    born=$(proc_birth "$g") || born=-          # 读不到出生时钟的登记认不出身份：照样让路、停，只是不自动重开
    register "$1" "$2" "$3" "$g" "$born"
    if [ "$start_rc" -ne 0 ]; then echo "fail 保活没起来（已启动进程已登记守护）"; return; fi
  else
    [ "$start_rc" -eq 0 ] || { echo "fail 保活没起来"; return; }
    [ "$rc" = 0 ] || { echo "fail 保活没起来"; return; }
    echo "fail 开保活后找到多个进程组，无法确认归属"
    return
  fi
  now=$(date +%s)
  until=$(( now + ${GUARD_READY_S:-10} ))
  while :; do
    gpu=$(gpu_procs "$g") || { echo "fail 查不到 GPU 进程"; return; }
    if [ "${gpu% *}" -gt 0 ]; then echo "ok start $g"; return; fi
    [ "$(date +%s)" -lt "$until" ] || break
    sleep 1
  done
  echo "fail 保活进程已启动，尚未看到它占用 GPU"
}

stop() {
  local req_csv=${3:-}
  if guard_multi_read; then
    local sm rc idx pg item gi br
    local -A cur_pgs=()
    local hit=() keep=() alive_any=0
    sm=$(status_map "$1"); rc=$?
    if [ "$rc" = 0 ]; then
      while read -r idx pg; do
        [ -n "$idx" ] && [ -n "$pg" ] || continue
        cur_pgs[$idx]="${cur_pgs[$idx]:+${cur_pgs[$idx]},}$pg"
      done <<< "$sm"
    fi
    IFS=, read -ra _items <<< "$_GM_MAP"
    for item in "${_items[@]}"; do
      IFS=: read -r gi pg br <<< "$item"
      [ -n "$gi" ] && [ -n "$pg" ] || continue
      if kill -0 "$pg" 2>/dev/null; then alive_any=1; fi
      if [ -z "$req_csv" ] || [[ ",$req_csv," == *",$gi,"* ]]; then
        if [ "$rc" = 0 ] && guard_card_owned "$sm" "$gi" "$pg" "$br"; then
          hit+=("$gi")
        elif kill -0 "$pg" 2>/dev/null && [[ ",${cur_pgs[$gi]:-}," == *",$pg,"* ]]; then
          keep+=("$item")
        fi
      else
        if kill -0 "$pg" 2>/dev/null && [[ ",${cur_pgs[$gi]:-}," == *",$pg,"* ]]; then
          keep+=("$item")
        fi
      fi
    done
    if [ "$alive_any" -eq 0 ]; then echo "ok gone"; return; fi
    if [ "${#hit[@]}" -eq 0 ]; then echo "ok notours"; return; fi
    if bash -c "$1 stop ${hit[*]}" 9>&- >/dev/null 2>&1; then
      local now_s; now_s=$(date +%s)
      if [ "${#keep[@]}" -eq 0 ]; then
        echo "stop $now_s $2" >> "$ST"
      else
        local new_map hit_csv
        new_map=$(IFS=,; printf '%s' "${keep[*]}")
        hit_csv=$(IFS=,; printf '%s' "${hit[*]}")
        guard_multi_rewrite "$_GM_T" "$_GM_UNTIL" "$_GM_BY" "$new_map" "stop_card $now_s $hit_csv $2"
      fi
      echo "ok stopped"
    else
      echo "fail 保活停不下来"
    fi
    return
  fi
  local k g
  read -r k _ g _ < "$ST" 2>/dev/null
  { [ "$k" = start ] && kill -0 "$g" 2>/dev/null; } || { echo "ok gone"; return; }
  guard_owner "$1" "$g" || { echo "ok notours"; return; }
  if bash -c "$1 stop" 9>&- >/dev/null 2>&1; then echo "stop $(date +%s) $2" >> "$ST"; echo "ok stopped"; else echo "fail 保活停不下来"; fi
}

proc_birth() {
  local row pid=$1
  { read -r row < "$PROC/$pid/stat"; } 2>/dev/null || return 1
  row=${row##*) }; set -- $row
  [ "$pid" = 1 ] || [ "${3:-}" = "$pid" ] || return 1
  [[ "${20:-}" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "${20}"
}

gpu_zero() {
  local raw rc=0
  raw=$(timeout -k 1 3 nvidia-smi --query-gpu=index,utilization.gpu --format=csv,noheader,nounits -lms 500 2>/dev/null) || rc=$?
  [ "$rc" = 0 ] || [ "$rc" = 124 ] || return 1
  printf '%s\n' "$raw" | awk -F, -v expected="$1" '
    NF {
      if (NF != 2 || $1 !~ /^[[:space:]]*[0-9]+[[:space:]]*$/ || $2 !~ /^[[:space:]]*0[[:space:]]*$/) bad=1
      else count[$1 + 0]++
    }
    END {
      for (i in count) { n++; if (count[i] < 2) bad=1 }
      exit (bad || n != expected)
    }'
}

repair() {  # ka 命令、盯几秒、谁开的、容器出生时钟、登记时刻或 manual、进程组(多卡逗号分隔)、进程出生时钟(多卡逗号分隔)、卡数
  local gpu groups result k t g rest
  [[ "$4" =~ ^[0-9]+$ && "$8" =~ ^[1-9][0-9]*$ ]] &&
    [[ "$5" = manual || "$5" =~ ^[0-9]+$ ]] || { echo "fail 保活身份无效"; return; }
  if [ "$5" = manual ]; then
    [[ "$6" =~ ^[1-9][0-9]*$ && "$7" =~ ^[0-9]+$ ]] || { echo "fail 保活身份无效"; return; }
  else
    [[ "$6" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ && "$7" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "fail 保活身份无效"; return; }
  fi
  local _rpgs _rbrs
  IFS=, read -ra _rpgs <<< "$6"
  IFS=, read -ra _rbrs <<< "$7"
  [ "${#_rpgs[@]}" -eq "${#_rbrs[@]}" ] && [ "${#_rpgs[@]}" -gt 0 ] || { echo "fail 保活身份无效"; return; }
  gpu_zero "$8" || { echo "busy 无法确认全部 GPU 仍无活动"; return; }
  gpu=$(gpu_procs "$6") || { echo "busy 查不到 GPU 进程"; return; }
  [ "${gpu#* }" = 0 ] || { echo "busy 复查时 GPU 上有了别的进程"; return; }
  if [ "$5" = manual ]; then
    [ "${gpu% *}" -gt 0 ] || { echo "busy 自行开启的保活已不占用 GPU"; return; }
    if ! groups=$(running_groups "$1" strict) || [ "$groups" != "$6" ]; then
      echo "unmanaged 配置的保活脚本无法确认归属"
      return
    fi
    if { read -r k t g rest < "$ST"; } 2>/dev/null && [ "$k" = start ] && [ "$g" = "$6" ]; then
      # 两次探测之间可能有人通过看板启动了同一组，不抢在新登记之后停。
      if [[ "$t" =~ ^[0-9]+$ ]] && ! grep -Eq '^(stop|yield) ' "$ST"; then
        echo "busy 看板已登记这一保活"
        return
      fi
    fi
    if [ "$(proc_birth 1)" != "$4" ] || [ "$(proc_birth "$6")" != "$7" ]; then
      echo "busy 保活归属或容器已变"
      return
    fi
  elif guard_multi_read; then
    [ "$_GM_T" = "$5" ] && [ "$(proc_birth 1)" = "$4" ] || { echo "busy 保活归属或容器已变"; return; }
    local -A reg_br=() exp_set=() seen_set=()
    local item gi pg br i sm rc idx p
    IFS=, read -ra _items <<< "$_GM_MAP"
    for item in "${_items[@]}"; do
      IFS=: read -r gi pg br <<< "$item"
      [ -n "$gi" ] && [ -n "$pg" ] && reg_br[$pg]=$br
    done
    for i in "${!_rpgs[@]}"; do
      pg=${_rpgs[$i]}; br=${_rbrs[$i]}
      [ -n "${reg_br[$pg]+x}" ] || { echo "busy 保活归属或容器已变"; return; }
      [ "${reg_br[$pg]}" = "-" ] || [ "${reg_br[$pg]}" = "$br" ] || { echo "busy 保活归属或容器已变"; return; }
      kill -0 "$pg" 2>/dev/null && [ "$(proc_birth "$pg" 2>/dev/null)" = "$br" ] || { echo "busy 保活归属或容器已变"; return; }
      exp_set[$pg]=1
    done
    sm=$(status_map "$1"); rc=$?
    [ "$rc" = 0 ] || { echo "busy 保活归属或容器已变"; return; }
    while read -r idx p; do
      [ -n "$idx" ] && [ -n "$p" ] || continue
      if [ "$idx" = "*" ] || [ -z "${exp_set[$p]+x}" ]; then
        echo "busy 保活归属或容器已变"
        return
      fi
      seen_set[$p]=1
    done <<< "$sm"
    for pg in "${!exp_set[@]}"; do
      [ -n "${seen_set[$pg]+x}" ] || { echo "busy 保活归属或容器已变"; return; }
    done
  else
    [[ "$6" =~ ^[1-9][0-9]*$ ]] || { echo "busy 保活归属或容器已变"; return; }
    if ! guard_owner "$1" "$6" "$5"; then
      echo "busy 保活归属或容器已变"
      return
    fi
    if [ "$(proc_birth 1)" != "$4" ] || [ "$(proc_birth "$6")" != "$7" ]; then
      echo "busy 保活归属或容器已变"
      return
    fi
  fi
  bash -c "$1 stop" 9>&- >/dev/null 2>&1 || { echo "fail 空转的保活停不下来"; return; }
  [ "$5" = manual ] || echo "stop $(date +%s) 保活空转" >> "$ST"
  result=$(start "$1" "$2" "$3")
  case "$result" in
    "ok already "*) if [ "$5" = manual ]; then echo "fail 原保活又被拉起，未开启看板保活"; else printf '%s\n' "$result"; fi ;;
    "ok "*|"busy "*) printf '%s\n' "$result" ;;
    *) echo "gap ${result#fail }" ;;      # 旧的已停、新的没开成：GPU 上此刻没有保活
  esac
}

ka_logged() {  # events.log 进程组 出生时钟 启动时刻 调用者：这个进程组的 RESTORED 是不是这个调用者记的（时刻在启动后 −5～30 秒内；带出生时钟的要相等）
  local ts rest t b
  [ -r "$1" ] || return 1
  while IFS= read -r ts && IFS= read -r rest; do
    [[ "$rest" == *"调用者 $5" ]] || continue
    b=$(printf '%s\n' "$rest" | sed -n 's/^RESTORED 进程组 [0-9]* 出生 \([0-9]*\)；.*/\1/p')
    [ -z "$b" ] || [ "$b" = "$3" ] || continue
    t=$(date -d "$ts" +%s 2>/dev/null) || continue
    [ "$t" -ge $(( $4 - 5 )) ] && [ "$t" -le $(( $4 + 30 )) ] && return 0
  done < <(tail -n 2000 "$1" | awk -v g="$2" '$2 == "RESTORED" && $3 == "进程组" && ($4 == g "；调用者" || $4 == g) {print $1; s = $0; sub(/^[^ ]+ /, "", s); print s}')
  return 1
}

adopt_multi() {  # ka 命令、盯几秒、谁开的、ka.env、调用者、借来时刻、归还时刻、[multi <gpu:pgid:born,...>]
  local ka=$1 watch_s=$2 by=$3 ka_env=$4 caller=$5 since=$6 until_t=$7 mode=${8:-} expect_csv=${9:-}
  local cards_txt sm rc idx uu pg br bt tck t0 ev gpu cards_kv=""
  local -A cu=() exp_pg=() exp_br=()
  local pgs="" brs="" gmap=""
  cards_txt=$(gpu_cards) || return 2
  sm=$(status_map "$ka"); rc=$?
  [ "$rc" = 0 ] || return 2
  while read -r idx uu; do
    [ -n "$idx" ] && [ -n "$uu" ] || continue
    cu[$idx]=$uu
    cards_kv="${cards_kv:+$cards_kv }$idx=$uu"
  done <<< "$cards_txt"
  if [ "$mode" = multi ] && [ -n "$expect_csv" ]; then
    local item
    IFS=, read -ra _exp <<< "$expect_csv"
    for item in "${_exp[@]}"; do
      IFS=: read -r idx pg br <<< "$item"
      [ -n "$idx" ] && [ -n "$pg" ] && { exp_pg[$idx]=$pg; exp_br[$idx]=$br; }
    done
  fi
  bt=$(awk '$1 == "btime" {print $2}' "$PROC/stat" 2>/dev/null); tck=$(getconf CLK_TCK 2>/dev/null)
  [[ "$bt" =~ ^[0-9]+$ && "$tck" =~ ^[1-9][0-9]*$ ]] || { echo "no 读不到开机时刻"; return 0; }
  ev=$( . "$ka_env" >/dev/null 2>&1; printf '%s' "${AGRI_ROOT:-}")
  local entries=()
  local -A seen_card=()
  while read -r idx pg; do
    [ -n "$idx" ] && [ -n "$pg" ] || continue
    if [ "$idx" = "*" ]; then return 2; fi
    if [ -n "${seen_card[$idx]:-}" ]; then
      echo "no 同卡有多个保活进程组，认不准"
      return 0
    fi
    seen_card[$idx]=$pg
    entries+=("$idx:$pg")
    pgs="${pgs:+$pgs,}$pg"
  done <<< "$sm"
  [ "${#entries[@]}" -gt 0 ] || { echo "no 没有保活在跑"; return 0; }
  if guard_multi_read; then
    local g_sorted p_sorted
    g_sorted=$(printf '%s\n' "${_GM_PG//,/$'\n'}" | sort -un | paste -sd, -)
    p_sorted=$(printf '%s\n' "${pgs//,/$'\n'}" | sort -un | paste -sd, -)
    if [ "$g_sorted" = "$p_sorted" ]; then
      echo "ok registered $pgs"
      return 0
    fi
  fi
  local e
  for e in "${entries[@]}"; do
    IFS=: read -r idx pg <<< "$e"
    br=$(proc_birth "$pg") || { echo "no 读不到保活的出生时钟"; return 0; }
    t0=$(( bt + br / tck ))
    if [ "$t0" -lt $(( since - 60 )) ] || [ "$t0" -gt $(( until_t + 60 )) ]; then
      echo "no 保活不是借用期间起来的"
      return 0
    fi
    if [ "$mode" = multi ]; then
      [ "${exp_pg[$idx]:-}" = "$pg" ] && [ "${exp_br[$idx]:-}" = "$br" ] || { echo "unsure 卡上的保活不是 worker 记下的那个"; return 0; }
    else
      [ -n "$ev" ] || { echo "unsure 读不到 $ka_env 的 AGRI_ROOT，查不了保活是谁开的"; return 0; }
      ka_logged "$ev/keepalive/events.log" "$pg" "$br" "$t0" "$caller" || { echo "unsure ka.sh 的事件日志里没有 $caller 拉起它的记录"; return 0; }
    fi
    [ -n "${cu[$idx]:-}" ] || { echo "busy 查不到 GPU 进程"; return 0; }
    gpu=$(gpu_procs_card "$pgs" "${cu[$idx]}") || { echo "busy 查不到 GPU 进程"; return 0; }
    [ "${gpu#* }" = 0 ] || { echo "busy GPU 上还有别的进程"; return 0; }
    [ "${gpu% *}" -gt 0 ] || { echo "busy 保活还没占上 GPU"; return 0; }
    brs="${brs:+$brs,}$br"
    gmap="${gmap:+$gmap,}$idx:$pg:$br"
  done
  register_multi "$ka" "$watch_s" "$by" "$pgs" "$brs" "$gmap" "$cards_kv"
  echo "ok adopt $pgs"
  return 0
}

adopt() {  # ka 命令、盯几秒、谁开的、ka.env、调用者、借来时刻、归还时刻、[进程组、出生时钟 | multi <gpu:pgid:born,...>]
  local groups rc g born t0 bt tck gpu ev
  [[ "$6" =~ ^[0-9]+$ && "$7" =~ ^[0-9]+$ ]] || { echo "fail 借用时段无效"; return; }
  groups=$(running_groups "$1" strict); rc=$?
  case "$rc" in
    0) ;;
    1) echo "no 没有保活在跑"; return ;;
    *) echo "fail ka.sh running 出错或输出认不出（退出码 $rc）"; return ;;
  esac
  if [ "${8:-}" = multi ] || [[ "$groups" == *$'\n'* ]]; then
    adopt_multi "$@"; rc=$?
    [ "$rc" != 2 ] && return
    echo "no 有几个保活进程组，认不准"
    return
  fi
  g=$groups
  born=$(proc_birth "$g") || { echo "no 读不到保活的出生时钟"; return; }
  if guard_owner "$1" "$g"; then echo "ok registered $g"; return; fi
  bt=$(awk '$1 == "btime" {print $2}' "$PROC/stat" 2>/dev/null); tck=$(getconf CLK_TCK 2>/dev/null)
  [[ "$bt" =~ ^[0-9]+$ && "$tck" =~ ^[1-9][0-9]*$ ]] || { echo "no 读不到开机时刻"; return; }
  t0=$(( bt + born / tck ))
  if [ "$t0" -lt $(( $6 - 60 )) ] || [ "$t0" -gt $(( $7 + 60 )) ]; then echo "no 保活不是借用期间起来的"; return; fi
  if [ -n "${8:-}" ]; then
    [ "$8" = "$g" ] && [ "${9:-}" = "$born" ] || { echo "unsure 卡上的保活不是 worker 记下的那个"; return; }
  else
    ev=$( . "$4" >/dev/null 2>&1; printf '%s' "${AGRI_ROOT:-}")
    [ -n "$ev" ] || { echo "unsure 读不到 $4 的 AGRI_ROOT，查不了保活是谁开的"; return; }
    ka_logged "$ev/keepalive/events.log" "$g" "$born" "$t0" "$5" || { echo "unsure ka.sh 的事件日志里没有 $5 拉起它的记录"; return; }
  fi
  gpu=$(gpu_procs "$g") || { echo "busy 查不到 GPU 进程"; return; }
  [ "${gpu#* }" = 0 ] || { echo "busy GPU 上还有别的进程"; return; }
  [ "${gpu% *}" -gt 0 ] || { echo "busy 保活还没占上 GPU"; return; }
  register "$1" "$2" "$3" "$g" "$born"
  echo "ok adopt $g"
}

kacheck() {  # ka 命令、认作保活的 GPU 进程（容器 PID）…
  local groups rc pid row g bad=""
  groups=$(running_groups "$1" strict); rc=$?
  case "$rc" in               # 没有在跑的保活（返回 1）不是出错；出错的原因 ka.sh 已写到标准错误，借用的提示带上它
    0|1) ;;
    200) echo "fail ka.sh running 的输出认不出"; return ;;
    201) echo "fail 保活在跑，但 ka.sh 没列出进程组，无法确认归属"; return ;;
    *) echo "fail ka.sh running 出错（退出码 $rc）"; return ;;
  esac
  for pid in "${@:2}"; do
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || continue
    { read -r row < "$PROC/$pid/stat"; } 2>/dev/null || continue     # 已经没了
    row=${row##*) }; read -ra row <<< "$row"
    g=${row[2]:-}
    { [ -n "$g" ] && printf '%s\n' "$groups" | grep -qx -- "$g"; } || bad="$bad $pid"
  done
  if [ -n "$bad" ]; then echo "noka$bad"; else echo ok; fi
}

control() {
  if ! flock -w 15 9; then
    if [ "$1" = repair ]; then echo "busy 保活正在执行另一项操作"; else echo "fail 保活正在执行另一项操作"; fi
    return
  fi
  case "$1" in
    start) start "$2" "${3:-0}" "${4:-看板}" "${5:-}" ;;
    stop) stop "$2" "${3:-}" "${4:-}" ;;
    repair) repair "${@:2}" ;;
    adopt) adopt "${@:2}" ;;
    *) echo "fail 不认识的动作 $1" ;;
  esac
}

if [ "$1" = kacheck ]; then kacheck "${@:2}"; else control "$@" 9>>"$ST.lock"; fi
