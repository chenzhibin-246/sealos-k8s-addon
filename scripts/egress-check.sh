#!/bin/bash
# One transient table and one expiry timer per run, never flush existing rules.
set -euo pipefail
action=$1
tag=$2
[[ $tag =~ ^kitproof[0-9a-f]{12}$ ]]
case "$action" in
  check|on|check-local|on-local)
    command -v nft >/dev/null
    command -v systemd-run >/dev/null
    ! nft list table inet "$tag" &>/dev/null || exit 18
    # Refuse hosts with multiple uplinks rather than promise isolation.
    dev=$(ip -4 route show default | awk '{print $5}')
    [[ $dev =~ ^[a-zA-Z0-9_.-]+$ ]]
    test -z "$(ip -6 route show default)"
    exceptions='ct state established,related return
  tcp sport 22 return
  udp dport { 67, 123, 547 } return'
    if [[ "$action" == *-local ]]; then
      # Only replies to inbound traffic (including the management SSH session).
      exceptions='ct direction reply return'
    fi
    rules=$(cat <<RULES
table inet $tag {
 chain gate {
  oifname != "$dev" return
  $exceptions
  ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 } return
  counter reject
 }
 chain outgoing {
  type filter hook output priority -90; policy accept;
  jump gate
 }
 chain routed {
  type filter hook forward priority -90; policy accept;
  jump gate
 }
}
RULES
)
    nft --check -f - <<< "$rules"
    if [[ "$action" = on || "$action" = on-local ]]; then
      systemd-run --quiet --unit="$tag" --on-active=45min "$(command -v nft)" delete table inet "$tag"
      nft -f - <<< "$rules"
    fi
    ;;
  probe-local)
    # A documentation address makes the test independent of DNS, GitHub and public services.
    packets() { nft list chain inet "$tag" gate | awk '/counter packets .* reject/{print $3}'; }
    before=$(packets)
    [[ "$before" =~ ^[0-9]+$ ]]
    if curl -q --noproxy '*' -sI --connect-timeout 2 --max-time 3 https://198.51.100.1/ -o /dev/null; then exit 1; fi
    after=$(packets)
    [[ "$after" =~ ^[0-9]+$ ]] && (( after > before )) || exit 1
    echo "Public HTTPS blocked on $(hostname)  packets $before -> $after"
    ;;
  probe)
    nft list chain inet "$tag" gate >/dev/null
    if curl -q --noproxy '*' -sI --connect-timeout 4 --max-time 6 \
      --resolve release-assets.githubusercontent.com:443:185.199.108.133 \
      https://release-assets.githubusercontent.com/ -o /dev/null; then exit 1; fi
    nft list chain inet "$tag" gate | grep -E 'counter packets [1-9][0-9]* '
    echo "Public HTTPS blocked on $(hostname)"
    ;;
  off)
    if nft list table inet "$tag" &>/dev/null; then nft delete table inet "$tag"; fi
    systemctl stop "$tag.timer" 2>/dev/null || true
    tables=$(nft list tables)
    [[ "$tables" != *"table inet $tag"* ]]
    if systemctl is-active --quiet "$tag.timer"; then exit 1; fi
    echo "Egress guard removed on $(hostname)"
    ;;
  *) exit 2 ;;
esac
