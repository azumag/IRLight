# Operations runbook index

IRLight の障害対応 runbook を一か所から参照するための索引です。Issue #11 が要求する主要障害シナリオを中心に、運用時の入口を明確にします。

## 共通安全原則

- 最初の切り分けは read-only を優先し、欠損・接続不能・応答不能を「空」「存在しない」「停止済み」と推測しない。
- stream key、SRT passphrase、Authorization header、token、password、DSN、provider credential などの secret を issue、chat、通常ログへ載せない。
- 進行中 Session へ影響する停止、cleanup、restore、failover、provider 操作、課金・補填操作は、対象と影響範囲を確認した明示的な運用判断として行う。
- `docker compose down -v`、volume prune、空 state の作成、marker 削除など、証拠や authority を失う操作を復旧の近道として使わない。
- 復旧後は単発の成功だけで完了とせず、readiness、heartbeat、ingest / egress、backlog など対象シナリオの継続的な正常化を確認する。

## Issue #11 必須 runbook

| シナリオ | Runbook |
| --- | --- |
| Media Node heartbeat 停止 | [media-node-heartbeat-stopped.md](media-node-heartbeat-stopped.md) |
| Session process crash loop | [session-process-crash-loop.md](session-process-crash-loop.md) |
| egress 大量失敗 | [egress-widespread-failure.md](egress-widespread-failure.md) |
| ingest 接続不能 | [ingest-connectivity-failure.md](ingest-connectivity-failure.md) |
| Control Plane 停止 | [control-plane-unavailable.md](control-plane-unavailable.md) |
| DB / Redis 障害 | [datastore-unavailable.md](datastore-unavailable.md) |
| object storage 障害 | [object-storage-unavailable.md](object-storage-unavailable.md) |
| TLS 証明書更新失敗 | [rtmps-certificate-update-failure.md](rtmps-certificate-update-failure.md) |
| Media Node capacity 80% 超 / 枯渇 | [media-node-capacity-high.md](media-node-capacity-high.md) |
| secret 漏えい疑い | [secret-exposure-suspected.md](secret-exposure-suspected.md) |
| billing webhook 停止 / backlog | [billing-webhook-stalled.md](billing-webhook-stalled.md) |
| 不正配信の緊急停止 | [emergency-abuse-stop.md](emergency-abuse-stop.md) |

## 関連運用手順

- セキュリティの対象資産・信頼境界・11脅威と残ギャップ: [脅威モデル](../threat-model.md)
- 利用規約ドラフト: [利用規約](../legal/terms-of-service-draft.md)
- プライバシーポリシードラフト: [プライバシーポリシー](../legal/privacy-policy-draft.md)
- 特商法表示ドラフト: [特定商取引法に基づく表示](../legal/tokushoho-disclosure-draft.md)
- セキュリティ連絡先: [セキュリティ連絡先](../legal/security-contact.md)
- データ保持・削除方針: [データ保持・削除](data-retention-deletion.md)
- 通報・停止・異議申立て: [abuse-report-takedown](abuse-report-takedown.md)
- deploy / rollback の判断・確認: [deploy-rollback.md](deploy-rollback.md)
- production Compose の read-only preflight: [production-deploy-preflight.md](../production-deploy-preflight.md)
- authority readiness: [state-readiness.md](state-readiness.md)
- backup restore drill: [state-restore-drill.md](state-restore-drill.md)
- state / provider 所有権の read-only 照合: [state-provider-reconciliation.md](state-provider-reconciliation.md)
- Destination verification の同時実行 admission: [destination-verification-admission.md](destination-verification-admission.md)
- 認証 password KDF の同時実行 admission: [auth-kdf-admission.md](auth-kdf-admission.md)
- 認証試行の頻度 admission（burst / sustained）: [auth-rate-limit.md](auth-rate-limit.md)
- ユーザーイベント投稿の頻度 admission（owner/session 単位）: [user-event-rate-limit.md](user-event-rate-limit.md)
- Media Node resource pressure の一次対応: [media-node-resource-pressure.md](media-node-resource-pressure.md)
- Media stack restart baseline の stable read 契約: [media-stack-restart-baseline.md](media-stack-restart-baseline.md)
- resource pressure check の実装・status 契約: [resource-pressure-check-contract.md](resource-pressure-check-contract.md)
- Linux host pressure aggregate と opt-in component matrix: [host-pressure-monitoring.md](host-pressure-monitoring.md)
- filesystem read-only mount state の read-only 診断: [filesystem-readonly-monitoring.md](filesystem-readonly-monitoring.md)
- expected filesystem mountpoint presence の read-only 診断: [filesystem-mountpoint-monitoring.md](filesystem-mountpoint-monitoring.md)
- cgroup v2 PID pressure の targeted / host aggregate opt-in 診断: [cgroup-pid-pressure-monitoring.md](cgroup-pid-pressure-monitoring.md)
- cgroup v2 memory pressure の read-only 診断: [cgroup-memory-pressure-monitoring.md](cgroup-memory-pressure-monitoring.md)
- cgroup v2 memory.events delta の explicit-target host 診断: [host-cgroup-memory-events-monitoring.md](host-cgroup-memory-events-monitoring.md)
- cgroup runtime pressure aggregate の opt-in 診断: [cgroup-runtime-pressure-aggregate.md](cgroup-runtime-pressure-aggregate.md)
- cgroup PSI / process FD の targeted read-only 診断: [targeted-runtime-pressure-diagnostics.md](targeted-runtime-pressure-diagnostics.md)
- host swap pressure の targeted read-only 診断: [host-swap-pressure-monitoring.md](host-swap-pressure-monitoring.md)
- Linux host boot generation / cumulative-counter baseline validity の targeted read-only 診断: [host-boot-generation-monitoring.md](host-boot-generation-monitoring.md)
- Linux host CPU steal delta の targeted read-only 診断: [host-cpu-steal-monitoring.md](host-cpu-steal-monitoring.md)
- Linux host clock synchronization の targeted read-only 診断: [host-clock-sync-monitoring.md](host-clock-sync-monitoring.md)
- IPv6 default route の targeted read-only 診断: [targeted-ipv6-default-route-diagnostics.md](targeted-ipv6-default-route-diagnostics.md)
- link / IPv4 / IPv6 route の targeted egress 診断: [targeted-network-egress-health.md](targeted-network-egress-health.md)
- network interface error / drop delta の targeted read-only 診断: [network-interface-error-monitoring.md](network-interface-error-monitoring.md)
- Linux softnet drop / time_squeeze delta の targeted read-only 診断: [softnet-pressure-monitoring.md](softnet-pressure-monitoring.md)
- Linux host OOM kill delta の targeted read-only 診断: [oom-kill-monitoring.md](oom-kill-monitoring.md)
- UDP SNMP error delta の targeted read-only 診断: [udp-snmp-error-monitoring.md](udp-snmp-error-monitoring.md)
- TCP SNMP retransmit delta の targeted read-only 診断: [tcp-snmp-retransmit-monitoring.md](tcp-snmp-retransmit-monitoring.md)
- TCP memory watermark pressure の targeted read-only 診断: [tcp-memory-pressure-monitoring.md](tcp-memory-pressure-monitoring.md)
- TCP connection attempt failure delta の targeted read-only 診断: [tcp-connection-attempt-failure-monitoring.md](tcp-connection-attempt-failure-monitoring.md)
- TCP established reset delta の targeted read-only 診断: [tcp-established-reset-monitoring.md](tcp-established-reset-monitoring.md)
- TCP listen overflow / drop delta の targeted read-only 診断: [tcp-listen-overflow-monitoring.md](tcp-listen-overflow-monitoring.md)
- 認証 Session GC: [auth-session-gc.md](auth-session-gc.md)
- ユーザー単位の同時 Session 利用枠診断: [session-capacity-exhaustion.md](session-capacity-exhaustion.md)
- structured log redaction audit: [log-redaction-audit.md](log-redaction-audit.md)
- alert ID / severity / runbook / dedup 契約: [alert-catalog.md](alert-catalog.md)
- event-trigger alert の read-only dry-run: [event-alert-dry-run.md](event-alert-dry-run.md)
- Media Node 全停止 Critical alert の read-only dry-run: [media-node-availability-alert-dry-run.md](media-node-availability-alert-dry-run.md)
- Media Node heartbeat warning の read-only dry-run: [node-heartbeat-alert-dry-run.md](node-heartbeat-alert-dry-run.md)
- Media Node capacity 80% warning の read-only dry-run: [media-node-capacity-alert-dry-run.md](media-node-capacity-alert-dry-run.md)
- Media Node resource-pressure Warning alert の明示 threshold read-only dry-run: [node-resource-pressure-alert-dry-run.md](node-resource-pressure-alert-dry-run.md)
- Session process crash-loop Critical alert の明示 threshold read-only dry-run: [session-process-crash-loop-alert-dry-run.md](session-process-crash-loop-alert-dry-run.md)
- Session failure surge Critical alert の明示 threshold read-only dry-run: [session-failure-surge-alert-dry-run.md](session-failure-surge-alert-dry-run.md)
- Egress failure surge Critical alert の明示 threshold read-only dry-run: [egress-failure-surge-alert-dry-run.md](egress-failure-surge-alert-dry-run.md)
- Egress reconnect rate Warning alert の明示 threshold read-only dry-run: [egress-reconnect-rate-alert-dry-run.md](egress-reconnect-rate-alert-dry-run.md)
- Ingest connectivity failure Critical alert の明示 threshold read-only dry-run: [ingest-unavailable-alert-dry-run.md](ingest-unavailable-alert-dry-run.md)
- Asset processing failure-rate Warning alert の明示 threshold read-only dry-run: [asset-failure-rate-alert-dry-run.md](asset-failure-rate-alert-dry-run.md)
- Billing webhook backlog Warning alert の明示 threshold read-only dry-run: [billing-webhook-alert-dry-run.md](billing-webhook-alert-dry-run.md)

障害の根因が authority、deploy regression、secret 監査などにある場合は、必須12シナリオの runbook だけで復旧を推測せず、上記の専用手順を優先してください。

runbook や関連運用手順を追加・移動する場合は対応する inventory test も更新し、Issue #11 の必須シナリオと主要な関連運用契約が索引から脱落しないことを CI で確認します。

## 監視・指標・状態表示

- 運用 dashboard 契約: [dashboard.md](dashboard.md)
- 運用 dashboard 定義（別名）: [monitoring-dashboard.md](monitoring-dashboard.md)
- ユーザー向け状態通知・復旧案内: [user-facing-status-display.md](user-facing-status-display.md)
- ユーザー向け状態通知（別名）: [user-facing-status.md](user-facing-status.md)
- Status Page 契約（別名）: [status-page.md](status-page.md)
- metric / log schema: [operations-metric-log-schema.json](../../config/operations-metric-log-schema.json)
- metric / log schema（別名）: [metric-log-schema.json](../../config/metric-log-schema.json)
