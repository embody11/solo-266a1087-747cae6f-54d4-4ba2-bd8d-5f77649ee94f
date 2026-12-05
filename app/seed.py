"""内置运维手册样例。

这些样例同时承担两个作用：
1. 服务首次启动时的手册语料（文档库的初始数据）；
2. 两套固定权重编码器在构造时计算确定性 IDF 权重所使用的固定语料。

文本刻意覆盖中文运维场景与英文技术词（Kubernetes、MySQL、VPN、TLS 等），
便于演示两套不同维度编码器的检索差异。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SeedDoc:
    id: str
    title: str
    body: str


SEED_DOCS: list[SeedDoc] = [
    SeedDoc(
        id="runbook-disk-full",
        title="磁盘空间不足处理",
        body=(
            "运维告警：服务器 /data 分区磁盘使用率超过 90%，先清理日志目录 /var/log 下"
            "超过 7 天的归档文件，再扩容云盘并重启日志采集服务。处理后确认磁盘使用率"
            "降到 70% 以下，并在监控平台复核磁盘增长趋势。"
        ),
    ),
    SeedDoc(
        id="runbook-cpu-high",
        title="CPU 使用率过高排查",
        body=(
            "当监控告警显示 CPU 使用率持续超过 95% 时，登录主机使用 top 或 htop 查看"
            "占用最高的进程，确认是否为异常批处理任务；必要时通过 systemctl restart "
            "重启相关服务，并检查定时任务 crontab 是否重复执行或脚本死循环。"
        ),
    ),
    SeedDoc(
        id="runbook-pod-crash",
        title="Kubernetes Pod 反复重启",
        body=(
            "Pod 处于 CrashLoopBackOff 状态时，使用 kubectl describe pod 查看事件，"
            "用 kubectl logs --previous 查看上一次容器日志。常见原因是应用启动失败、"
            "健康检查配置错误或配置中心地址不可达；修复后删除 Pod 让 Deployment 重建，"
            "并观察重启次数是否归零。"
        ),
    ),
    SeedDoc(
        id="runbook-db-slow",
        title="数据库慢查询优化",
        body=(
            "MySQL 慢查询导致接口超时，先开启 slow_query_log 并用 mysqldumpslow 汇总，"
            "检查执行计划 EXPLAIN 是否走索引。为高频查询的 where 条件和排序字段添加"
            "联合索引，避免在索引列上使用函数或隐式类型转换，上线后复核慢查询数量。"
        ),
    ),
    SeedDoc(
        id="runbook-vpn",
        title="VPN 无法连接处理",
        body=(
            "员工反馈 VPN 拨号失败，先检查账号是否被锁定、密码是否过期，再确认本地"
            "网络和 UDP 500/4500 端口是否被防火墙拦截。重置 VPN 客户端配置后重新"
            "导入证书，仍失败则在网关查看 access 日志并核对证书有效期。"
        ),
    ),
    SeedDoc(
        id="runbook-backup",
        title="数据备份与恢复演练",
        body=(
            "每日凌晨 2 点执行数据库全量备份，备份文件上传到对象存储并保留 30 天。"
            "每季度进行一次恢复演练：从备份下载文件，在隔离环境用 mysqldump 恢复，"
            "校验表行数和关键业务数据，记录恢复耗时 RTO 与数据丢失窗口 RPO。"
        ),
    ),
    SeedDoc(
        id="runbook-alert-oncall",
        title="告警值班升级流程",
        body=(
            "值班工程师收到 P1 告警后 5 分钟内响应，先在告警群同步影响范围，若 15 "
            "分钟无法定位则升级给二线负责人。重大故障需启动应急群，按故障等级通报"
            "客服和管理层，事后 48 小时内提交复盘报告并跟踪改进项闭环。"
        ),
    ),
    SeedDoc(
        id="runbook-cert-expiry",
        title="TLS 证书到期更换",
        body=(
            "域名 TLS 证书即将过期前 30 天，在证书管理平台提交续签，使用 ACME 自动"
            "签发或导入新证书。更新负载均衡和网关证书后，用 openssl s_client "
            "-connect 域名:443 验证有效期，并检查所有 ingress 配置和回调地址。"
        ),
    ),
]
