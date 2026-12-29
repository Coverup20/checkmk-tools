#!/bin/sh
#
# Copyright (C) 2025 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-2.0-only
#
# Documentary hardware/software direct collector for Linux hosts.
# Read-only: collects OS, hardware, storage, network, packages and services
# and prints a single JSON document (schema documentary-direct-collection-1)
# on stdout. Missing tools are skipped gracefully.
# Usage: documentary_inventory_linux.sh [HOSTNAME_OVERRIDE]
# Version: 0.1.2

VERSION="0.1.2"

# Internal field separator for tool output parsing (ASCII unit separator).
US_CHAR=$(printf '\037')

have() {
    command -v "$1" >/dev/null 2>&1
}

json_escape() {
    printf '%s' "${1-}" \
        | tr -d '\001-\010\013\014\016-\037\177' \
        | tr '\t\r\n' '   ' \
        | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

num0() {
    case "${1-}" in
        ''|*[!0-9]*) printf '0' ;;
        *) printf '%s' "$1" ;;
    esac
}

file_first_line() {
    [ -r "$1" ] || return 0
    sed -n '1p' "$1" 2>/dev/null
}

os_release_value() {
    [ -r /etc/os-release ] || return 0
    sed -n "s/^${1}=//p" /etc/os-release 2>/dev/null \
        | sed -n '1p' \
        | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//" \
        | sed -e 's/[[:space:]]*$//'
}

prefix_to_netmask() {
    p_p=${1-}
    case "$p_p" in
        ''|*[!0-9]*) return 0 ;;
    esac
    [ "$p_p" -gt 32 ] && return 0
    [ "$p_p" -eq 0 ] && { printf '0.0.0.0'; return 0; }
    p_mask=0
    p_i=0
    while [ "$p_i" -lt "$p_p" ]; do
        p_mask=$(( (p_mask << 1) | 1 ))
        p_i=$((p_i + 1))
    done
    p_mask=$(( p_mask << (32 - p_p) ))
    printf '%d.%d.%d.%d' \
        $(( (p_mask >> 24) & 255 )) \
        $(( (p_mask >> 16) & 255 )) \
        $(( (p_mask >> 8) & 255 )) \
        $(( p_mask & 255 ))
}

dmi_out=""
dmi_field() {
    printf '%s\n' "${dmi_out-}" \
        | sed -n "s/^[[:space:]]*${1}:[[:space:]]*//p" \
        | sed -n '1p' \
        | sed -e 's/[[:space:]]*$//'
}

lscpu_out=""
lscpu_field() {
    printf '%s\n' "${lscpu_out-}" \
        | sed -n "s/^[[:space:]]*${1}:[[:space:]]*//p" \
        | sed -n '1p' \
        | sed -e 's/[[:space:]]*$//'
}

# --- Reported hostname -------------------------------------------------------

if [ -n "${1-}" ]; then
    hostname=$1
else
    hostname=$(hostname 2>/dev/null || true)
    [ -n "$hostname" ] || hostname=$(uname -n 2>/dev/null || true)
    [ -n "$hostname" ] || hostname=$(file_first_line /proc/sys/kernel/hostname)
fi

# --- OS ----------------------------------------------------------------------

os_name=$(os_release_value NAME)
os_version=$(os_release_value VERSION_ID)
os_family=$(os_release_value ID)
os_arch=$(uname -m 2>/dev/null || true)
os_kernel=$(uname -r 2>/dev/null || true)
if [ -z "$os_name" ]; then
    os_name=$(uname -s 2>/dev/null || true)
fi

# --- System (DMI) ------------------------------------------------------------

sys_manufacturer=""
sys_model=""
sys_product=""
sys_serial=""
sys_uuid=""

if have dmidecode; then
    dmi_out=$(dmidecode -t system 2>/dev/null || true)
    sys_manufacturer=$(dmi_field Manufacturer)
    sys_model=$(dmi_field "Product Name")
    sys_product=$(dmi_field "Product Name")
    sys_serial=$(dmi_field "Serial Number")
    sys_uuid=$(dmi_field UUID)
fi
[ -n "$sys_manufacturer" ] || sys_manufacturer=$(file_first_line /sys/class/dmi/id/sys_vendor)
[ -n "$sys_model" ] || sys_model=$(file_first_line /sys/class/dmi/id/product_name)
[ -n "$sys_product" ] || sys_product=$(file_first_line /sys/class/dmi/id/product_name)
[ -n "$sys_serial" ] || sys_serial=$(file_first_line /sys/class/dmi/id/product_serial)
[ -n "$sys_uuid" ] || sys_uuid=$(file_first_line /sys/class/dmi/id/product_uuid)

# --- CPU ---------------------------------------------------------------------

cpu_model=""
cpu_vendor=""
cpu_arch=""
cpu_cpus=0
cpu_cores=0
cpu_threads=0

if have lscpu; then
    lscpu_out=$(LC_ALL=C lscpu 2>/dev/null || true)
    cpu_model=$(lscpu_field "Model name")
    cpu_vendor=$(lscpu_field "Vendor ID")
    l_arch=$(lscpu_field Architecture)
    [ -n "$l_arch" ] && cpu_arch=$l_arch
    l_sockets=$(num0 "$(lscpu_field "Socket(s)")")
    l_cores_ps=$(num0 "$(lscpu_field "Core(s) per socket")")
    l_threads_pc=$(num0 "$(lscpu_field "Thread(s) per core")")
    l_cpus=$(num0 "$(lscpu_field "CPU(s)")")
    if [ "$l_sockets" -gt 0 ]; then
        cpu_cpus=$l_sockets
    else
        cpu_cpus=1
    fi
    if [ "$l_cores_ps" -gt 0 ]; then
        cpu_cores=$(( cpu_cpus * l_cores_ps ))
    fi
    if [ "$l_cpus" -gt 0 ]; then
        cpu_threads=$l_cpus
    elif [ "$l_threads_pc" -gt 0 ] && [ "$cpu_cores" -gt 0 ]; then
        cpu_threads=$(( cpu_cores * l_threads_pc ))
    fi
fi

if { [ -z "$cpu_model" ] || [ "$cpu_threads" -eq 0 ]; } && [ -r /proc/cpuinfo ]; then
    [ -n "$cpu_model" ] || cpu_model=$(sed -n 's/^model name[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | sed -n '1p')
    [ -n "$cpu_vendor" ] || cpu_vendor=$(sed -n 's/^vendor_id[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | sed -n '1p')
    p_count=$(grep -c '^processor' /proc/cpuinfo 2>/dev/null || true)
    p_count=$(num0 "$p_count")
    p_cores=$(sed -n 's/^cpu cores[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | sed -n '1p')
    p_cores=$(num0 "$p_cores")
    if [ "$cpu_cpus" -eq 0 ] || [ "$cpu_cpus" -eq 1 ]; then
        cpu_cpus=1
    fi
    if [ "$cpu_cores" -eq 0 ]; then
        if [ "$p_cores" -gt 0 ]; then
            cpu_cores=$(( cpu_cpus * p_cores ))
        else
            cpu_cores=$p_count
        fi
    fi
    if [ "$cpu_threads" -eq 0 ]; then
        cpu_threads=$p_count
    fi
fi
[ -n "$cpu_arch" ] || cpu_arch=$os_arch
if [ "$cpu_cores" -eq 0 ] && [ "$cpu_threads" -gt 0 ]; then
    cpu_cores=$cpu_threads
fi

# --- Memory ------------------------------------------------------------------

mem_total_bytes=0
swap_total_bytes=0
if [ -r /proc/meminfo ]; then
    mem_kb=$(sed -n 's/^MemTotal:[[:space:]]*\([0-9][0-9]*\).*/\1/p' /proc/meminfo 2>/dev/null | sed -n '1p')
    swap_kb=$(sed -n 's/^SwapTotal:[[:space:]]*\([0-9][0-9]*\).*/\1/p' /proc/meminfo 2>/dev/null | sed -n '1p')
    mem_total_bytes=$(( $(num0 "$mem_kb") * 1024 ))
    swap_total_bytes=$(( $(num0 "$swap_kb") * 1024 ))
fi

collected_at=$(date +%s 2>/dev/null || true)
collected_at=$(num0 "$collected_at")

# --- JSON document -----------------------------------------------------------

printf '{\n'
printf '  "schema": "documentary-direct-collection-1",\n'
printf '  "hostname": "%s",\n' "$(json_escape "$hostname")"
printf '  "collected_at": %s,\n' "$collected_at"
printf '  "os": {"name":"%s","version":"%s","family":"%s","arch":"%s","kernel_version":"%s"},\n' \
    "$(json_escape "$os_name")" "$(json_escape "$os_version")" "$(json_escape "$os_family")" \
    "$(json_escape "$os_arch")" "$(json_escape "$os_kernel")"
printf '  "system": {"manufacturer":"%s","model":"%s","product":"%s","serial":"%s","uuid":"%s"},\n' \
    "$(json_escape "$sys_manufacturer")" "$(json_escape "$sys_model")" \
    "$(json_escape "$sys_product")" "$(json_escape "$sys_serial")" "$(json_escape "$sys_uuid")"
printf '  "cpu": {"model":"%s","vendor":"%s","arch":"%s","cpus":%s,"cores":%s,"threads":%s},\n' \
    "$(json_escape "$cpu_model")" "$(json_escape "$cpu_vendor")" "$(json_escape "$cpu_arch")" \
    "$cpu_cpus" "$cpu_cores" "$cpu_threads"
printf '  "memory": {"total_ram_usable_bytes":%s,"total_swap_bytes":%s},\n' \
    "$mem_total_bytes" "$swap_total_bytes"

# --- Disks -------------------------------------------------------------------

printf '  "disks": ['
lsblk_out=""
if have lsblk; then
    lsblk_out=$(lsblk -dnb -o NAME,SIZE,TYPE,MODEL 2>/dev/null || true)
fi
if [ -n "$lsblk_out" ]; then
    printf '%s\n' "$lsblk_out" | {
        first=1
        while read -r d_name d_size d_type d_model; do
            [ -n "$d_name" ] || continue
            d_size=$(num0 "$d_size")
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"device":"%s","size_bytes":%s,"type":"%s","model":"%s"}' \
                "$sep" "$(json_escape "$d_name")" "$d_size" \
                "$(json_escape "$d_type")" "$(json_escape "$d_model")"
        done
    }
elif [ -r /proc/partitions ]; then
    {
        first=1
        while read -r p_major p_minor p_blocks p_name; do
            case "${p_major}${p_minor}${p_blocks}" in
                ''|*[!0-9]*) continue ;;
            esac
            [ -n "$p_name" ] || continue
            if [ -d /sys/block ] && [ ! -d "/sys/block/$p_name" ]; then
                continue
            fi
            p_model=""
            if [ -r "/sys/block/$p_name/device/model" ]; then
                p_model=$(file_first_line "/sys/block/$p_name/device/model")
            fi
            p_size=$(( p_blocks * 1024 ))
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"device":"%s","size_bytes":%s,"type":"disk","model":"%s"}' \
                "$sep" "$(json_escape "$p_name")" "$p_size" "$(json_escape "$p_model")"
        done
    } < /proc/partitions
fi
printf '],\n'

# --- Filesystems -------------------------------------------------------------

printf '  "filesystems": ['
df_parsed=""
if have df; then
    df_out=$(df -PkT -x tmpfs -x devtmpfs -x efivarfs -x squashfs -x overlay 2>/dev/null || true)
    if [ -z "$df_out" ]; then
        # BusyBox df does not support -x; -T still provides the fstype column.
        df_out=$(df -PkT 2>/dev/null || true)
    fi
    if [ -n "$df_out" ]; then
        df_parsed=$(printf '%s\n' "$df_out" | awk 'BEGIN { OFS="\037" }
NR > 1 {
    line=$0
    sub(/^[ \t]+/, "", line)
    n=split(line, f, /[ \t]+/)
    if (n < 7) next
    mount=f[7]
    for (i=8; i<=n; i++) mount = mount " " f[i]
    print f[1], f[2], f[3], f[4], f[5], f[6], mount
}')
    fi
    if [ -z "$df_parsed" ]; then
        df_out=$(df -Pk 2>/dev/null || true)
        if [ -n "$df_out" ]; then
            df_parsed=$(printf '%s\n' "$df_out" | awk 'BEGIN { OFS="\037" }
NR > 1 {
    line=$0
    sub(/^[ \t]+/, "", line)
    n=split(line, f, /[ \t]+/)
    if (n < 6) next
    mount=f[6]
    for (i=7; i<=n; i++) mount = mount " " f[i]
    print f[1], "-", f[2], f[3], f[4], f[5], mount
}')
        fi
    fi
fi
if [ -n "$df_parsed" ]; then
    printf '%s\n' "$df_parsed" | {
        first=1
        seen="|"
        while IFS="$US_CHAR" read -r f_dev f_type f_total f_used f_avail f_pct f_mount; do
            [ -n "$f_mount" ] || continue
            case "$f_type" in
                tmpfs|devtmpfs|efivarfs|squashfs|overlay|autofs|proc|sysfs|pstore|debugfs|tracefs|securityfs|configfs|fusectl|mqueue|binfmt_misc|nsfs|cgroup|cgroup2) continue ;;
            esac
            if [ "$f_type" = "-" ]; then
                case "$f_mount" in
                    /proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*) continue ;;
                esac
            fi
            case "$f_total" in ''|*[!0-9]*) continue ;; esac
            case "$f_used" in ''|*[!0-9]*) continue ;; esac
            case "$f_avail" in ''|*[!0-9]*) continue ;; esac
            case "$seen" in *"|$f_mount|"*) continue ;; esac
            seen="$seen$f_mount|"
            f_pct=${f_pct%%%}
            case "$f_pct" in
                ''|*[!0-9]*)
                    if [ "$f_total" -gt 0 ]; then
                        f_pct=$(( f_used * 100 / f_total ))
                    else
                        f_pct=0
                    fi
                    ;;
            esac
            f_total_bytes=$(( f_total * 1024 ))
            f_used_bytes=$(( f_used * 1024 ))
            f_avail_bytes=$(( f_avail * 1024 ))
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"mountpoint":"%s","device":"%s","fstype":"%s","total_bytes":%s,"used_bytes":%s,"available_bytes":%s,"use_percent":%s}' \
                "$sep" "$(json_escape "$f_mount")" "$(json_escape "$f_dev")" \
                "$(json_escape "$f_type")" "$f_total_bytes" "$f_used_bytes" \
                "$f_avail_bytes" "$f_pct"
        done
    }
fi
printf '],\n'

# --- Interfaces --------------------------------------------------------------

printf '  "interfaces": ['
iface_data=""
if have ip; then
    iface_data=$(ip -o link show 2>/dev/null | awk 'BEGIN { OFS="\037" }
{
    name=$2
    sub(/:$/, "", name)
    sub(/@.*/, "", name)
    mac=""
    for (i=1; i<=NF; i++) {
        if ($i == "link/ether" && i < NF) { mac=$(i+1); break }
    }
    state=""
    for (i=1; i<=NF; i++) {
        if ($i == "state" && i < NF) { state=tolower($(i+1)); break }
    }
    if (name != "") print name, mac, state
}')
fi
if [ -n "$iface_data" ]; then
    printf '%s\n' "$iface_data" | {
        first=1
        while IFS="$US_CHAR" read -r i_name i_mac i_state; do
            [ -n "$i_name" ] || continue
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"name":"%s","mac":"%s","state":"%s"}' \
                "$sep" "$(json_escape "$i_name")" "$(json_escape "$i_mac")" \
                "$(json_escape "$i_state")"
        done
    }
elif [ -d /sys/class/net ]; then
    if_first=1
    for dev_path in /sys/class/net/*; do
        [ -e "$dev_path" ] || continue
        i_name=${dev_path##*/}
        i_mac=$(file_first_line "$dev_path/address")
        i_state=$(file_first_line "$dev_path/operstate")
        if [ "$if_first" -eq 1 ]; then if_first=0; sep=""; else sep=","; fi
        printf '%s{"name":"%s","mac":"%s","state":"%s"}' \
            "$sep" "$(json_escape "$i_name")" "$(json_escape "$i_mac")" \
            "$(json_escape "$i_state")"
    done
fi
printf '],\n'

# --- Addresses (IPv4) --------------------------------------------------------

printf '  "addresses": ['
addr_data=""
if have ip; then
    addr_data=$(ip -o -4 addr show 2>/dev/null | awk 'BEGIN { OFS="\037" }
{
    dev=$2
    sub(/:$/, "", dev)
    sub(/@.*/, "", dev)
    addr=""
    for (i=1; i<=NF; i++) {
        if ($i == "inet" && i < NF) { addr=$(i+1); break }
    }
    if (dev != "" && addr != "") print dev, addr
}')
fi
if [ -n "$addr_data" ]; then
    printf '%s\n' "$addr_data" | {
        first=1
        while IFS="$US_CHAR" read -r a_dev a_raw; do
            [ -n "$a_dev" ] || continue
            [ -n "$a_raw" ] || continue
            a_addr=${a_raw%%/*}
            case "$a_raw" in
                */*) a_prefix=${a_raw#*/} ;;
                *) a_prefix="" ;;
            esac
            a_prefix=$(num0 "$a_prefix")
            [ "$a_prefix" -gt 32 ] && a_prefix=32
            a_mask=$(prefix_to_netmask "$a_prefix")
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"address":"%s","device":"%s","family":"ipv4","netmask":"%s","prefix_length":%s}' \
                "$sep" "$(json_escape "$a_addr")" "$(json_escape "$a_dev")" \
                "$(json_escape "$a_mask")" "$a_prefix"
        done
    }
fi
printf '],\n'

# --- Packages ----------------------------------------------------------------

pkg_type=""
pkg_data=""

if have dpkg-query; then
    pkg_data=$(dpkg-query -W -f='${Package}\t${Version}\n' 2>/dev/null || true)
    if [ -n "$pkg_data" ]; then
        pkg_type="dpkg"
    fi
fi
if [ -z "$pkg_type" ] && have rpm; then
    pkg_data=$(rpm -qa --qf '%{NAME}\t%{VERSION}-%{RELEASE}\t%{INSTALLTIME}\n' 2>/dev/null || true)
    if [ -n "$pkg_data" ]; then
        pkg_type="rpm"
    fi
fi
if [ -z "$pkg_type" ] && have apk; then
    apk_out=$(apk info -v 2>/dev/null || true)
    if [ -n "$apk_out" ]; then
        pkg_data=$(printf '%s\n' "$apk_out" | sed -n 's/^\(.*\)-\([0-9][0-9A-Za-z._+~-]*\)$/\1 \2/p')
        if [ -n "$pkg_data" ]; then
            pkg_type="apk"
        fi
    fi
fi
if [ -z "$pkg_type" ] && have opkg; then
    opkg_out=$(opkg list-installed 2>/dev/null || true)
    if [ -n "$opkg_out" ]; then
        pkg_data=$(printf '%s\n' "$opkg_out" | awk -F ' - ' 'NF >= 2 { print $1 " " $2 }')
        if [ -n "$pkg_data" ]; then
            pkg_type="opkg"
        fi
    fi
fi

printf '  "packages": ['
if [ -n "$pkg_type" ] && [ -n "$pkg_data" ]; then
    printf '%s\n' "$pkg_data" | {
        first=1
        while read -r p_name p_version p_rest; do
            [ -n "$p_name" ] || continue
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            p_install=""
            case "$pkg_type" in
                rpm)
                    case "${p_rest-}" in
                        ''|*[!0-9]*) ;;
                        *)
                            if [ "$p_rest" -gt 0 ] 2>/dev/null; then
                                p_install=$p_rest
                            fi
                            ;;
                    esac
                    ;;
                dpkg)
                    p_info=""
                    for p_cand in "/var/lib/dpkg/info/${p_name}.list" \
                        "/var/lib/dpkg/info/${p_name}:"*.list; do
                        if [ -f "$p_cand" ]; then
                            p_info=$p_cand
                            break
                        fi
                    done
                    if [ -n "$p_info" ] && have stat; then
                        p_mtime=$(stat -c %Y "$p_info" 2>/dev/null || true)
                        case "$p_mtime" in
                            ''|*[!0-9]*) ;;
                            *)
                                if [ "$p_mtime" -gt 0 ] 2>/dev/null; then
                                    p_install=$p_mtime
                                fi
                                ;;
                        esac
                    fi
                    ;;
            esac
            if [ -n "$p_install" ]; then
                printf '%s{"name":"%s","version":"%s","package_type":"%s","install_date":%s}' \
                    "$sep" "$(json_escape "$p_name")" "$(json_escape "$p_version")" \
                    "$(json_escape "$pkg_type")" "$p_install"
            else
                printf '%s{"name":"%s","version":"%s","package_type":"%s"}' \
                    "$sep" "$(json_escape "$p_name")" "$(json_escape "$p_version")" \
                    "$(json_escape "$pkg_type")"
            fi
        done
    }
fi
printf '],\n'

# --- Services ----------------------------------------------------------------

printf '  "services": ['
svc_emitted=0
sysd_parsed=""
if have systemctl; then
    sysd_files=$(systemctl list-unit-files --type=service --no-pager --no-legend 2>/dev/null || true)
    sysd_units=$(systemctl list-units --type=service --all --no-pager --no-legend 2>/dev/null || true)
    if [ -n "$sysd_files" ] || [ -n "$sysd_units" ]; then
        sysd_parsed=$({
            printf '==FILES==\n%s\n' "$sysd_files"
            printf '==UNITS==\n%s\n' "$sysd_units"
        } | awk 'BEGIN { OFS="\037" }
/^==FILES==$/ { mode="files"; next }
/^==UNITS==$/ { mode="units"; next }
{
    line=$0
    sub(/^[ \t]+/, "", line)
    if (line == "") next
    n=split(line, f, /[ \t]+/)
    if (mode == "files") {
        if (n < 2) next
        if (f[1] == "UNIT" || f[1] !~ /\.service$/) next
        if (!(f[1] in en)) {
            en[f[1]] = f[2]
            order_files[++nf] = f[1]
        }
        next
    }
    if (mode == "units") {
        start=1
        if (f[1] !~ /\.service$/) {
            if (n >= 2 && f[2] ~ /\.service$/) start=2
            else next
        }
        unit=f[start]
        if (unit in u_state) next
        u_state[unit]=f[start+2]
        u_sub[unit]=f[start+3]
        desc=""
        for (i=start+4; i<=n; i++) {
            if (desc != "") desc = desc " "
            desc = desc f[i]
        }
        u_desc[unit]=desc
        order_units[++nu]=unit
    }
}
END {
    for (i=1; i<=nu; i++) {
        u=order_units[i]
        printf "%s\037%s\037%s\037%s\037%s\n", u, (u in en ? en[u] : ""), u_state[u], u_sub[u], u_desc[u]
    }
    for (i=1; i<=nf; i++) {
        u=order_files[i]
        if (u in u_state) continue
        printf "%s\037%s\037%s\037%s\037%s\n", u, en[u], "", "", ""
    }
}')
    fi
fi
if [ -n "$sysd_parsed" ]; then
    printf '%s\n' "$sysd_parsed" | {
        first=1
        while IFS="$US_CHAR" read -r s_name s_enabled s_state s_sub s_desc; do
            [ -n "$s_name" ] || continue
            if [ "$first" -eq 1 ]; then first=0; sep=""; else sep=","; fi
            printf '%s{"manager":"systemd","name":"%s","display_name":"%s","state":"%s","sub_state":"%s","start_mode":"%s","enabled_state":"%s"}' \
                "$sep" "$(json_escape "$s_name")" "$(json_escape "$s_desc")" \
                "$(json_escape "$s_state")" "$(json_escape "$s_sub")" "" \
                "$(json_escape "$s_enabled")"
        done
    }
    svc_emitted=1
fi
if [ "$svc_emitted" -eq 0 ] && [ -d /etc/init.d ]; then
    svc_manager="sysvinit"
    if [ -f /etc/openwrt_release ] || have ubus; then
        svc_manager="openwrt"
    fi
    svc_first=1
    for init_file in /etc/init.d/*; do
        [ -f "$init_file" ] || continue
        s_name=${init_file##*/}
        s_enabled="disabled"
        for rc_file in /etc/rc.d/S* /etc/rc[0-6].d/S*; do
            [ -e "$rc_file" ] || continue
            rc_base=${rc_file##*/}
            case "$rc_base" in
                S*) rc_base=${rc_base#S} ;;
                *) continue ;;
            esac
            while :; do
                case "$rc_base" in
                    [0-9]*) rc_base=${rc_base#?} ;;
                    *) break ;;
                esac
            done
            if [ "$rc_base" = "$s_name" ]; then
                s_enabled="enabled"
                break
            fi
        done
        if [ "$svc_first" -eq 1 ]; then svc_first=0; sep=""; else sep=","; fi
        printf '%s{"manager":"%s","name":"%s","display_name":"","state":"","sub_state":"","start_mode":"","enabled_state":"%s"}' \
            "$sep" "$(json_escape "$svc_manager")" "$(json_escape "$s_name")" \
            "$(json_escape "$s_enabled")"
    done
fi
printf ']\n'
printf '}\n'
