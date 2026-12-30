# 会议纪要本地识别

应用在新上传时请求二次核对。仅传递规则拆出的责任段，正文和结果留在本机。无 socket 时沿用规则。模型生成标题和提示，不能更改责任、期限或触发派发。最多 16 项、合计 4200 字符，超过任一阈值走原规则。单请求，繁忙时回退。完成推理后 300 秒退出，重复读取同一结果不刷新计时。

## 生产布局

- /data/duban-infer/worker.py 由系统 Python 3 运行。
- /data/duban-infer/model.gguf 为 unsloth/Qwen3.5-2B-GGUF 的 Qwen3.5-2B-Q4_K_M.gguf，SHA256 为 aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223。
- llama.cpp 官方 llama-b13810-bin-ubuntu-x64.tar.gz 的 SHA256 为 b706b790b13ab9320bcfe9e1c6ea9c7d0bd67b9f29d6859cb7fa708b3fa6438d。解压到同目录的 llama-b13810 子目录。
- 目录由 root 持有，动态运行用户只读。两个单元文件放到 /etc/systemd/system/。运行 systemctl daemon-reload 和 systemctl enable --now duban-ai.socket。只启用 socket，推理服务按需启动。
- 推理进程在私有网络中运行。查看 systemctl status duban-ai.socket duban-ai.service。空闲后 service 为 inactive 是正常状态。停用时执行 systemctl disable --now duban-ai.socket 和 systemctl stop duban-ai.service。无需修改业务数据库。
