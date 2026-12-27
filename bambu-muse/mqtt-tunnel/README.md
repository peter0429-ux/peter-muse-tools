# 拓竹云 MQTT 隧道（2026-12-27 实测通）
根因：云电脑出口代理对 TLS 做 MITM（证书签发 Hatch Sandbox Egress CA），
拓竹插件用 slicer_base64.cer 钉扎校验，拒绝代理证书，所以直连/普通 CONNECT 都连不上云设备服务器。
方案：
1. socat 本地 127.0.0.1:18883 经代理 CONNECT 转发到 cn.mqtt.bambulab.com:8883（18884->990 FTP）
2. LD_PRELOAD redirect8883.so 把插件对 8883/990 的 connect 改到本地隧道
3. res/cert/slicer_base64.cer = 原证书 + 出口 CA，引擎 env BAMBU_STUDIO_RESOURCES 指向 res/
启动：bash start-tunnel.sh（幂等）；引擎 env 已含 LD_PRELOAD 与 BAMBU_STUDIO_RESOURCES。
实测：agent server_rc=0，X2D 云状态可读（FINISH/温度/层数）。
注意：MQTT 流量经出口代理（与 HTTPS API 相同路径）；代理 CA 轮换后重跑 start-tunnel.sh。
