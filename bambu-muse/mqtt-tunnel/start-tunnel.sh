#!/bin/bash
# Bambu cloud MQTT via egress HTTP CONNECT proxy (plugin pins Bambu CA; egress MITM CA appended to res/cert)
D="$HOME/workspace/tools/bambu-muse/mqtt-tunnel"
mkdir -p "$D/res/cert"
# rebuild cert bundle: original + egress CA (idempotent)
cat "$HOME/workspace/tools/bambu-studio/squashfs-root/resources/cert/slicer_base64.cer" /etc/ssl/certs/hatch-egress-ca.pem > "$D/res/cert/slicer_base64.cer"
cp -f "$HOME/workspace/tools/bambu-studio/squashfs-root/resources/cert/printer.cer" "$D/res/cert/printer.cer"
# symlink rest of resources so BAMBU_RES still looks complete
for f in "$HOME/workspace/tools/bambu-studio/squashfs-root/resources"/*; do
  b=$(basename "$f"); [ "$b" = cert ] || ln -sfn "$f" "$D/res/$b"
done
for spec in "18883 8883" "18884 990"; do
  set -- $spec
  if ! ss -ltn | grep -q "127.0.0.1:$1 "; then
    setsid socat TCP-LISTEN:$1,fork,reuseaddr,bind=127.0.0.1 PROXY:hatch-egress-proxy:cn.mqtt.bambulab.com:$2,proxyport=3128 >"$D/socat$2.log" 2>&1 < /dev/null &
  fi
done
sleep 1; ss -ltn | grep -E "1888[34]" || true
