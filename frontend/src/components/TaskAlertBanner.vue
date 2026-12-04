<template>
  <!-- v0.18 错误条幅：任务级（本次运行内已关闭）/ 框架级（调度器已停止）
       单条关闭；框架级额外提供"重启调度器"按钮（一次点击恢复）。 -->
  <div v-if="alerts.length" class="alert-banner">
    <div
      v-for="alert in alerts"
      :key="alert.scope + ':' + alert.key"
      class="alert-row"
      :class="alert.scope === 'system' ? 'alert-system' : 'alert-task'"
    >
      <div class="alert-icon">{{ alert.scope === 'system' ? '⛔' : '⚠' }}</div>
      <div class="alert-main">
        <div class="alert-title">
          <span class="alert-tag">{{ alert.label || '错误' }}</span>
          <span v-if="alert.scope === 'system'" class="alert-who">调度器已停止</span>
          <span v-else class="alert-who">任务【{{ alert.task_name }}】已关闭</span>
          <span v-if="alert.count > 1" class="alert-count">累计 {{ alert.count }} 次</span>
          <span class="alert-time">{{ alert.last_at }}</span>
        </div>
        <div class="alert-reason" :title="alert.reason">{{ alert.reason }}</div>
      </div>
      <div class="alert-actions">
        <n-button
          v-if="alert.scope === 'system'"
          size="tiny"
          type="primary"
          @click="$emit('restart')"
        >
          重启调度器
        </n-button>
        <n-button size="tiny" quaternary @click="$emit('dismiss', alert.key)">
          关闭
        </n-button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { NButton } from 'naive-ui'

defineProps<{
  /** 后端快照里的 alerts 列表（TaskFailureStore.snapshot） */
  alerts: Array<Record<string, any>>
}>()

defineEmits<{
  (e: 'dismiss', key: string): void
  (e: 'restart'): void
}>()
</script>

<style scoped>
.alert-banner {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 10px;
}
.alert-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 12px;
  border-radius: 8px;
  border: 1px solid #ffccc7;
  background: #fff2f0;
}
.alert-row.alert-system {
  border-color: #ffa39e;
  background: #fff1f0;
}
.alert-icon {
  font-size: 15px;
  line-height: 1.4;
  flex-shrink: 0;
}
.alert-main {
  flex: 1;
  min-width: 0;
}
.alert-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  flex-wrap: wrap;
}
.alert-tag {
  background: #cf1322;
  color: #fff;
  border-radius: 4px;
  padding: 0 5px;
  font-size: 12px;
  font-weight: 600;
}
.alert-row.alert-task .alert-tag {
  background: #d46b08;
}
.alert-who {
  color: #333;
  font-weight: 600;
}
.alert-count {
  color: #cf1322;
  font-size: 12px;
}
.alert-time {
  color: #999;
  font-size: 12px;
  margin-left: auto;
}
.alert-reason {
  color: #873800;
  font-size: 12px;
  line-height: 1.5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.alert-actions {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex-shrink: 0;
}
</style>
